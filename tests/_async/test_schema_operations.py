"""Schema operations for a model: describe, plan, and apply only with the plan's confirmation."""

from typing import Any

import httpx
import pytest

from pyquickbase import (
    AsyncQuickbase,
    ConfigurationError,
    InvalidConfirmationError,
    InvalidValueError,
    Policy,
    SchemaChangeResult,
    SchemaPlan,
    allow,
    tables,
    tool_error,
    tool_result,
)
from pyquickbase._confirm import key_id
from tests.schema_fake import APP, PROJECTS, TASKS, FakeApp

pytestmark = pytest.mark.anyio

NEW_FIELD = {"action": "create_field", "table": "Tasks", "label": "Due", "type": "date"}


def client(fake: FakeApp, **kwargs: Any) -> AsyncQuickbase:
    http = httpx.AsyncClient(transport=httpx.MockTransport(fake))
    return AsyncQuickbase(realm="acme", token="t", http_client=http, **kwargs)


def actions(schema: dict[str, Any]) -> list[str]:
    items = schema["properties"]["changes"]["items"]["oneOf"]
    return [item["properties"]["action"]["const"] for item in items]


async def test_a_plan_then_its_confirmation_applies_the_changes() -> None:
    fake = FakeApp()
    async with client(fake) as qb:
        app = qb.app(APP)
        plan = await app.operation("preview_schema_changes")
        apply = await app.operation("apply_schema_changes")
        shown = tool_result(await plan.run({"changes": [NEW_FIELD]}))
        assert shown["changes"][0]["description"] == 'Add field "Due" (date) to Tasks.'
        assert shown["expires_at"].endswith("Z")
        assert not fake.writes()
        result = await apply.run({"changes": [NEW_FIELD], "confirmation": shown["confirmation"]})
    assert isinstance(result, SchemaChangeResult)
    assert tool_result(result)["applied"][0]["description"] == 'Add field "Due" (date) to Tasks.'
    assert fake.writes() == [("POST", "/fields")]


async def test_a_plan_and_its_apply_share_a_confirmation_across_spellings() -> None:
    fake = FakeApp()
    async with client(fake) as qb:
        app = qb.app(APP)
        plan = await app.operation("preview_schema_changes")
        apply = await app.operation("apply_schema_changes")
        guessed = {"kind": "Create Field", "table": "Tasks", "label": "Due", "type": "date"}
        shown = tool_result(await plan.run({"changes": [guessed]}))
        await apply.run({"changes": [NEW_FIELD], "confirmation": shown["confirmation"]})
    assert fake.writes() == [("POST", "/fields")]


@pytest.mark.parametrize(
    ("confirmation", "match"),
    [
        (None, "needs the confirmation that preview_schema_changes returns"),
        ("OWN.1.x", "has expired"),
    ],
)
async def test_apply_needs_a_current_confirmation(confirmation: Any, match: str) -> None:
    fake = FakeApp()
    async with client(fake) as qb:
        apply = await qb.app(APP).operation("apply_schema_changes")
        arguments: dict[str, Any] = {"changes": [NEW_FIELD]}
        if confirmation is not None:
            own = key_id(qb._transport.confirmation_key)  # pyright: ignore[reportPrivateUsage]
            arguments["confirmation"] = confirmation.replace("OWN", own)
        with pytest.raises(InvalidConfirmationError, match=match):
            await apply.run(arguments)
    assert not fake.writes()


async def test_a_confirmation_only_applies_the_changes_it_was_given_for() -> None:
    fake = FakeApp()
    async with client(fake) as qb:
        app = qb.app(APP)
        confirmation = await (await app.operation("preview_schema_changes")).run(
            {"changes": [NEW_FIELD]}
        )
        other = {**NEW_FIELD, "label": "Deadline"}
        with pytest.raises(InvalidConfirmationError, match="these arguments differ"):
            await (await app.operation("apply_schema_changes")).run(
                {"changes": [other], "confirmation": confirmation.confirmation}
            )
    assert not fake.writes()


async def test_a_confirmation_is_refused_once_the_schema_changes() -> None:
    fake = FakeApp()
    change = {"action": "update_field", "table": "Tasks", "field": "Code", "label": "Ref"}
    async with client(fake) as qb:
        app = qb.app(APP)
        plan = await (await app.operation("preview_schema_changes")).run({"changes": [change]})
        fake.fields[TASKS][7]["unique"] = True  # Someone changes the field in the UI.
        with pytest.raises(InvalidConfirmationError, match="the schema has changed since"):
            await (await app.operation("apply_schema_changes")).run(
                {"changes": [change], "confirmation": plan.confirmation}
            )
    assert not fake.writes()


def adding(label: str, table: str = "Tasks", **more: Any) -> dict[str, Any]:
    return {"action": "create_field", "table": table, "label": label, "type": "text", **more}


