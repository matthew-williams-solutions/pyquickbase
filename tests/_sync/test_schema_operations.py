# Generated from the async code by scripts/generate_sync.py. Do not edit.
"""Schema operations for a model: describe, plan, and apply only with the plan's confirmation."""

from typing import Any

import httpx
import pytest

from pyquickbase import (
    ConfigurationError,
    InvalidConfirmationError,
    InvalidValueError,
    Policy,
    Quickbase,
    SchemaChangeResult,
    SchemaPlan,
    allow,
    tables,
    tool_error,
    tool_result,
)
from pyquickbase._confirm import key_id
from tests.schema_fake import APP, PROJECTS, TASKS, FakeApp

NEW_FIELD = {"action": "create_field", "table": "Tasks", "label": "Due", "type": "date"}


def client(fake: FakeApp, **kwargs: Any) -> Quickbase:
    http = httpx.Client(transport=httpx.MockTransport(fake))
    return Quickbase(realm="acme", token="t", http_client=http, **kwargs)


def actions(schema: dict[str, Any]) -> list[str]:
    items = schema["properties"]["changes"]["items"]["oneOf"]
    return [item["properties"]["action"]["const"] for item in items]


def test_a_plan_then_its_confirmation_applies_the_changes() -> None:
    fake = FakeApp()
    with client(fake) as qb:
        app = qb.app(APP)
        plan = app.operation("preview_schema_changes")
        apply = app.operation("apply_schema_changes")
        shown = tool_result(plan.run({"changes": [NEW_FIELD]}))
        assert shown["changes"][0]["description"] == 'Add field "Due" (date) to Tasks.'
        assert shown["expires_at"].endswith("Z")
        assert not fake.writes()
        result = apply.run({"changes": [NEW_FIELD], "confirmation": shown["confirmation"]})
    assert isinstance(result, SchemaChangeResult)
    assert tool_result(result)["applied"][0]["description"] == 'Add field "Due" (date) to Tasks.'
    assert fake.writes() == [("POST", "/fields")]


def test_a_plan_and_its_apply_share_a_confirmation_across_spellings() -> None:
    fake = FakeApp()
    with client(fake) as qb:
        app = qb.app(APP)
        plan = app.operation("preview_schema_changes")
        apply = app.operation("apply_schema_changes")
        guessed = {"kind": "Create Field", "table": "Tasks", "label": "Due", "type": "date"}
        shown = tool_result(plan.run({"changes": [guessed]}))
        apply.run({"changes": [NEW_FIELD], "confirmation": shown["confirmation"]})
    assert fake.writes() == [("POST", "/fields")]


@pytest.mark.parametrize(
    ("confirmation", "match"),
    [
        (None, "needs the confirmation that preview_schema_changes returns"),
        ("OWN.1.x", "has expired"),
    ],
)
def test_apply_needs_a_current_confirmation(confirmation: Any, match: str) -> None:
    fake = FakeApp()
    with client(fake) as qb:
        apply = qb.app(APP).operation("apply_schema_changes")
        arguments: dict[str, Any] = {"changes": [NEW_FIELD]}
        if confirmation is not None:
            own = key_id(qb._transport.confirmation_key)  # pyright: ignore[reportPrivateUsage]
            arguments["confirmation"] = confirmation.replace("OWN", own)
        with pytest.raises(InvalidConfirmationError, match=match):
            apply.run(arguments)
    assert not fake.writes()


def test_a_confirmation_only_applies_the_changes_it_was_given_for() -> None:
    fake = FakeApp()
    with client(fake) as qb:
        app = qb.app(APP)
        confirmation = (app.operation("preview_schema_changes")).run({"changes": [NEW_FIELD]})
        other = {**NEW_FIELD, "label": "Deadline"}
        with pytest.raises(InvalidConfirmationError, match="these arguments differ"):
            (app.operation("apply_schema_changes")).run(
                {"changes": [other], "confirmation": confirmation.confirmation}
            )
    assert not fake.writes()


def test_a_confirmation_is_refused_once_the_schema_changes() -> None:
    fake = FakeApp()
    change = {"action": "update_field", "table": "Tasks", "field": "Code", "label": "Ref"}
    with client(fake) as qb:
        app = qb.app(APP)
        plan = (app.operation("preview_schema_changes")).run({"changes": [change]})
        fake.fields[TASKS][7]["unique"] = True  # Someone changes the field in the UI.
        with pytest.raises(InvalidConfirmationError, match="the schema has changed since"):
            (app.operation("apply_schema_changes")).run(
                {"changes": [change], "confirmation": plan.confirmation}
            )
    assert not fake.writes()


def adding(label: str, table: str = "Tasks", **more: Any) -> dict[str, Any]:
    return {"action": "create_field", "table": table, "label": label, "type": "text", **more}


