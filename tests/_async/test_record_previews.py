"""Previews of inserts and upserts, and the upsert operation, through a client."""

import json
import re
from typing import Any

import httpx
import pytest

from pyquickbase import (
    AsyncQuickbase,
    ConfigurationError,
    F,
    InsertPreview,
    InvalidConfirmationError,
    InvalidQueryError,
    InvalidValueError,
    PolicyRefusedError,
    UpsertPreview,
    WriteResult,
    allow,
    tool_result,
)

from ..policy_helpers import bind

pytestmark = pytest.mark.anyio

TASKS = "bqtasks"
FIELDS = [
    {"id": 3, "label": "Record ID#", "fieldType": "recordid", "unique": True},
    {"id": 6, "label": "Title", "fieldType": "text"},
    {"id": 7, "label": "Status", "fieldType": "text"},
    {"id": 8, "label": "Hours", "fieldType": "numeric"},
    {"id": 9, "label": "Project", "fieldType": "text"},
    {"id": 10, "label": "Code", "fieldType": "text", "unique": True},
    {"id": 13, "label": "Attachment", "fieldType": "file"},
]
LABELS = {item["id"]: item["label"] for item in FIELDS}
TRIGGER = {"type": "webhook", "name": "Notify CRM", "isActive": True, "tableId": TASKS}


class Fake:
    """Holds records with a unique Code, answers `EX` queries on any field, and upserts them."""

    def __init__(self, *, key_field: int = 3) -> None:
        self.key_field = key_field
        self.records: dict[int, dict[int, Any]] = {
            1: {6: "Pour slab", 7: "Open", 8: 8, 9: "Alpha", 10: "T-1"},
            2: {6: "Frame walls", 7: "Open", 8: 12, 9: "Alpha", 10: "T-2"},
            3: {6: "Hang drywall", 7: "Done", 8: 6, 9: "Beta", 10: "T-3"},
        }
        self.queries: list[str] = []
        self.writes: list[dict[str, Any]] = []

    def _matches(self, where: str, record_id: int) -> bool:
        """Whether a record matches `EX` conditions, each part joined with AND being any of the
        conditions in it, as `F(...).is_in()` and a scope write them."""
        values = {3: record_id, **self.records[record_id]}
        parts: list[str] = []
        depth, current = 0, ""
        for char in where:
            depth += {"(": 1, ")": -1}.get(char, 0)
            current += char
            if depth == 0 and current.endswith("AND"):
                parts.append(current[:-3])
                current = ""
        parts.append(current)
        return all(
            any(
                str(values.get(int(field_id))) == value
                for field_id, value in re.findall(r"\{(\d+)\.EX\.'([^']*)'\}", part)
            )
            for part in parts
        )

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1")
        body = json.loads(request.content) if request.content else None
        if path == "/tables":
            return httpx.Response(
                200, json=[{"id": TASKS, "name": "Tasks", "keyFieldId": self.key_field}]
            )
        if path == "/fields":
            return httpx.Response(200, json=FIELDS)
        if path == "/apps/bq1234567/events":
            return httpx.Response(200, json=[TRIGGER])
        if path == "/records/query":
            self.queries.append(body["where"])
            found = [rid for rid in self.records if self._matches(body["where"], rid)]
            select = body.get("select") or list(LABELS)
            data = [
                {
                    str(fid): {"value": rid if fid == 3 else self.records[rid].get(fid)}
                    for fid in select
                }
                for rid in found
            ]
            return httpx.Response(
                200,
                json={
                    "fields": [{"id": fid, "label": LABELS[fid], "type": "text"} for fid in select],
                    "data": data,
                    "metadata": {"totalRecords": len(found), "numRecords": len(found), "skip": 0},
                },
            )
        assert path == "/records", path
        assert request.method == "POST", path
        self.writes.append(body)
        created: list[int] = []
        updated: list[int] = []
        merge = body.get("mergeFieldId")
        for row in body["data"]:
            cells = {int(key): cell["value"] for key, cell in row.items()}
            match = next(
                (
                    rid
                    for rid, held in self.records.items()
                    if merge and held.get(merge) == cells.get(merge)
                ),
                None,
            )
            if match is None:
                match = max(self.records) + 1
                self.records[match] = {}
                created.append(match)
            else:
                updated.append(match)
            self.records[match].update(cells)
        metadata = {
            "createdRecordIds": created,
            "updatedRecordIds": updated,
            "unchangedRecordIds": [],
        }
        return httpx.Response(200, json={"metadata": metadata})