async def preview(fake: FakeApp, key: bytes, *changes: dict[str, Any]) -> str:
    """A confirmation from a client whose policy is bound to the app as it is now."""
    async with client(fake, policy=builder(fake), confirmation_key=key) as qb:
        operation = await qb.app(APP).operation("preview_schema_changes")
        return (await operation.run({"changes": list(changes)})).confirmation


async def apply(fake: FakeApp, key: bytes, confirmation: str, *changes: dict[str, Any]) -> Any:
    async with client(fake, policy=builder(fake), confirmation_key=key) as qb:
        operation = await qb.app(APP).operation("apply_schema_changes")
        return await operation.run({"changes": list(changes), "confirmation": confirmation})


def builder(fake: FakeApp) -> Any:
    verbs = ("create_field", "update_field", "delete_field", "formula", "summary")
    return fake.bind(allow.read(tables.all()), allow.schema(tables.all(), *verbs))


@pytest.mark.parametrize("table", ["Projects", "Tasks"])
async def test_changes_that_only_add_can_be_planned_side_by_side(table: str) -> None:
    fake, key = FakeApp(), bytes(range(32))
    first, second = adding("Phase"), adding("Region", table)
    confirmed = [await preview(fake, key, first), await preview(fake, key, second)]
    await apply(fake, key, confirmed[0], first)
    # The app has gained a field, and the client's policy is bound to it as it is now.
    await apply(fake, key, confirmed[1], second)
    assert fake.writes() == [("POST", "/fields")] * 2


async def test_an_addition_is_refused_once_its_name_is_taken() -> None:
    fake, key = FakeApp(), bytes(range(32))
    confirmed = await preview(fake, key, adding("Phase"))
    await apply(
        fake,
        key,
        await preview(fake, key, adding("Phase", type="date")),
        adding("Phase", type="date"),
    )
    with pytest.raises(InvalidConfirmationError, match="the schema has changed since"):
        await apply(fake, key, confirmed, adding("Phase"))
    assert fake.writes() == [("POST", "/fields")]


async def test_an_addition_is_refused_once_a_field_it_uses_changes() -> None:
    fake, key = FakeApp(), bytes(range(32))
    change = adding("Twice", type="text", formula='[Code] & "!"')
    confirmed = await preview(fake, key, change)
    fake.fields[TASKS][7]["unique"] = True  # Code
    with pytest.raises(InvalidConfirmationError, match="the schema has changed since"):
        await apply(fake, key, confirmed, change)
    assert not fake.writes()


async def test_a_summary_is_refused_once_a_field_its_filter_uses_changes() -> None:
    fake, key = FakeApp(), bytes(range(32))
    change = {
        "action": "create_summary_field", "child_table": "Tasks", "foreign_key": "Project",
        "label": "Open Tasks", "function": "count", "where": "{7.EX.'Open'}",
    }  # fmt: skip
    confirmed = await preview(fake, key, change)
    fake.fields[TASKS][6]["label"] = "State"  # Status
    with pytest.raises(InvalidConfirmationError, match="the schema has changed since"):
        await apply(fake, key, confirmed, change)
    assert not fake.writes()


async def test_a_change_to_a_field_holds_while_other_tables_gain_fields() -> None:
    fake, key = FakeApp(), bytes(range(32))
    change = {"action": "update_field", "table": "Tasks", "field": "Code", "label": "Ref"}
    confirmed = await preview(fake, key, change)
    await apply(
        fake,
        key,
        await preview(fake, key, adding("Region", "Projects")),
        adding("Region", "Projects"),
    )
    await apply(fake, key, confirmed, change)
    # Its own table is another matter, as what's changed there may depend on what was added.
    change = {"action": "delete_field", "table": "Tasks", "field": "Ref"}
    confirmed = await preview(fake, key, change)
    await apply(fake, key, await preview(fake, key, adding("Phase")), adding("Phase"))
    with pytest.raises(InvalidConfirmationError, match="the schema has changed since"):
        await apply(fake, key, confirmed, change)


async def test_a_plan_with_blockers_or_nothing_to_do_gives_no_confirmation() -> None:
    fake = FakeApp()
    async with client(fake) as qb:
        plan = await qb.app(APP).operation("preview_schema_changes")
        blocked = await plan.run({"changes": [{**NEW_FIELD, "label": "Hours"}]})
        done = await plan.run(
            {"changes": [{"action": "create_field", "table": "Tasks", "label": "Hours",
                          "type": "numeric"}]}
        )  # fmt: skip
    assert isinstance(blocked, SchemaPlan)
    assert isinstance(done, SchemaPlan)
    assert (blocked.confirmation, done.confirmation) == ("", "")
    shown = tool_result(blocked)
    assert shown["blockers"]
    assert "confirmation" not in shown


async def test_the_schema_offers_only_what_the_rules_could_allow() -> None:
    fake = FakeApp()
    rules = fake.bind(
        allow.read(TASKS), allow.schema(TASKS, "create_field", field_types=["text", "date"])
    )
    async with client(fake, policy=rules) as qb:
        plan = await qb.app(APP).operation("preview_schema_changes", max_changes=3)
    schema = plan.input_schema
    assert actions(schema) == ["create_field"]
    item = schema["properties"]["changes"]["items"]["oneOf"][0]
    assert item["properties"]["type"]["enum"] == ["text", "date"]
    assert "formula" not in item["properties"]
    assert "one of Tasks." in item["properties"]["table"]["description"]
    assert schema["properties"]["changes"]["maxItems"] == 3