def preview(fake: FakeApp, key: bytes, *changes: dict[str, Any]) -> str:
    """A confirmation from a client whose policy is bound to the app as it is now."""
    with client(fake, policy=builder(fake), confirmation_key=key) as qb:
        operation = qb.app(APP).operation("preview_schema_changes")
        return (operation.run({"changes": list(changes)})).confirmation


def apply(fake: FakeApp, key: bytes, confirmation: str, *changes: dict[str, Any]) -> Any:
    with client(fake, policy=builder(fake), confirmation_key=key) as qb:
        operation = qb.app(APP).operation("apply_schema_changes")
        return operation.run({"changes": list(changes), "confirmation": confirmation})


def builder(fake: FakeApp) -> Any:
    verbs = ("create_field", "update_field", "delete_field", "formula", "summary")
    return fake.bind(allow.read(tables.all()), allow.schema(tables.all(), *verbs))


@pytest.mark.parametrize("table", ["Projects", "Tasks"])
def test_changes_that_only_add_can_be_planned_side_by_side(table: str) -> None:
    fake, key = FakeApp(), bytes(range(32))
    first, second = adding("Phase"), adding("Region", table)
    confirmed = [preview(fake, key, first), preview(fake, key, second)]
    apply(fake, key, confirmed[0], first)
    # The app has gained a field, and the client's policy is bound to it as it is now.
    apply(fake, key, confirmed[1], second)
    assert fake.writes() == [("POST", "/fields")] * 2


def test_an_addition_is_refused_once_its_name_is_taken() -> None:
    fake, key = FakeApp(), bytes(range(32))
    confirmed = preview(fake, key, adding("Phase"))
    apply(
        fake,
        key,
        preview(fake, key, adding("Phase", type="date")),
        adding("Phase", type="date"),
    )
    with pytest.raises(InvalidConfirmationError, match="the schema has changed since"):
        apply(fake, key, confirmed, adding("Phase"))
    assert fake.writes() == [("POST", "/fields")]


def test_an_addition_is_refused_once_a_field_it_uses_changes() -> None:
    fake, key = FakeApp(), bytes(range(32))
    change = adding("Twice", type="text", formula='[Code] & "!"')
    confirmed = preview(fake, key, change)
    fake.fields[TASKS][7]["unique"] = True  # Code
    with pytest.raises(InvalidConfirmationError, match="the schema has changed since"):
        apply(fake, key, confirmed, change)
    assert not fake.writes()


def test_a_summary_is_refused_once_a_field_its_filter_uses_changes() -> None:
    fake, key = FakeApp(), bytes(range(32))
    change = {
        "action": "create_summary_field", "child_table": "Tasks", "foreign_key": "Project",
        "label": "Open Tasks", "function": "count", "where": "{7.EX.'Open'}",
    }  # fmt: skip
    confirmed = preview(fake, key, change)
    fake.fields[TASKS][6]["label"] = "State"  # Status
    with pytest.raises(InvalidConfirmationError, match="the schema has changed since"):
        apply(fake, key, confirmed, change)
    assert not fake.writes()


def test_a_change_to_a_field_holds_while_other_tables_gain_fields() -> None:
    fake, key = FakeApp(), bytes(range(32))
    change = {"action": "update_field", "table": "Tasks", "field": "Code", "label": "Ref"}
    confirmed = preview(fake, key, change)
    apply(
        fake,
        key,
        preview(fake, key, adding("Region", "Projects")),
        adding("Region", "Projects"),
    )
    apply(fake, key, confirmed, change)
    # Its own table is another matter, as what's changed there may depend on what was added.
    change = {"action": "delete_field", "table": "Tasks", "field": "Ref"}
    confirmed = preview(fake, key, change)
    apply(fake, key, preview(fake, key, adding("Phase")), adding("Phase"))
    with pytest.raises(InvalidConfirmationError, match="the schema has changed since"):
        apply(fake, key, confirmed, change)


def test_a_plan_with_blockers_or_nothing_to_do_gives_no_confirmation() -> None:
    fake = FakeApp()
    with client(fake) as qb:
        plan = qb.app(APP).operation("preview_schema_changes")
        blocked = plan.run({"changes": [{**NEW_FIELD, "label": "Hours"}]})
        done = plan.run(
            {"changes": [{"action": "create_field", "table": "Tasks", "label": "Hours",
                          "type": "numeric"}]}
        )  # fmt: skip
    assert isinstance(blocked, SchemaPlan)
    assert isinstance(done, SchemaPlan)
    assert (blocked.confirmation, done.confirmation) == ("", "")
    shown = tool_result(blocked)
    assert shown["blockers"]
    assert "confirmation" not in shown


