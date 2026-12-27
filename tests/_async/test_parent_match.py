"""Linking a file's rows to their parents by an ID other than the parent's key."""

import io
import json
from typing import Any

import httpx
import pytest

from pyquickbase import AsyncQuickbase, InvalidValueError, ParentMatch, UnknownFieldError

pytestmark = pytest.mark.anyio

PROJECTS, TASKS = "bqprojects", "bqtasks"
FIELDS: dict[str, list[dict[str, Any]]] = {
    PROJECTS: [
        {"id": 3, "label": "Record ID#", "fieldType": "recordid"},
        {"id": 6, "label": "Old ID", "fieldType": "text", "unique": True},
        {"id": 7, "label": "Name", "fieldType": "text"},
        {"id": 8, "label": "Number", "fieldType": "numeric", "unique": True},
        {"id": 9, "label": "Opened", "fieldType": "date", "unique": True},
    ],
    TASKS: [
        {"id": 3, "label": "Record ID#", "fieldType": "recordid"},
        {"id": 6, "label": "Title", "fieldType": "text"},
        {"id": 7, "label": "Related Project", "fieldType": "numeric"},
        {"id": 8, "label": "Related Client", "fieldType": "numeric"},
    ],
}
COLUMNS = {"Project": ParentMatch("Related Project", "Old ID")}


class Fake:
    def __init__(self, parents: list[tuple[int, str, int]], *, key: int = 3) -> None:
        self.parents = parents
        self.key = key
        self.queries: list[str] = []
        self.writes: list[Any] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1")
        if path == "/tables":
            tables = [
                {"id": PROJECTS, "name": "Projects", "keyFieldId": self.key},
                {"id": TASKS, "name": "Tasks", "keyFieldId": 3},
            ]
            return httpx.Response(200, json=tables)
        if path == "/fields":
            return httpx.Response(200, json=FIELDS[request.url.params["tableId"]])
        if path == f"/tables/{TASKS}/relationships":
            links = [
                {
                    "id": field,
                    "parentTableId": PROJECTS,
                    "childTableId": TASKS,
                    "foreignKeyField": {"id": field},
                    "isCrossApp": cross,
                }
                for field, cross in ((7, False), (8, True))
            ]
            body: dict[str, Any] = {
                "relationships": links,
                "metadata": {"totalRelationships": 2},
            }
            return httpx.Response(200, json=body)
        body = json.loads(request.content)
        if path == "/records":
            self.writes.append(body["data"])
            ids = list(range(1, len(body["data"]) + 1))
            meta = {"createdRecordIds": ids, "updatedRecordIds": [], "unchangedRecordIds": []}
            return httpx.Response(200, json={"metadata": meta})
        assert path == "/records/query"
        self.queries.append(body["where"])
        where = body["where"].casefold()
        rows = [
            {"3": {"value": rid}, "6": {"value": old}, "8": {"value": number}}
            for rid, old, number in self.parents
            if f"'{old.casefold()}'" in where or f"'{number}'" in where
        ]
        types = {3: "recordid", 6: "text", 8: "numeric"}
        fields = [{"id": i, "label": str(i), "type": types[i]} for i in body["select"]]
        rows = [{str(i): row[str(i)] for i in body["select"]} for row in rows]
        meta = {"totalRecords": len(rows), "numRecords": len(rows), "skip": 0}
        return httpx.Response(200, json={"data": rows, "fields": fields, "metadata": meta})


def client(fake: Fake) -> AsyncQuickbase:
    http = httpx.AsyncClient(transport=httpx.MockTransport(fake))
    return AsyncQuickbase(realm="acme", token="t", http_client=http)


async def read(fake: Fake, text: str, columns: Any = None) -> Any:
    async with client(fake) as qb:
        tasks = qb.app("bq1234567").table("Tasks")
        return await tasks.rows_from_file(io.StringIO(text), columns=columns or COLUMNS)


async def test_a_row_is_linked_to_the_parent_with_its_old_id() -> None:
    fake = Fake([(41, "P-1", 1), (42, "P-2", 2)])
    async with client(fake) as qb:
        tasks = qb.app("bq1234567").table("Tasks")
        text = io.StringIO("Title,Project\nA,P-2\nB,p-1\nC,\nD,P-2\n")
        rows = await tasks.rows_from_file(text, columns=COLUMNS)
        assert rows.ok
        assert rows.columns == {"Title": "Title", "Project": "Related Project"}
        await tasks.insert(rows)
    assert [row["Related Project"] for row in rows] == [42, 41, None, 42]
    assert [row["7"]["value"] for row in fake.writes[0]] == [42, 41, "", 42]
    assert len(fake.queries) == 1


async def test_a_value_with_no_parent_is_an_error_that_does_not_repeat_it() -> None:
    rows = await read(Fake([(41, "P-1", 1)]), "Title,Project\nA,P-1\nB,SECRET\n")
    assert not rows.ok
    assert [str(error) for error in rows.failed_rows] == [
        "Row 3, column 'Project': doesn't match any record in Projects by Old ID"
    ]


async def test_errors_from_cells_and_parents_come_in_row_order() -> None:
    columns = {"Project": ParentMatch("Related Project", "Number")}
    rows = await read(Fake([(41, "P-1", 1)]), "Title,Project\nA,9\nB,lots\nC,1\n", columns)
    assert [error.row for error in rows.failed_rows] == [2, 3]
    assert rows.rows[2]["Related Project"] == 41


async def test_a_value_that_differs_only_in_case_from_two_parents_is_refused() -> None:
    fake = Fake([(41, "ab", 1), (42, "AB", 2)])
    rows = await read(fake, "Title,Project\nA,AB\nB,Ab\n")
    assert rows.rows[0]["Related Project"] == 42
    assert [error.message for error in rows.failed_rows] == [
        "matches more than one record in Projects by Old ID"
    ]


async def test_a_custom_key_is_what_gets_written() -> None:
    fake = Fake([(41, "P-1", 1)], key=6)
    rows = await read(fake, "Title,Project\nA,p-1\n")
    assert rows.rows[0]["Related Project"] == "P-1"


async def test_a_file_with_only_blank_parents_asks_nothing() -> None:
    fake = Fake([])
    rows = await read(fake, "Title,Project\nA,\n")
    assert rows.ok
    assert fake.queries == []


@pytest.mark.parametrize(
    ("match", "message"),
    [
        (ParentMatch("Title", "Old ID"), "doesn't link to a parent table in this app"),
        (ParentMatch("Related Client", "Old ID"), "doesn't link to a parent table in this app"),
        (ParentMatch("Related Project", "Name"), "isn't a unique field"),
        (ParentMatch("Related Project", "Opened"), "Use a text or number field"),
    ],
)
async def test_a_match_that_could_link_wrongly_is_refused(match: ParentMatch, message: str) -> None:
    fake = Fake([])
    with pytest.raises(InvalidValueError, match=message):
        await read(fake, "Title,Project\nA,P-1\n", {"Project": match})
    assert fake.queries == []


async def test_a_match_that_names_no_field_is_refused() -> None:
    with pytest.raises(UnknownFieldError):
        await read(Fake([]), "Title,Project\nA,P-1\n", {"Project": ParentMatch("Nope", "Old ID")})
    match = ParentMatch("Related Project", "Nope")
    with pytest.raises(UnknownFieldError):
        await read(Fake([]), "Title,Project\nA,P-1\n", {"Project": match})