def client(fake: Fake, **kwargs: Any) -> AsyncQuickbase:
    http = httpx.AsyncClient(transport=httpx.MockTransport(fake))
    return AsyncQuickbase(realm="acme", token="t", http_client=http, **kwargs)


def bound(*rules: Any) -> Any:
    return bind(*rules, tables={TASKS: ("Tasks", FIELDS)}, app_id="bq1234567")


ROWS = [
    {"Code": "T-1", "Status": "Done"},
    {"Code": "T-3", "Status": "Done"},
    {"Code": "T-9", "Title": "Inspect site"},
]


async def test_an_insert_preview_shows_each_new_record_without_writing() -> None:
    fake = Fake()
    async with client(fake) as qb:
        tasks = qb.app("bq1234567").table("Tasks")
        preview = await tasks.preview_insert(
            [{"Title": "Inspect site", "Hours": 3}, {"Title": "Order steel", "Hours": None}]
        )
    assert isinstance(preview, InsertPreview)
    assert [record.fields for record in preview.records] == [
        {"Title": "Inspect site", "Hours": 3},
        {"Title": "Order steel", "Hours": None},
    ]
    assert preview.triggers
    assert preview.triggers[0].name == "Notify CRM"
    assert "Inspect site" not in repr(preview.records[0])
    assert fake.writes == []
    assert fake.queries == []


@pytest.mark.parametrize(
    ("rows", "message"),
    [
        ([{"Record ID#": 1, "Title": "x"}], "insert\\(\\) can't do"),
        ([{"Title": None}], "no values"),
    ],
)
async def test_an_insert_preview_refuses_what_an_insert_would(rows: Any, message: str) -> None:
    async with client(Fake()) as qb:
        with pytest.raises(InvalidValueError, match=message):
            await qb.app("bq1234567").table("Tasks").preview_insert(rows)


async def test_an_insert_preview_refuses_a_table_keyed_on_another_field() -> None:
    async with client(Fake(key_field=10)) as qb:
        with pytest.raises(InvalidValueError, match="upsert"):
            await qb.app("bq1234567").table("Tasks").preview_insert([{"Title": "x"}])


async def test_an_upsert_preview_sorts_rows_into_new_changed_and_unchanged() -> None:
    fake = Fake()
    async with client(fake) as qb:
        preview = await qb.app("bq1234567").table("Tasks").preview_upsert(ROWS, merge_on="Code")
    assert isinstance(preview, UpsertPreview)
    assert [record.fields for record in preview.created] == [
        {"Code": "T-9", "Title": "Inspect site"}
    ]
    [change] = preview.changes
    assert change.record_id == 1
    assert (change.fields["Status"].before, change.fields["Status"].after) == ("Open", "Done")
    assert preview.unchanged_ids == (3,)
    assert preview.triggers is not None
    assert fake.writes == []


async def test_rows_with_the_same_key_are_one_record_and_a_later_row_wins() -> None:
    async with client(Fake()) as qb:
        preview = (
            await qb.app("bq1234567")
            .table("Tasks")
            .preview_upsert(
                [{"Code": "T-9", "Title": "First"}, {"Code": "T-9", "Title": "Second", "Hours": 2}],
                merge_on="Code",
            )
        )
    assert [record.fields for record in preview.created] == [
        {"Code": "T-9", "Title": "Second", "Hours": 2}
    ]