def test_the_schema_offers_only_what_the_rules_could_allow() -> None:
    fake = FakeApp()
    rules = fake.bind(
        allow.read(TASKS), allow.schema(TASKS, "create_field", field_types=["text", "date"])
    )
    with client(fake, policy=rules) as qb:
        plan = qb.app(APP).operation("preview_schema_changes", max_changes=3)
    schema = plan.input_schema
    assert actions(schema) == ["create_field"]
    item = schema["properties"]["changes"]["items"]["oneOf"][0]
    assert item["properties"]["type"]["enum"] == ["text", "date"]
    assert "formula" not in item["properties"]
    assert "one of Tasks." in item["properties"]["table"]["description"]
    assert schema["properties"]["changes"]["maxItems"] == 3


def test_a_change_the_tool_doesnt_offer_is_refused() -> None:
    fake = FakeApp()
    rules = fake.bind(allow.read(TASKS), allow.schema(TASKS, "create_field"))
    with client(fake, policy=rules) as qb:
        plan = qb.app(APP).operation("preview_schema_changes", max_changes=1)
        with pytest.raises(InvalidValueError, match="isn't one this tool offers: create_field"):
            plan.run({"changes": [{"action": "delete_table", "table": "Tasks"}]})
        with pytest.raises(InvalidValueError, match="at most 1"):
            plan.run({"changes": [NEW_FIELD, NEW_FIELD]})
        with pytest.raises(InvalidValueError, match="doesn't take: confirmation"):
            plan.run({"changes": [NEW_FIELD], "confirmation": "x"})


def test_a_client_that_cant_change_the_schema_cant_offer_it() -> None:
    with client(FakeApp(), policy=Policy.read_only()) as qb:
        with pytest.raises(ConfigurationError, match="allows no schema change"):
            qb.app(APP).operation("preview_schema_changes")
        assert (qb.app(APP).operation("describe_schema")).name == "describe_schema"
    with pytest.raises(ConfigurationError, match="name must be one of"):
        with client(FakeApp()) as qb:
            qb.app(APP).operation("drop_app")  # pyright: ignore[reportArgumentType]


def test_describe_shows_what_the_client_can_read() -> None:
    fake = FakeApp()
    reads = fake.bind(allow.read(TASKS, [6, 9, 10, 11]), allow.read(PROJECTS, [6]))
    with client(fake, policy=reads) as qb:
        describe = qb.app(APP).operation("describe_schema")
        everything = tool_result(describe.run({}))
        only = tool_result(describe.run({"tables": ["Projects"]}))
        with pytest.raises(InvalidValueError, match="no table 'jobs'"):
            describe.run({"tables": ["Jobs"]})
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


def test_a_refused_confirmation_says_how_to_get_one() -> None:  # F20
    fake = FakeApp()
    with client(fake) as qb:
        apply = qb.app(APP).operation("apply_schema_changes")
        own = key_id(qb._transport.confirmation_key)  # pyright: ignore[reportPrivateUsage]
        with pytest.raises(InvalidConfirmationError) as missing:
            apply.run({"changes": [NEW_FIELD], "confirmation": f"{own}.1.x"})
        error = tool_error(missing.value)["error"]
        assert error["code"] == "needs_confirmation"
        assert "Preview the same change again" in error["hint"]
        assert "a preview's confirmation lasts 15 minutes" in error["message"]
        with client(fake) as other:
            elsewhere = (other.app(APP).operation("preview_schema_changes")).run(
                {"changes": [NEW_FIELD]}
            )
        with pytest.raises(InvalidConfirmationError, match="another client or server process"):
            apply.run({"changes": [NEW_FIELD], "confirmation": elsewhere.confirmation})


def test_a_confirmation_from_a_client_with_another_policy_doesnt_match() -> None:
    fake = FakeApp()
    key = bytes(range(32))
    wide = fake.bind(allow.read(tables.all()), allow.schema(TASKS, "create_field"))
    narrow = fake.bind(allow.read(TASKS), allow.schema(TASKS, "create_field"))
    with client(fake, policy=wide, confirmation_key=key) as qb:
        plan = (qb.app(APP).operation("preview_schema_changes")).run({"changes": [NEW_FIELD]})
    with client(fake, policy=narrow, confirmation_key=key) as other:
        apply = other.app(APP).operation("apply_schema_changes")
        with pytest.raises(InvalidConfirmationError, match="a client with a different policy"):
            apply.run({"changes": [NEW_FIELD], "confirmation": plan.confirmation})
    with client(fake, policy=wide, confirmation_key=key) as same:
        apply = same.app(APP).operation("apply_schema_changes")
        apply.run({"changes": [NEW_FIELD], "confirmation": plan.confirmation})
    assert fake.writes() == [("POST", "/fields")]
