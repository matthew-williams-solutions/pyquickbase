"""Reading an app's schema once, and binding policies to what was read."""

import json
from typing import Any

import httpx
import pytest

from pyquickbase import (
    AppSnapshot,
    AsyncQuickbase,
    BoundPolicy,
    ConfigurationError,
    F,
    InvalidValueError,
    Policy,
    UnknownTableError,
    allow,
    deny,
    fields,
    limit,
)
from tests.schema_fake import APP, PROJECTS, TASKS, FakeApp

pytestmark = pytest.mark.anyio

REPORTS = [
    {"id": "1", "name": "List All", "type": "table", "query": {}, "properties": {}},
    {"id": "5", "name": "Open", "type": "table", "query": {}, "properties": {}},
]


class Server:
    """The fake app, with reports, and optionally a role that can't read relationships."""

    def __init__(self, *, relationships: bool = True) -> None:
        self.app, self.relationships = FakeApp(), relationships
        self.asked: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1")
        self.asked.append(path)
        if path == "/reports":
            return httpx.Response(200, json=REPORTS)
        if path.endswith("/relationships") and not self.relationships:
            return httpx.Response(403, json={"message": "Forbidden", "description": "No"})
        return self.app(request)


def client(server: Server) -> AsyncQuickbase:
    http = httpx.AsyncClient(transport=httpx.MockTransport(server))
    return AsyncQuickbase(realm="acme", token="t", http_client=http)


async def read(server: Server, **options: Any) -> AppSnapshot:
    async with client(server) as qb:
        return await qb.app(APP).snapshot(**options)


async def test_it_reads_every_table_once_and_keeps_the_apps_order() -> None:
    server = Server()
    found = await read(server)
    assert found.app_id == APP
    assert [table.id for table in found.tables] == list(found.fields) == [TASKS, PROJECTS]
    assert [field.label for field in found.fields[PROJECTS]][-2:] == ["Name", "Total Hours"]
    assert [(r.parent_table_id, r.child_table_id) for r in found.relationships] == [
        (PROJECTS, TASKS)
    ]
    assert found.relationships_complete
    assert found.reports == {}
    assert len(server.asked) == 5  # the tables, and each one's fields and relationships
    assert "Total Hours" not in repr(found)  # an app can have thousands of fields


async def test_it_asks_quickbase_again_each_time() -> None:
    server = Server()
    async with client(server) as qb:
        app = qb.app(APP)
        first = await app.snapshot()
        server.app.fields[TASKS].append({"id": 12, "label": "New", "fieldType": "text"})
        second = await app.snapshot()
    assert len(second.fields[TASKS]) == len(first.fields[TASKS]) + 1


async def test_a_policy_binds_to_it_as_it_does_to_the_app_and_asks_nothing() -> None:
    policy = Policy(
        tags={"pay": [("Tasks", "Hours")]},
        rules=[
            allow.read("Tasks", fields.all()),
            allow.update("Tasks", ["Status"]),
            allow.report("Tasks", ["Open"]),
        ],
    )
    limited = Policy(
        rules=[allow.read("Projects", ["Name"]), limit.rows("Projects", F("Name") == "Roof")]
    )
    server = Server()
    async with client(server) as qb:
        app = qb.app(APP)
        found = await app.snapshot(reports_of=["Tasks"])
        asked = len(server.asked)
        bound = policy.bind(found)
        other = limited.bind(found)
        assert len(server.asked) == asked
        assert isinstance(bound, BoundPolicy)
        assert bound == await policy.bind(app)
        assert other == await limited.bind(app)
    assert list(found.reports) == [TASKS]


async def test_reports_a_policy_lists_must_be_in_it() -> None:
    policy = Policy(rules=[allow.report("Tasks", ["Open"])])
    found = await read(Server())
    with pytest.raises(ConfigurationError, match=r"snapshot\(reports_of=\['Tasks'\]\)"):
        policy.bind(found)
    with pytest.raises(ConfigurationError, match="no report 'Closed'"):
        Policy(rules=[allow.report("Tasks", ["Closed"])]).bind(
            await read(Server(), reports_of=[TASKS])
        )


async def test_a_policy_for_another_app_is_refused() -> None:
    found = await read(Server())
    with pytest.raises(ConfigurationError, match="is for app bqother"):
        Policy(rules=[allow.read("Tasks", ["Hours"])], app="bqother").bind(found)


async def test_a_role_that_cant_read_relationships_is_said() -> None:
    found = await read(Server(relationships=False))
    assert found.relationships == ()
    assert not found.relationships_complete
    policy = Policy(
        tags={"pay": [("Tasks", "Hours")]},
        rules=[allow.read("Projects", fields.all()), deny.all(fields.tagged("pay"))],
    )
    offers = policy.bind(found).offers("Projects")
    assert "Total Hours" not in [item.name for item in offers.readable]


async def test_reports_of_takes_a_list_of_tables_there_are() -> None:
    with pytest.raises(UnknownTableError, match=r"no table 'Task'\. Did you mean 'Tasks'"):
        await read(Server(), reports_of=["Task"])
    with pytest.raises(InvalidValueError, match="not a single string"):
        await read(Server(), reports_of="Tasks")


async def test_what_a_tool_may_write_matches_the_tools_own_schema() -> None:
    policy = Policy(
        rules=[
            allow.read("Tasks", fields.all()),
            allow.insert("Tasks", fields.all()),
            allow.update("Tasks", fields.all()),
        ]
    )
    server = Server()
    async with client(server) as setup:
        bound = await policy.bind(setup.app(APP))
    every, tool = bound.offers("Tasks"), bound.tool_offers("Tasks")
    assert "Double" in [item.name for item in every.updatable]
    http = httpx.AsyncClient(transport=httpx.MockTransport(server))
    async with AsyncQuickbase(realm="acme", token="t", http_client=http, policy=bound) as qb:
        insert = await qb.app(APP).table("Tasks").operation("insert")
    rows = insert.input_schema["properties"]["records"]["items"]["properties"]
    assert [item.name for item in tool.insertable] == list(rows)
    assert tool.readable == every.readable
    # Saved and loaded, it's the same. One an older version saved says to bind it again.
    assert BoundPolicy.from_json(bound.to_json()).tool_offers("Tasks") == tool
    saved = json.loads(bound.to_json())
    del saved["tool_tables"]
    older = BoundPolicy.from_json(json.dumps(saved))
    assert older == bound, "what it decides, and so its confirmations, didn't change"
    assert older.offers("Tasks") == every
    with pytest.raises(ConfigurationError, match="Bind it again"):
        older.tool_offers("Tasks")


async def test_a_table_with_its_own_key_takes_no_inserts_from_a_tool() -> None:
    server = Server()
    server.app.tables[TASKS]["keyFieldId"] = 8
    policy = Policy(
        rules=[allow.insert("Tasks", fields.all()), allow.update("Tasks", fields.all())]
    )
    bound = policy.bind(await read(server))
    assert bound.offers("Tasks").insertable
    assert bound.tool_offers("Tasks").insertable == ()
    assert bound.tool_offers("Tasks").updatable
    with pytest.raises(ConfigurationError, match="doesn't know"):
        bound.tool_offers("Nope")