@pytest.mark.parametrize(
    ("merge_on", "rows", "message"),
    [
        ("Title", [{"Title": "x"}], "unique field"),
        ("Code", [{"Title": "x"}], "merge_on"),
    ],
)
async def test_an_upsert_preview_refuses_what_an_upsert_cant_do(
    merge_on: str, rows: Any, message: str
) -> None:
    async with client(Fake()) as qb:
        with pytest.raises(InvalidValueError, match=message):
            await qb.app("bq1234567").table("Tasks").preview_upsert(rows, merge_on=merge_on)


async def test_an_upsert_operation_matches_on_a_unique_field_it_may_set() -> None:
    fake = Fake()
    async with client(fake) as qb:
        upsert = await qb.app("bq1234567").table("Tasks").operation("upsert")
        merge_on = upsert.input_schema["properties"]["merge_on"]
        assert merge_on["enum"] == ["Code"]
        result = await upsert.run({"records": ROWS, "merge_on": "Code"})
    assert isinstance(result, WriteResult)
    assert result.created_ids == (4,)
    assert set(result.updated_ids) == {1, 3}
    assert fake.writes[0]["mergeFieldId"] == 10


@pytest.mark.parametrize(
    ("arguments", "message"),
    [
        ({"records": ROWS, "merge_on": "Title"}, "merge_on must be one of: Code"),
        ({"records": [{"Title": "x"}], "merge_on": "Code"}, "needs Code"),
        ({"records": [{"Code": None, "Title": "x"}], "merge_on": "Code"}, "needs Code"),
    ],
)
async def test_an_upsert_needs_its_key_on_every_row(arguments: Any, message: str) -> None:
    fake = Fake()
    async with client(fake) as qb:
        upsert = await qb.app("bq1234567").table("Tasks").operation("upsert")
        with pytest.raises((InvalidValueError, InvalidQueryError), match=message):
            await upsert.run(arguments)
    assert fake.writes == []


async def test_an_upsert_needs_a_unique_field_it_may_both_create_and_change() -> None:
    policy = bound(allow.read(TASKS), allow.insert(TASKS, [6, 10]), allow.update(TASKS, [6]))
    async with client(Fake(), policy=policy) as qb:
        tasks = qb.app("bq1234567").table("Tasks")
        with pytest.raises(PolicyRefusedError, match="unique field"):
            await tasks.operation("upsert")
    reading = bound(allow.read(TASKS))
    async with client(Fake(), policy=reading) as qb:
        with pytest.raises(PolicyRefusedError, match="both create and change"):
            await qb.app("bq1234567").table("Tasks").operation("preview_upsert")


async def test_with_require_preview_an_upsert_runs_only_as_previewed() -> None:
    fake = Fake()
    async with client(fake) as qb:
        tasks = qb.app("bq1234567").table("Tasks")
        preview = await tasks.operation("preview_upsert")
        upsert = await tasks.operation("upsert", require_preview=True)
        assert "confirmation" in upsert.input_schema["required"]
        shown = await preview.run({"records": ROWS, "merge_on": "Code"})
        result = tool_result(shown)
        assert [row["Title"] for row in result["created"]] == ["Inspect site"]
        assert result["changes"][0]["fields"]["Status"] == {"before": "Open", "after": "Done"}
        assert result["unchanged_ids"] == [3]
        assert result["warnings"]
        assert result["confirmation"]
        with pytest.raises(InvalidConfirmationError):
            await upsert.run(
                {"records": ROWS[:1], "merge_on": "Code", "confirmation": result["confirmation"]}
            )
        assert fake.writes == []
        # The same rows in another order are the same upsert.
        done = await upsert.run(
            {"records": ROWS[::-1], "merge_on": "Code", "confirmation": result["confirmation"]}
        )
    assert done.created_ids == (4,)