async def test_a_change_the_tool_doesnt_offer_is_refused() -> None:
    fake = FakeApp()
    rules = fake.bind(allow.read(TASKS), allow.schema(TASKS, "create_field"))
    async with client(fake, policy=rules) as qb:
        plan = await qb.app(APP).operation("preview_schema_changes", max_changes=1)
        with pytest.raises(InvalidValueError, match="isn't one this tool offers: create_field"):
            await plan.run({"changes": [{"action": "delete_table", "table": "Tasks"}]})
        with pytest.raises(InvalidValueError, match="at most 1"):
            await plan.run({"changes": [NEW_FIELD, NEW_FIELD]})
        with pytest.raises(InvalidValueError, match="doesn't take: confirmation"):
            await plan.run({"changes": [NEW_FIELD], "confirmation": "x"})


async def test_a_client_that_cant_change_the_schema_cant_offer_it() -> None:
    async with client(FakeApp(), policy=Policy.read_only()) as qb:
        with pytest.raises(ConfigurationError, match="allows no schema change"):
            await qb.app(APP).operation("preview_schema_changes")
        assert (await qb.app(APP).operation("describe_schema")).name == "describe_schema"
    with pytest.raises(ConfigurationError, match="name must be one of"):
        async with client(FakeApp()) as qb:
            await qb.app(APP).operation("drop_app")  # pyright: ignore[reportArgumentType]


async def test_describe_shows_what_the_client_can_read() -> None:
    fake = FakeApp()
    reads = fake.bind(allow.read(TASKS, [6, 9, 10, 11]), allow.read(PROJECTS, [6]))
    async with client(fake, policy=reads) as qb:
        describe = await qb.app(APP).operation("describe_schema")
        everything = tool_result(await describe.run({}))
        only = tool_result(await describe.run({"tables": ["Projects"]}))
        with pytest.raises(InvalidValueError, match="no table 'jobs'"):
            await describe.run({"tables": ["Jobs"]})
    tasks = everything["tables"][0]
    assert [item["label"] for item in tasks["fields"]] == [
        "Record ID#", "Hours", "Project", "Double", "Project - Name"
    ]  # fmt: skip
    assert tasks["fields"][3]["formula"] == "[Hours] * 2"
    assert tasks["relationships"] == [
        {
            "parent_table": "Projects",
            "parent_table_id": PROJECTS,
            "foreign_key": "Project",
            "lookups": [],
        }
    ]
    assert [item["name"] for item in only["tables"]] == ["Projects"]


async def test_a_refused_confirmation_says_how_to_get_one() -> None:  # F20
    fake = FakeApp()
    async with client(fake) as qb:
        apply = await qb.app(APP).operation("apply_schema_changes")
        own = key_id(qb._transport.confirmation_key)  # pyright: ignore[reportPrivateUsage]
        with pytest.raises(InvalidConfirmationError) as missing:
            await apply.run({"changes": [NEW_FIELD], "confirmation": f"{own}.1.x"})
        error = tool_error(missing.value)["error"]
        assert error["code"] == "needs_confirmation"
        assert "Preview the same change again" in error["hint"]
        assert "a preview's confirmation lasts 15 minutes" in error["message"]
        async with client(fake) as other:
            elsewhere = await (await other.app(APP).operation("preview_schema_changes")).run(
                {"changes": [NEW_FIELD]}
            )
        with pytest.raises(InvalidConfirmationError, match="another client or server process"):
            await apply.run({"changes": [NEW_FIELD], "confirmation": elsewhere.confirmation})


async def test_a_confirmation_from_a_client_with_another_policy_doesnt_match() -> None:
    fake = FakeApp()
    key = bytes(range(32))
    wide = fake.bind(allow.read(tables.all()), allow.schema(TASKS, "create_field"))
    narrow = fake.bind(allow.read(TASKS), allow.schema(TASKS, "create_field"))
    async with client(fake, policy=wide, confirmation_key=key) as qb:
        plan = await (await qb.app(APP).operation("preview_schema_changes")).run(
            {"changes": [NEW_FIELD]}
        )
    async with client(fake, policy=narrow, confirmation_key=key) as other:
        apply = await other.app(APP).operation("apply_schema_changes")
        with pytest.raises(InvalidConfirmationError, match="a client with a different policy"):
            await apply.run({"changes": [NEW_FIELD], "confirmation": plan.confirmation})
    async with client(fake, policy=wide, confirmation_key=key) as same:
        apply = await same.app(APP).operation("apply_schema_changes")
        await apply.run({"changes": [NEW_FIELD], "confirmation": plan.confirmation})
    assert fake.writes() == [("POST", "/fields")]