async def test_with_require_preview_an_insert_runs_only_as_previewed() -> None:
    fake = Fake()
    rows = [{"Title": "Inspect site"}]
    async with client(fake) as qb:
        tasks = qb.app("bq1234567").table("Tasks")
        shown = tool_result(await (await tasks.operation("preview_insert")).run({"records": rows}))
        assert shown["created"] == [{"Title": "Inspect site"}]
        insert = await tasks.operation("insert", require_preview=True)
        with pytest.raises(InvalidConfirmationError, match="preview_insert"):
            await insert.run({"records": rows})
        with pytest.raises(InvalidConfirmationError):
            await insert.run(
                {"records": [{"Title": "Other"}], "confirmation": shown["confirmation"]}
            )
        done = await insert.run({"records": rows, "confirmation": shown["confirmation"]})
    assert done.created_ids == (4,)


async def test_a_scoped_upsert_fills_in_its_scope_and_reaches_nothing_outside_it() -> None:
    fake = Fake()
    scope = F("Project") == "Alpha"
    async with client(fake) as qb:
        tasks = qb.app("bq1234567").table("Tasks")
        upsert = await tasks.operation("upsert", scope=scope)
        assert "Project" not in upsert.input_schema["properties"]["records"]["items"]["properties"]
        # T-3 is in Beta, so the upsert would change a record the tool can't reach.
        with pytest.raises(InvalidQueryError, match="may not use"):
            await upsert.run({"records": ROWS, "merge_on": "Code"})
        preview = await tasks.operation("preview_upsert", scope=scope)
        with pytest.raises(InvalidQueryError, match="may not use"):
            await preview.run({"records": ROWS, "merge_on": "Code"})
        assert fake.writes == []
        inside = [{"Code": "T-1", "Status": "Done"}, {"Code": "T-9", "Title": "New"}]
        shown = await preview.run({"records": inside, "merge_on": "Code"})
        assert shown.created[0].fields["Project"] == "Alpha"
        await upsert.run({"records": inside, "merge_on": "Code"})
    assert fake.records[4][9] == "Alpha"


async def test_an_upsert_scope_must_be_one_a_new_record_can_match() -> None:
    async with client(Fake()) as qb:
        tasks = qb.app("bq1234567").table("Tasks")
        with pytest.raises(ConfigurationError, match="only == conditions"):
            await tasks.operation("upsert", scope=F("Hours") > 3)
    policy = bound(allow.read(TASKS), allow.insert(TASKS, [6, 10]), allow.update(TASKS, [6, 10]))
    async with client(Fake(), policy=policy) as qb:
        with pytest.raises(ConfigurationError, match=r"Project.*allow\.update\(\)"):
            await (
                qb.app("bq1234567")
                .table("Tasks")
                .operation("upsert", scope=F("Project") == "Alpha")
            )


async def test_a_preview_without_a_confirmation_is_described_too() -> None:
    async with client(Fake()) as qb:
        tasks = qb.app("bq1234567").table("Tasks")
        inserted = tool_result(await tasks.preview_insert([{"Title": "x"}]))
        upserted = tool_result(await tasks.preview_upsert(ROWS, merge_on="Code"))
    assert inserted["created"] == [{"Title": "x"}]
    assert "confirmation" not in inserted
    assert upserted["unchanged_ids"] == [3]
    assert "confirmation" not in upserted


async def test_an_upsert_scope_cant_fix_every_field_it_could_match_on() -> None:
    async with client(Fake()) as qb:
        with pytest.raises(ConfigurationError, match="every row would match the same record"):
            await qb.app("bq1234567").table("Tasks").operation("upsert", scope=F("Code") == "T-1")


async def test_an_upsert_works_on_a_table_keyed_on_its_own_field() -> None:
    async with client(Fake(key_field=10)) as qb:
        upsert = await qb.app("bq1234567").table("Tasks").operation("upsert")
        assert upsert.input_schema["properties"]["merge_on"]["enum"] == ["Code"]
