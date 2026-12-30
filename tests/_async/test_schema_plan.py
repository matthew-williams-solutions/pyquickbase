"""Planning schema changes and applying the plan, against a fake app that keeps its state."""

from dataclasses import replace
from typing import Any

import httpx
import pytest

from pyquickbase import (
    AsyncQuickbase,
    CreateField,
    CreateLookupField,
    CreateRelationship,
    CreateSummaryField,
    CreateTable,
    DeleteField,
    DeleteRelationship,
    DeleteTable,
    InvalidValueError,
    PolicyRefusedError,
    QuickbaseError,
    SchemaChangeError,
    SchemaMismatchError,
    SetKeyField,
    UpdateField,
    UpdateTable,
    allow,
    deny,
    fields,
    tables,
    tool_error,
    tool_result,
)
from pyquickbase._decision import SCHEMA_VERBS
from tests.schema_fake import FakeApp

ANY_SCHEMA = allow.schema(tables.all(), *SCHEMA_VERBS)
"""What a client without write rules could do."""

pytestmark = pytest.mark.anyio

APP = "bq1234567"
TASKS = "bqtasks"
PROJECTS = "bqprojects"


def client(fake: FakeApp, **kwargs: Any) -> AsyncQuickbase:
    http = httpx.AsyncClient(transport=httpx.MockTransport(fake))
    return AsyncQuickbase(realm="acme", token="t", http_client=http, **kwargs)


async def test_a_plan_changes_nothing_and_says_what_each_change_does() -> None:
    fake = FakeApp()
    changes = [
        CreateField(table="Tasks", label="Due", type="date", help_text="When it's due."),
        UpdateField(table="Tasks", field="Status", choices=("Open", "Done", "Blocked")),
        UpdateTable(table="Projects", description="Client work."),
    ]
    async with client(fake) as qb:
        plan = await qb.app(APP).preview_schema_changes(changes)
    assert not fake.writes()
    assert [item.status for item in plan.changes] == ["ready"] * 3
    assert [item.risk for item in plan.changes] == ["additive", "modifying", "modifying"]
    created, updated, renamed = plan.changes
    assert created.description == 'Add field "Due" (date) to Tasks.'
    assert set(created.settings) == {"label", "type", "help_text"}
    assert updated.settings["choices"].before == ["Open", "Done"]
    assert updated.settings["choices"].after == ["Open", "Done", "Blocked"]
    assert renamed.settings["description"].after == "Client work."
    assert created.url is not None
    assert created.url.endswith(f"/table/{TASKS}/action/listfields")
    assert plan.has_changes
    assert not plan.blockers


async def test_applying_a_plan_makes_its_changes_in_order() -> None:
    fake = FakeApp()
    changes = [
        CreateTable(name="Visits", single_record_name="Visit"),
        CreateField(table="Visits", label="Notes", type="text"),
        CreateRelationship(child_table="Visits", parent_table="Projects", foreign_key="Project"),
        CreateLookupField(child_table="Visits", foreign_key="Project", parent_field="Name"),
        CreateSummaryField(
            child_table="Visits", foreign_key="Project", label="Visits", function="count"
        ),
    ]
    async with client(fake) as qb:
        app = qb.app(APP)
        plan = await app.preview_schema_changes(changes)
        assert [item.status for item in plan.changes] == ["ready"] * 5, plan.blockers
        result = await app.apply_schema_changes(plan)
        assert len(result.applied) == 5
        again = await app.preview_schema_changes(changes)
    assert [item.status for item in again.changes] == ["already_done"] * 5
    visits = next(item for item in fake.tables.values() if item["name"] == "Visits")
    labels = [item["label"] for item in fake.fields[visits["id"]]]
    assert labels[-3:] == ["Notes", "Project", "Project - Name"]
    assert fake.fields[PROJECTS][-1]["label"] == "Visits"


async def test_a_change_the_app_already_has_is_no_change() -> None:
    fake = FakeApp()
    changes = [
        CreateTable(name="tasks"),
        CreateField(table="Tasks", label="Hours", type="numeric"),
        CreateField(table="Tasks", label="Double", type="numeric", formula="[Hours] * 2"),
        UpdateField(table="Tasks", field="Code", label="Code"),
        CreateRelationship(child_table="Tasks", parent_table="Projects", foreign_key="Project"),
        CreateSummaryField(
            child_table="Tasks", foreign_key="Project", label="Total Hours", child_field="Hours"
        ),
    ]
    async with client(fake) as qb:
        plan = await qb.app(APP).preview_schema_changes(changes)
        result = await qb.app(APP).apply_schema_changes(plan)
    assert [item.status for item in plan.changes] == ["already_done"] * 6
    assert not plan.has_changes
    assert (result.applied, len(result.already_done)) == ((), 6)
    assert not fake.writes()


@pytest.mark.parametrize(
    ("change", "match"),
    [
        (CreateField(table="Jobs", label="X", type="text"), "There's no table 'Jobs'"),
        (UpdateField(table="Tasks", field="Nope", label="X"), "Tasks has no field 'Nope'"),
        (CreateField(table="Tasks", label="hours", type="text"), 'already has a field labeled'),
        (UpdateField(table="Tasks", field="Hours", formula="1"), "isn't a formula field"),
        (UpdateField(table="Tasks", field="Code", label="Hours"), "already has a field labeled"),
        (DeleteField(table="Tasks", field="Record ID#"), "built into every table"),
        (UpdateTable(table="Tasks", name="projects"), "already named Projects"),
        (CreateRelationship(child_table="Tasks", parent_table="Projects", foreign_key="Code"),
         'already has a field labeled "Code"'),
        (CreateLookupField(child_table="Tasks", foreign_key="Owner", parent_field="Name"),
         'no relationship with the foreign key "Owner"'),
        (CreateSummaryField(child_table="Tasks", foreign_key="Project", label="N", function="count",
                            child_field="Hours"), "takes no child_field"),
        (CreateSummaryField(child_table="Tasks", foreign_key="Project", label="N"),
         "needs the child"),
    ],
)  # fmt: skip
async def test_a_change_that_cant_be_made_blocks_the_plan(change: Any, match: str) -> None:
    fake = FakeApp()
    async with client(fake) as qb:
        app = qb.app(APP)
        plan = await app.preview_schema_changes([change])
        assert plan.changes[0].status == "blocked"
        assert any(match in item for item in plan.blockers), plan.blockers
        with pytest.raises(InvalidValueError, match="nothing was changed"):
            await app.apply_schema_changes(plan)
    assert not fake.writes()


async def test_a_plan_counts_what_a_deletion_loses_and_what_uses_it() -> None:
    fake = FakeApp()
    fake.counts = {f"{TASKS} {{6.XEX.''}}": 12, f"{TASKS} ": 40}
    async with client(fake) as qb:
        plan = await qb.app(APP).preview_schema_changes(
            [DeleteField(table="Tasks", field="Hours"), DeleteTable(table="Tasks")]
        )
    hours, table = plan.changes
    assert (hours.risk, hours.affected_records) == ("destructive", 12)
    assert "12 records lose a value in it." in hours.warnings
    assert any('"Double"' in item for item in hours.warnings)
    assert any("Summaries on Projects" in item and "Total Hours" in item for item in hours.warnings)
    assert table.affected_records == 40
    assert any("child of Projects" in item for item in table.warnings)


async def test_making_a_field_required_needs_every_record_to_have_a_value() -> None:
    fake = FakeApp()
    fake.counts = {f"{TASKS} {{8.EX.''}}": 3, f"{TASKS} ": 5}
    async with client(fake) as qb:
        plan = await qb.app(APP).preview_schema_changes(
            [
                UpdateField(table="Tasks", field="Code", required=True),
                CreateField(table="Tasks", label="Owner", type="text", required=True),
            ]
        )
    assert plan.changes[0].blockers == (
        "3 records have no value in it, so it can't be required yet. Fill them in first.",
    )
    assert "has records" in plan.changes[1].blockers[0]


async def test_deleting_a_relationship_lists_what_goes_with_it() -> None:
    fake = FakeApp()
    async with client(fake) as qb:
        app = qb.app(APP)
        plan = await app.preview_schema_changes(
            [DeleteRelationship(child_table="Tasks", foreign_key="Project")]
        )
        warnings = " ".join(plan.changes[0].warnings)
        assert '"Project - Name"' in warnings
        assert '"Total Hours"' in warnings
        await app.apply_schema_changes(plan)
    assert fake.writes() == [("DELETE", f"/tables/{TASKS}/relationship/9")]


async def test_a_plan_is_refused_if_the_schema_changed_since() -> None:
    fake = FakeApp()
    async with client(fake) as qb:
        app = qb.app(APP)
        plan = await app.preview_schema_changes(
            [UpdateField(table="Tasks", field="Code", label="Ref")]
        )
        fake.fields[TASKS][7]["label"] = "Reference"  # Someone renames it in the UI.
        with pytest.raises(SchemaMismatchError, match="changed since"):
            await app.apply_schema_changes(plan)
    assert not fake.writes()


async def test_an_unrelated_change_doesnt_spoil_a_plan() -> None:
    fake = FakeApp()
    async with client(fake) as qb:
        app = qb.app(APP)
        plan = await app.preview_schema_changes(
            [UpdateField(table="Tasks", field="Code", label="Ref")]
        )
        fake.fields[TASKS][6]["properties"]["choices"].append("Waiting")
        await app.apply_schema_changes(plan)
    assert fake.writes() == [("POST", "/fields/8")]


async def test_a_failure_stops_the_plan_and_says_what_was_made() -> None:
    fake = FakeApp()
    changes = [
        CreateField(table="Tasks", label="A", type="text"),
        UpdateTable(table="Tasks", description="x"),
        CreateField(table="Tasks", label="B", type="text"),
    ]
    async with client(fake) as qb:
        app = qb.app(APP)
        plan = await app.preview_schema_changes(changes)
        fake.fail = f"POST /tables/{TASKS}"
        with pytest.raises(SchemaChangeError, match="1 after it weren't attempted") as caught:
            await app.apply_schema_changes(plan)
        result = caught.value.result
        assert [item.change for item in result.applied] == [changes[0]]
        assert result.failed is not None
        assert result.failed.change == changes[1]
        assert [item.change for item in result.not_attempted] == [changes[2]]
        assert tool_error(caught.value)["error"]["data_changed"] == "partly"
        fake.fail = None
        again = await app.preview_schema_changes(changes)
    assert [item.status for item in again.changes] == ["already_done", "ready", "ready"]


async def test_a_plan_reports_what_the_clients_limits_would_refuse() -> None:
    fake = FakeApp()
    policy = fake.bind(allow.read(TASKS), allow.schema(TASKS, "create_field", field_types=["text"]))
    async with client(fake, policy=policy) as qb:
        plan = await qb.app(APP).preview_schema_changes(
            [
                CreateField(table="Tasks", label="Due", type="date"),
                DeleteField(table="Tasks", field="Code"),
                CreateField(table="Tasks", label="Note", type="text", unique=True),
            ]
        )
    due, code, note = plan.changes
    assert "only allows fields of type text" in due.blockers[0]
    assert "deleting Code (8) in Tasks" in code.blockers[0]
    assert "changing Code (8) in Tasks" not in note.blockers[0]
    assert "changing" in note.blockers[0]


async def test_a_plan_reports_a_formula_that_reads_too_much() -> None:
    fake = FakeApp()
    reads = allow.read(TASKS, [6, 7, 8, 10], filter=[6, 7, 8, 9, 10])
    async with client(fake, policy=fake.bind(reads, ANY_SCHEMA)) as qb:
        plan = await qb.app(APP).preview_schema_changes(
            [
                CreateField(table="Tasks", label="Key", type="numeric", formula="[Project] + 1"),
                CreateField(table="Tasks", label="Triple", type="numeric", formula="[Hours] * 3"),
            ]
        )
    assert "uses [Project]" in plan.changes[0].blockers[0]
    assert plan.changes[1].status == "ready"


async def test_preview_schema_changes_needs_a_change() -> None:
    async with client(FakeApp()) as qb:
        with pytest.raises(InvalidValueError, match="at least one"):
            await qb.app(APP).preview_schema_changes([])


# Findings from testing the schema tools by hand. Each names its finding.


async def test_a_formula_may_use_a_field_made_earlier_in_the_plan() -> None:  # F1
    changes = [
        CreateField(table="Tasks", label="Base", type="numeric"),
        CreateField(table="Tasks", label="Twice", type="numeric", formula="[Base] * 2"),
    ]
    fake = FakeApp()
    every = fake.bind(allow.read(TASKS), ANY_SCHEMA)
    listed = fake.bind(allow.read(TASKS, [6, 8]), ANY_SCHEMA)
    async with client(FakeApp(), policy=every) as qb:
        plan = await qb.app(APP).preview_schema_changes(changes)
    assert [item.status for item in plan.changes] == ["ready", "ready"], plan.blockers
    async with client(FakeApp(), policy=listed) as qb:
        plan = await qb.app(APP).preview_schema_changes(changes)
    # A new field gets new_fields, and isn't one of the fields the rule names, so it's hidden.
    assert "uses [Base]" in plan.changes[1].blockers[0]


def add_owners(fake: FakeApp) -> None:
    """Another parent of Tasks, whose Full Name has the same ID as Projects' Name."""
    fake.tables["bqowners"] = {"id": "bqowners", "name": "Owners", "description": "",
                               "keyFieldId": 3}  # fmt: skip
    fake.fields["bqowners"] = [
        *fake.built_in(),
        {"id": 6, "label": "Full Name", "fieldType": "text"},
    ]
    fake.fields[TASKS] += [
        {"id": 12, "label": "Owner", "fieldType": "numeric", "properties": {"foreignKey": True}},
        {"id": 13, "label": "Owner - Full Name", "fieldType": "text", "mode": "lookup",
         "properties": {"lookupReferenceFieldId": 12, "lookupTargetFieldId": 6}},
    ]  # fmt: skip
    fake.relationships.append(
        {"id": 12, "parentTableId": "bqowners", "childTableId": TASKS,
         "foreignKeyField": {"id": 12, "label": "Owner"}}
    )  # fmt: skip


async def test_a_deletion_only_lists_lookups_of_that_table() -> None:  # F13
    fake = FakeApp()
    add_owners(fake)
    async with client(fake) as qb:
        plan = await qb.app(APP).preview_schema_changes(
            [DeleteField(table="Projects", field="Name")]
        )
    lookups = [item for item in plan.changes[0].warnings if item.startswith("Lookups")]
    assert lookups == ['Lookups on Tasks stop working: "Project - Name".']


async def test_a_deletion_follows_formulas_to_what_uses_them() -> None:  # F22, F15
    fake = FakeApp()
    fake.fields[TASKS][9]["properties"]["formula"] = "[_FID_6] * 2"  # Double, by Hours' ID
    fake.fields[PROJECTS].append(
        {"id": 8, "label": "Total Double", "fieldType": "numeric", "mode": "summary",
         "properties": {"summaryReferenceFieldId": 9, "summaryTargetFieldId": 10,
                        "summaryFunction": "SUM"}}
    )  # fmt: skip
    async with client(fake) as qb:
        plan = await qb.app(APP).preview_schema_changes([DeleteField(table="Tasks", field="Hours")])
    warnings = plan.changes[0].warnings
    assert any('"Double"' in item and item.startswith("Formulas") for item in warnings)
    assert 'Summaries on Projects stop working, through "Double": "Total Double".' in warnings


async def test_deleting_a_field_says_where_quickbase_uses_it() -> None:
    fake = FakeApp()
    fake.usage[(TASKS, 8)] = {"reports": 2, "forms": 1, "tableRules": 1}
    async with client(fake) as qb:
        app = qb.app(APP)
        used = await app.preview_schema_changes([DeleteField(table="Tasks", field="Code")])
        unused = await app.preview_schema_changes([DeleteField(table="Tasks", field="Status")])
    assert (
        "Quickbase lists it in 2 reports, 1 form and 1 table rule, which lose it or stop working."
        in used.changes[0].warnings
    )
    assert not any("Quickbase lists it" in item for item in unused.changes[0].warnings)


async def test_a_plan_still_works_when_usage_cant_be_read() -> None:
    fake = FakeApp()
    fake.fail = "GET /fields/usage"
    async with client(fake) as qb:
        plan = await qb.app(APP).preview_schema_changes([DeleteField(table="Tasks", field="Code")])
    assert plan.changes[0].status == "ready"
    assert "Quickbase didn't say where else it's used" in plan.changes[0].warnings[-1]


async def test_a_summary_can_filter_its_child_records() -> None:
    fake = FakeApp()
    change = CreateSummaryField(
        child_table="Tasks", foreign_key="Project", label="Open Hours", child_field="Hours",
        where=" {7.EX.'Open'} ",
    )  # fmt: skip
    async with client(fake) as qb:
        app = qb.app(APP)
        plan = await app.preview_schema_changes([change])
        planned = plan.changes[0]
        assert planned.status == "ready", plan.blockers
        assert planned.settings["where"].after == "{7.EX.'Open'}"
        assert planned.description.endswith("its Tasks records that match {7.EX.'Open'}.")
        await app.apply_schema_changes(plan)
        again = await app.preview_schema_changes([change])
        other = await app.preview_schema_changes(
            [CreateSummaryField(child_table="Tasks", foreign_key="Project", label="Open Hours",
                                child_field="Hours")]
        )  # fmt: skip
    assert fake.fields[PROJECTS][-1]["properties"]["summaryQuery"] == "{7.EX.'Open'}"
    assert again.changes[0].status == "already_done"
    assert other.changes[0].status == "blocked"


@pytest.mark.parametrize(
    ("where", "match"),
    [("{nonsense", "expected"), ("{99.EX.1}", "field 99 doesn't exist")],
)
async def test_a_summary_filter_quickbase_would_save_broken_blocks_the_plan(
    where: str, match: str
) -> None:
    change = CreateSummaryField(
        child_table="Tasks", foreign_key="Project", label="X", child_field="Hours", where=where
    )
    async with client(FakeApp()) as qb:
        plan = await qb.app(APP).preview_schema_changes([change])
    assert plan.changes[0].status == "blocked"
    assert any("filter can't be used" in item and match in item for item in plan.blockers)


async def test_deleting_a_field_a_summary_filters_on_warns() -> None:
    fake = FakeApp()
    fake.fields[PROJECTS].append(
        {"id": 8, "label": "Open Hours", "fieldType": "numeric", "mode": "summary",
         "properties": {"summaryReferenceFieldId": 9, "summaryTargetFieldId": 6,
                        "summaryFunction": "SUM", "summaryQuery": "{7.EX.'Open'}"}}
    )  # fmt: skip
    async with client(fake) as qb:
        plan = await qb.app(APP).preview_schema_changes(
            [DeleteField(table="Tasks", field="Status")]
        )
    assert 'Summaries on Projects stop working: "Open Hours".' in plan.changes[0].warnings


async def test_a_label_a_hidden_field_uses_is_a_blocker() -> None:  # F14
    fake = FakeApp()
    policy = fake.bind(allow.read(TASKS, [6, 7, 8]), allow.schema(TASKS, "create_field"))
    async with client(FakeApp(), policy=policy) as qb:
        hidden = await qb.app(APP).preview_schema_changes(
            [CreateField(table="Tasks", label="double", type="text")]
        )
        free = await qb.app(APP).preview_schema_changes(
            [CreateField(table="Tasks", label="Pay", type="text")]
        )
    assert hidden.changes[0].blockers == (
        "A field you can't see already uses this label, so Quickbase would refuse it. Choose "
        "another label.",
    )
    assert "Double" not in str(hidden)
    assert not free.changes[0].blockers
    assert not free.changes[0].warnings


@pytest.mark.parametrize(
    ("change", "match"),
    [
        (CreateField(table="Tasks", label="Kind", type="text", choices=("a", "b")),
         "not a text field"),
        (UpdateField(table="Tasks", field="Code", choices=("a",)), "not a text field"),
    ],
)  # fmt: skip
async def test_choices_only_go_on_fields_that_take_them(change: Any, match: str) -> None:  # F17
    async with client(FakeApp()) as qb:
        plan = await qb.app(APP).preview_schema_changes([change])
    assert match in plan.changes[0].blockers[0]


async def test_a_label_that_only_differs_in_spaces_is_another_field() -> None:  # F16
    # Quickbase keeps a label's spaces exactly, so these are new fields, which look like old ones.
    async with client(FakeApp()) as qb:
        plan = await qb.app(APP).preview_schema_changes(
            [
                CreateField(table="Tasks", label="  Hours ", type="numeric"),
                UpdateField(table="Tasks", field="Code", label="Double "),
                CreateField(table="Tasks", label="Notes", type="text"),
            ]
        )
    hours, code, notes = plan.changes
    assert hours.status == "ready"
    assert hours.warnings[0].startswith('"  Hours " looks like "Hours", which Tasks already has.')
    assert code.status == "ready"
    assert any('looks like "Double"' in item for item in code.warnings)
    assert not notes.warnings


async def test_a_table_name_matches_ignoring_surrounding_spaces() -> None:  # F16
    # Quickbase refuses a table name in use, ignoring case and surrounding spaces.
    async with client(FakeApp()) as qb:
        plan = await qb.app(APP).preview_schema_changes([CreateTable(name=" tasks ")])
    assert plan.changes[0].status == "already_done"
    assert "ignoring case and spaces" in plan.changes[0].description


async def test_a_plan_says_what_it_can_only_check_when_applied() -> None:  # F17, F18
    async with client(FakeApp()) as qb:
        plan = await qb.app(APP).preview_schema_changes(
            [
                CreateField(table="Tasks", label="Kind", type="text-multiple-choice"),
                CreateField(table="Tasks", label="Late", type="checkbox", formula="[Code] & 'x'"),
            ]
        )
    kind, late = plan.changes
    assert "no choices yet" in kind.warnings[0]
    assert "only checks that the formula's result is a checkbox" in late.warnings[0]
    assert "the changes before it in the plan stay made" in late.warnings[0]


async def test_a_name_that_matches_says_how() -> None:  # F19
    async with client(FakeApp()) as qb:
        plan = await qb.app(APP).preview_schema_changes(
            [
                CreateTable(name="tasks"),
                CreateField(table="Tasks", label="hours", type="numeric"),
            ]
        )
    table, field = plan.changes
    assert table.status == "already_done"
    assert "Later changes to tasks change the existing Tasks" in table.warnings[0]
    assert field.description == 'Tasks already has field "Hours", which matches ignoring case.'


async def test_refusals_name_tables_and_say_what_the_other_table_needs() -> None:  # F3, F4
    fake = FakeApp()
    # A lookup is granted on the child, and needs read access to the parent's field, which this
    # client may only filter on.
    policy = fake.bind(
        allow.read(TASKS),
        allow.filter(PROJECTS, fields.all()),
        allow.schema(TASKS, "lookup", "create_field", field_types=["date"]),
    )
    async with client(fake, policy=policy) as qb:
        plan = await qb.app(APP).preview_schema_changes(
            [
                CreateField(table="Tasks", label="Note", type="text"),
                CreateLookupField(
                    child_table="Tasks", foreign_key="Project", parent_field="Total Hours"
                ),
            ]
        )
    field, lookup = plan.changes
    assert "The table only allows fields of type date" in field.blockers[0]
    assert "adding a field to Tasks" in field.blockers[0]
    assert "Total Hours (7) of Projects" in lookup.blockers[0]


async def test_counts_say_what_they_count() -> None:  # F5, F7, F21
    fake = FakeApp()
    fake.counts = {f"{TASKS} {{8.EX.''}}": 1, f"{TASKS} {{7.EX.'Done'}}": 4, f"{TASKS} ": 5}
    async with client(fake) as qb:
        plan = await qb.app(APP).preview_schema_changes(
            [
                UpdateField(table="Tasks", field="Code", required=True),
                UpdateField(table="Tasks", field="Status", choices=("Open",)),
            ]
        )
    required, choices = plan.changes
    assert required.blockers[0].startswith("1 record has no value in it")
    assert choices.warnings == (
        "These choices are taken away, but records that hold one keep it: 'Done' (4 records hold).",
    )


# What the policy would do once a plan is applied


async def test_a_new_field_says_who_can_read_and_write_it() -> None:
    fake = FakeApp()
    policy = fake.bind(allow.read(TASKS), allow.schema(TASKS, "create_field", "formula"))
    async with client(fake, policy=policy) as qb:
        plan = await qb.app(APP).preview_schema_changes(
            [CreateField(table="Tasks", label="Notes", type="text")]
        )
    assert plan.changes[0].policy_effects == (
        "It can be read, through allow.read('bqtasks').",
        "It can't be written until the policy is bound again.",
    )
    assert tool_result(plan)["changes"][0]["policy_effects"] == list(plan.changes[0].policy_effects)


async def test_a_derived_field_says_which_classes_it_gets_and_what_hides_it() -> None:
    fake = FakeApp()
    policy = fake.bind(
        allow.read(tables.all()),
        allow.schema(TASKS, "create_field", "formula", "lookup"),
        deny.read(TASKS, fields.tagged("sensitive")),
        tags={"sensitive": [("Projects", "Name"), ("Tasks", "Code")]},
    )
    async with client(fake, policy=policy) as qb:
        plan = await qb.app(APP).preview_schema_changes(
            [
                CreateField(table="Tasks", label="Code Copy", type="text", formula="[Hours] & 1"),
                CreateLookupField(
                    child_table="Tasks", foreign_key="Project", parent_field="Name", label="Name"
                ),
            ]
        )
    formula, lookup = plan.changes
    assert not any("class" in item for item in formula.policy_effects)
    assert "Once bound again, it's in tag sensitive." in lookup.policy_effects
    assert "deny.read('bqtasks', fields.tagged('sensitive')) then hides it." in (
        lookup.policy_effects
    )
    assert lookup.status == "ready"


async def test_deleting_the_only_field_a_rule_names_is_a_blocker() -> None:
    fake = FakeApp()
    policy = fake.bind(
        allow.read(TASKS),
        allow.update(TASKS, ["Code"]),
        allow.insert(TASKS, ["Code", "Hours"]),
        allow.schema(TASKS, "delete_field"),
    )
    async with client(fake, policy=policy) as qb:
        plan = await qb.app(APP).preview_schema_changes([DeleteField(table="Tasks", field="Code")])
    (change,) = plan.changes
    assert change.status == "blocked"
    assert change.policy_effects == (
        "allow.update('bqtasks', ['Code']) loses Code (8).",
        "allow.insert('bqtasks', ['Code', 'Hours']) loses Code (8).",
    )
    assert change.blockers == (
        "allow.update('bqtasks', ['Code']) would match nothing once Code (8) is deleted, so it "
        "would no longer mean what it says. Change the rule first, then bind the policy again.",
    )


async def test_deleting_the_only_table_a_rule_names_is_a_blocker() -> None:
    fake = FakeApp()
    policy = fake.bind(
        allow.read([TASKS, PROJECTS]),
        allow.update(PROJECTS, fields.all()),
        allow.schema(PROJECTS, "delete_table"),
    )
    async with client(fake, policy=policy) as qb:
        plan = await qb.app(APP).preview_schema_changes([DeleteTable(table="Projects")])
    (change,) = plan.changes
    assert "allow.read(['bqtasks', 'bqprojects']) loses table Projects." in change.policy_effects
    assert any(item.startswith("allow.update('bqprojects', fields.all()) would match nothing")
               for item in change.blockers)  # fmt: skip


def make_code_unique(fake: FakeApp) -> None:
    next(item for item in fake.fields[TASKS] if item["label"] == "Code")["unique"] = True


async def test_setting_a_key_field_is_planned_and_applied() -> None:
    fake = FakeApp()
    make_code_unique(fake)
    async with client(fake) as qb:
        app = qb.app(APP)
        plan = await app.preview_schema_changes([SetKeyField(table="Tasks", field="Code")])
        [planned] = plan.changes
        assert planned.status == "ready"
        assert planned.risk == "modifying"
        assert planned.settings["key_field"].before == 3
        assert planned.settings["key_field"].after == 8
        assert any("insert()" in item for item in planned.warnings)
        result = await app.apply_schema_changes(plan)
        assert [item.change for item in result.applied] == [planned.change]
        assert (await app.table("Tasks").info()).key_field_id == 8
    assert fake.tables[TASKS]["keyFieldId"] == 8


async def test_a_key_field_already_set_is_done() -> None:
    fake = FakeApp()
    fake.tables[TASKS]["keyFieldId"] = 8
    async with client(fake) as qb:
        plan = await qb.app(APP).preview_schema_changes([SetKeyField(table="Tasks", field="Code")])
    assert plan.changes[0].status == "already_done"


@pytest.mark.parametrize(
    ("field", "match"), [("Hours", "isn't unique"), ("Date Created", "built into")]
)
async def test_a_key_field_must_be_able_to_be_a_key(field: str, match: str) -> None:
    fake = FakeApp()
    async with client(fake) as qb:
        plan = await qb.app(APP).preview_schema_changes([SetKeyField(table="Tasks", field=field)])
    assert plan.changes[0].status == "blocked"
    assert match in plan.blockers[0]


async def test_a_key_field_can_go_back_to_record_id() -> None:
    fake = FakeApp()
    fake.tables[TASKS]["keyFieldId"] = 8
    async with client(fake) as qb:
        app = qb.app(APP)
        plan = await app.preview_schema_changes([SetKeyField(table="Tasks", field="Record ID#")])
        assert plan.changes[0].status == "ready"
        await app.apply_schema_changes(plan)
    assert fake.tables[TASKS]["keyFieldId"] == 3


async def test_a_plan_is_refused_if_the_key_field_changed_since() -> None:
    fake = FakeApp()
    make_code_unique(fake)
    async with client(fake) as qb:
        app = qb.app(APP)
        plan = await app.preview_schema_changes([SetKeyField(table="Tasks", field="Code")])
        fake.tables[TASKS]["keyFieldId"] = 6
        qb.clear_metadata_cache()
        with pytest.raises(SchemaMismatchError):
            await app.apply_schema_changes(plan)
    assert fake.tables[TASKS]["keyFieldId"] == 6


async def test_setting_a_key_field_needs_its_grant() -> None:
    fake = FakeApp()
    make_code_unique(fake)
    without = fake.bind(allow.read(tables.all()), allow.schema(tables.all(), "create_field"))
    async with client(fake, policy=without) as qb:
        plan = await qb.app(APP).preview_schema_changes([SetKeyField(table="Tasks", field="Code")])
    assert plan.changes[0].status == "blocked"
    assert "set_key_field" in plan.blockers[0]
    granted = fake.bind(allow.read(tables.all()), allow.schema(tables.all(), "set_key_field"))
    async with client(fake, policy=granted) as qb:
        plan = await qb.app(APP).preview_schema_changes([SetKeyField(table="Tasks", field="Code")])
        assert plan.changes[0].status == "ready"
        await qb.app(APP).apply_schema_changes(plan)
    assert fake.tables[TASKS]["keyFieldId"] == 8


async def test_a_custom_key_still_stops_insert() -> None:
    fake = FakeApp()
    make_code_unique(fake)
    async with client(fake) as qb:
        app = qb.app(APP)
        await app.apply_schema_changes(
            await app.preview_schema_changes([SetKeyField(table="Tasks", field="Code")])
        )
        with pytest.raises(InvalidValueError):
            await app.table("Tasks").insert([{"Code": "A"}])


async def test_a_failed_key_change_stops_the_plan() -> None:
    fake = FakeApp()
    make_code_unique(fake)
    fake.fail = f"POST /db/{TASKS}"
    async with client(fake) as qb:
        app = qb.app(APP)
        with pytest.raises(SchemaChangeError):
            await app.apply_schema_changes(
                await app.preview_schema_changes([SetKeyField(table="Tasks", field="Code")])
            )
    assert fake.tables[TASKS]["keyFieldId"] == 3


# What a destructive change does when it's applied, and what stops one that can't be made


async def test_applying_a_table_deletion_drops_exactly_that_table() -> None:
    fake = FakeApp()
    async with client(fake) as qb:
        app = qb.app(APP)
        plan = await app.preview_schema_changes([DeleteTable(table="Projects")])
        result = await app.apply_schema_changes(plan)
    assert fake.writes() == [("DELETE", f"/tables/{PROJECTS}")]
    assert list(fake.tables) == [TASKS]
    assert [item.change for item in result.applied] == [DeleteTable(table="Projects")]


async def test_applying_a_field_deletion_removes_exactly_that_field() -> None:
    fake = FakeApp()
    before = [item["label"] for item in fake.fields[TASKS]]
    async with client(fake) as qb:
        app = qb.app(APP)
        plan = await app.preview_schema_changes([DeleteField(table="Tasks", field="Code")])
        await app.apply_schema_changes(plan)
    assert [body for method, _, body in fake.sent if method == "DELETE"] == [{"fieldIds": [8]}]
    assert [item["label"] for item in fake.fields[TASKS]] == [
        label for label in before if label != "Code"
    ]


async def test_deleting_a_relationship_removes_what_quickbase_removes() -> None:
    fake = FakeApp()
    async with client(fake) as qb:
        app = qb.app(APP)
        await app.apply_schema_changes(
            await app.preview_schema_changes(
                [DeleteRelationship(child_table="Tasks", foreign_key="Project")]
            )
        )
    labels = {item["label"] for item in fake.fields[TASKS]}
    assert "Project" in labels
    assert "Project - Name" not in labels
    assert "Total Hours" not in {item["label"] for item in fake.fields[PROJECTS]}
    assert fake.relationships == []


async def test_the_key_field_cant_be_deleted() -> None:
    fake = FakeApp()
    fake.tables[TASKS]["keyFieldId"] = 8
    async with client(fake) as qb:
        app = qb.app(APP)
        plan = await app.preview_schema_changes([DeleteField(table="Tasks", field="Code")])
        assert plan.changes[0].status == "blocked"
        assert plan.blockers == ("\"Code\" is the table's key field, so it can't be deleted.",)
        with pytest.raises(InvalidValueError, match="nothing was changed"):
            await app.apply_schema_changes(plan)
    assert not fake.writes()


@pytest.mark.parametrize("field", ["Date Created", "Date Modified", "Record ID#", "Record Owner"])
async def test_a_built_in_field_cant_be_changed(field: str) -> None:
    fake = FakeApp()
    async with client(fake) as qb:
        app = qb.app(APP)
        plan = await app.preview_schema_changes(
            [UpdateField(table="Tasks", field=field, label="X")]
        )
        assert plan.changes[0].status == "blocked"
        assert plan.blockers == (f'"{field}" is built into every table, so it can\'t be changed.',)
        with pytest.raises(InvalidValueError, match="nothing was changed"):
            await app.apply_schema_changes(plan)
    assert not fake.writes()


# Making a field unique


def unique_code(fake: FakeApp, values: list[Any]) -> UpdateField:
    fake.values[(TASKS, 8)] = values
    fake.counts[f"{TASKS} "] = len(values)
    if len(set(values)) < len(values):
        fake.duplicates.add((TASKS, 8))
    return UpdateField(table="Tasks", field="Code", unique=True)


@pytest.mark.parametrize(
    ("values", "blocker"),
    [
        (["a", "a", "b"], "1 value is each held by more than one record, 2 records in all"),
        (["a", "a", "b", "b", "b"], "2 values are each held by more than one record, 5 records"),
    ],
)
async def test_a_field_holding_duplicates_cant_be_made_unique(
    values: list[str], blocker: str
) -> None:
    fake = FakeApp()
    change = unique_code(fake, values)
    async with client(fake) as qb:
        app = qb.app(APP)
        plan = await app.preview_schema_changes([change])
        assert plan.changes[0].status == "blocked"
        assert blocker in plan.blockers[0]
        with pytest.raises(InvalidValueError, match="nothing was changed"):
            await app.apply_schema_changes(plan)
    assert not fake.writes()


async def test_a_field_with_different_values_can_be_made_unique() -> None:
    fake = FakeApp()
    change = unique_code(fake, ["a", "b", "c"])
    async with client(fake) as qb:
        app = qb.app(APP)
        plan = await app.preview_schema_changes([change])
        assert plan.changes[0].status == "ready"
        assert not plan.changes[0].warnings
        await app.apply_schema_changes(plan)
    assert fake.fields[TASKS][7]["unique"] is True


async def test_a_table_too_large_to_check_for_duplicates_says_so() -> None:
    fake = FakeApp()
    fake.counts[f"{TASKS} "] = 10_000_000
    fake.values[(TASKS, 8)] = ["a", "a"]
    async with client(fake) as qb:
        plan = await qb.app(APP).preview_schema_changes(
            [UpdateField(table="Tasks", field="Code", unique=True)]
        )
    assert plan.changes[0].status == "ready"
    assert "wasn't checked" in plan.changes[0].warnings[0]
    assert "{8.XEX.''}" not in fake.wheres


async def test_a_failed_duplicate_check_says_so() -> None:
    fake = FakeApp()
    fake.fail = "POST /records/query"
    async with client(fake) as qb:
        plan = await qb.app(APP).preview_schema_changes(
            [UpdateField(table="Tasks", field="Code", unique=True, required=True)]
        )
    assert plan.changes[0].status == "ready"
    assert plan.changes[0].warnings == (
        "Whether every record has a value wasn't checked.",
        "Whether every value is different wasn't checked. Quickbase refuses the change if not.",
    )


# Changing a formula


async def test_changing_a_formula_is_planned_and_applied() -> None:
    fake = FakeApp()
    change = UpdateField(table="Tasks", field="Double", formula="[Hours] * 3")
    async with client(fake) as qb:
        app = qb.app(APP)
        plan = await app.preview_schema_changes([change])
        (planned,) = plan.changes
        assert planned.status == "ready"
        assert planned.settings["formula"].before == "[Hours] * 2"
        assert planned.settings["formula"].after == "[Hours] * 3"
        assert "Every record's value is recalculated with the new formula." in planned.warnings
        await app.apply_schema_changes(plan)
    assert fake.fields[TASKS][9]["properties"]["formula"] == "[Hours] * 3"


async def test_a_later_change_sees_the_new_formula() -> None:
    async with client(FakeApp()) as qb:
        plan = await qb.app(APP).preview_schema_changes(
            [
                UpdateField(table="Tasks", field="Double", formula="[Code] & 'x'"),
                DeleteField(table="Tasks", field="Hours"),
            ]
        )
    assert not any('"Double"' in item for item in plan.changes[1].warnings)


async def test_a_new_formula_cant_read_a_hidden_field() -> None:
    fake = FakeApp()
    policy = fake.bind(allow.read(TASKS, [6, 7, 10]), ANY_SCHEMA)
    async with client(fake, policy=policy) as qb:
        plan = await qb.app(APP).preview_schema_changes(
            [UpdateField(table="Tasks", field="Double", formula="[Code] & 'x'")]
        )
    assert "uses [Code]" in plan.changes[0].blockers[0]


async def test_renaming_a_field_a_formula_uses_says_it_follows() -> None:
    async with client(FakeApp()) as qb:
        plan = await qb.app(APP).preview_schema_changes(
            [UpdateField(table="Tasks", field="Hours", label="Time")]
        )
    assert (
        "Quickbase updates the formulas that use it to the new label." in plan.changes[0].warnings
    )


# What a plan says when it can't find something out, and about tables it makes


async def test_counts_that_fail_are_reported_as_unknown() -> None:
    fake = FakeApp()
    fake.fail = "POST /records/query"
    async with client(fake) as qb:
        plan = await qb.app(APP).preview_schema_changes(
            [DeleteField(table="Tasks", field="Code"), DeleteTable(table="Projects")]
        )
    code, projects = plan.changes
    assert code.affected_records is None
    assert "How many records hold a value in it wasn't checked." in code.warnings
    assert projects.affected_records is None
    assert "How many records it has wasn't checked." in projects.warnings


async def test_a_derived_field_loses_no_stored_values() -> None:
    fake = FakeApp()
    async with client(fake) as qb:
        plan = await qb.app(APP).preview_schema_changes(
            [DeleteField(table="Tasks", field="Double")]
        )
    assert plan.changes[0].affected_records is None
    assert "It's a formula field, so no stored values are lost." in plan.changes[0].warnings


async def test_deleting_a_foreign_key_says_what_it_links() -> None:
    async with client(FakeApp()) as qb:
        plan = await qb.app(APP).preview_schema_changes(
            [DeleteField(table="Tasks", field="Project")]
        )
    assert any(item.startswith("It links Tasks to Projects.") for item in plan.changes[0].warnings)


async def test_deleting_a_parent_table_names_its_children() -> None:
    async with client(FakeApp()) as qb:
        plan = await qb.app(APP).preview_schema_changes([DeleteTable(table="Projects")])
    assert "It's the parent of Tasks, whose lookups of it go too." in plan.changes[0].warnings


async def test_a_table_deleted_earlier_in_the_plan_isnt_searched() -> None:
    async with client(FakeApp()) as qb:
        plan = await qb.app(APP).preview_schema_changes(
            [DeleteTable(table="Projects"), DeleteField(table="Tasks", field="Hours")]
        )
    assert not any("Summaries on Projects" in item for item in plan.changes[1].warnings)


async def test_changes_to_a_new_table_are_planned_without_asking_quickbase() -> None:
    fake = FakeApp()
    async with client(fake) as qb:
        plan = await qb.app(APP).preview_schema_changes(
            [
                CreateTable(name="Visits"),
                CreateField(table="Visits", label="Note", type="text", required=True),
                DeleteField(table="Visits", field="Note"),
            ]
        )
    assert [item.status for item in plan.changes] == ["ready"] * 3, plan.blockers
    assert not fake.writes()


async def test_a_new_tables_changes_are_checked_when_applied_under_a_policy() -> None:
    fake = FakeApp()
    policy = fake.bind(allow.read(TASKS), ANY_SCHEMA)
    async with client(fake, policy=policy) as qb:
        plan = await qb.app(APP).preview_schema_changes(
            [
                CreateTable(name="Visits"),
                CreateField(table="Visits", label="Twice", type="numeric", formula="1 * 2"),
            ]
        )
    table, field = plan.changes
    assert "when they're applied" in table.warnings[0]
    assert field.policy_effects == (
        "Visits is new, so its fields follow the rules for tables.created().",
    )


async def test_a_table_cant_link_to_one_that_doesnt_exist_yet() -> None:
    async with client(FakeApp()) as qb:
        plan = await qb.app(APP).preview_schema_changes(
            [
                CreateTable(name="Clients"),
                CreateRelationship(child_table="Tasks", parent_table="Clients", foreign_key="Who"),
            ]
        )
    assert "Clients must exist before a table can link to it." in plan.changes[1].blockers


async def test_a_new_relationship_on_existing_tables_is_applied() -> None:
    fake = FakeApp()
    change = CreateRelationship(child_table="Tasks", parent_table="Projects", foreign_key="Second")
    async with client(fake) as qb:
        app = qb.app(APP)
        plan = await app.preview_schema_changes([change])
        assert plan.changes[0].status == "ready", plan.blockers
        assert plan.changes[0].settings["foreign_key"].after == "Second"
        await app.apply_schema_changes(plan)
    assert fake.relationships[-1]["foreignKeyField"]["label"] == "Second"
    assert fake.relationships[-1]["parentTableId"] == PROJECTS
    assert fake.fields[PROJECTS][-1]["label"] == "Add Tasks"


async def test_a_lookup_label_already_in_use_is_a_blocker() -> None:
    async with client(FakeApp()) as qb:
        plan = await qb.app(APP).preview_schema_changes(
            [
                CreateLookupField(
                    child_table="Tasks",
                    foreign_key="Project",
                    parent_field="Total Hours",
                    label="Code",
                )
            ]
        )
    assert plan.blockers == ('Tasks already has a field labeled "Code".',)


async def test_an_unknown_summary_function_is_a_blocker() -> None:
    async with client(FakeApp()) as qb:
        plan = await qb.app(APP).preview_schema_changes(
            [
                CreateSummaryField(
                    child_table="Tasks",
                    foreign_key="Project",
                    label="N",
                    child_field="Hours",
                    function="nope",
                )
            ]
        )
    assert plan.blockers[0].startswith("function must be one of:")


async def test_a_table_change_with_nothing_new_is_no_change() -> None:
    fake = FakeApp()
    async with client(fake) as qb:
        plan = await qb.app(APP).preview_schema_changes(
            [UpdateTable(table="Tasks", name="Tasks", description="")]
        )
    assert plan.changes[0].status == "already_done"


async def test_a_plan_for_another_app_is_refused() -> None:
    fake = FakeApp()
    async with client(fake) as qb:
        plan = await qb.app(APP).preview_schema_changes(
            [CreateField(table="Tasks", label="Due", type="date")]
        )
        with pytest.raises(InvalidValueError, match="This plan is for app"):
            await qb.app("bqother12").apply_schema_changes(plan)
    assert not fake.writes()


async def test_a_formula_that_cant_be_read_doesnt_stop_the_plan() -> None:
    fake = FakeApp()
    fake.fields[TASKS][9]["properties"]["formula"] = "[Unclosed"
    async with client(fake) as qb:
        plan = await qb.app(APP).preview_schema_changes([DeleteField(table="Tasks", field="Hours")])
    assert plan.changes[0].status == "ready"
    assert not any('"Double"' in item for item in plan.changes[0].warnings)


async def test_a_formula_a_client_cant_check_is_a_blocker() -> None:
    fake = FakeApp()
    policy = fake.bind(allow.read(TASKS), ANY_SCHEMA)
    async with client(fake, policy=policy) as qb:
        plan = await qb.app(APP).preview_schema_changes(
            [
                CreateField(
                    table="Tasks", label="Odd", type="numeric",
                    formula="UserToID(User())",
                ),
                CreateField(table="Tasks", label="Bad", type="numeric", formula="[Unclosed"),
            ]
        )  # fmt: skip
    odd, bad = plan.changes
    assert "calls UserToID()" in odd.blockers[0]
    assert "a field reference isn't closed" in bad.blockers[0]


async def test_a_change_the_other_table_refuses_names_that_table() -> None:
    fake = FakeApp()
    policy = fake.bind(allow.read(tables.all()), allow.schema(TASKS, "summary", "lookup"))
    async with client(fake, policy=policy) as qb:
        plan = await qb.app(APP).preview_schema_changes(
            [
                CreateSummaryField(
                    child_table="Tasks", foreign_key="Project", label="N", function="count"
                )
            ]
        )
    assert "This needs Projects to allow it too" in plan.blockers[0]


async def test_a_duplicate_check_that_fails_partway_says_so() -> None:
    fake = FakeApp()
    fake.counts[f"{TASKS} "] = 3
    fake.fail_where = "{8.XEX.''}"
    async with client(fake) as qb:
        plan = await qb.app(APP).preview_schema_changes(
            [UpdateField(table="Tasks", field="Code", unique=True)]
        )
    assert plan.changes[0].status == "ready"
    assert plan.changes[0].warnings == ("Whether every value is different wasn't checked.",)


async def test_a_plans_result_shows_how_many_records_it_affects() -> None:
    fake = FakeApp()
    fake.counts = {f"{TASKS} {{8.XEX.''}}": 4}
    async with client(fake) as qb:
        plan = await qb.app(APP).preview_schema_changes([DeleteField(table="Tasks", field="Code")])
    assert tool_result(plan)["changes"][0]["affected_records"] == 4


async def test_a_relationship_gone_when_its_step_runs_stops_the_plan_there() -> None:
    class Vanishing(FakeApp):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            response = super().__call__(request)
            if request.method == "POST" and request.url.path.endswith("/fields"):
                self.relationships.clear()
            return response

    changes = [
        CreateField(table="Tasks", label="Due", type="date"),
        CreateLookupField(child_table="Tasks", foreign_key="Project", parent_field="Total Hours"),
    ]
    async with client(Vanishing()) as qb:
        app = qb.app(APP)
        plan = await app.preview_schema_changes(changes)
        with pytest.raises(SchemaChangeError, match="no relationship") as caught:
            await app.apply_schema_changes(plan)
    assert [item.change for item in caught.value.result.applied] == changes[:1]
    assert caught.value.result.failed is not None
    assert caught.value.result.failed.change == changes[1]


async def test_a_summary_filter_that_cant_be_read_counts_as_reading_every_child_field() -> None:
    fake = FakeApp()
    change = CreateSummaryField(
        child_table="Tasks",
        foreign_key="Project",
        label="N",
        function="count",
        where="{6.EX.'_FID_6'}",
    )
    policy = fake.bind(
        allow.read(tables.all()),
        ANY_SCHEMA,
        deny.read(TASKS, fields.tagged("sensitive")),
        tags={"sensitive": [("Tasks", "Code")]},
    )
    async with client(fake, policy=policy) as qb:
        plan = await qb.app(APP).preview_schema_changes([change])
    assert "Once bound again, it's in tag sensitive." in plan.changes[0].policy_effects


async def test_a_plan_without_a_link_still_plans() -> None:
    class NoTables(FakeApp):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/relationships"):
                self.loaded = True
            elif getattr(self, "loaded", False) and request.url.path.endswith("/tables"):
                return httpx.Response(403, json={"message": "Denied", "description": "No."})
            return super().__call__(request)

    change = UpdateTable(table="Tasks", description="Work.")
    async with client(NoTables(), metadata_cache_seconds=0) as qb:
        plan = await qb.app(APP).preview_schema_changes([change])
    assert plan.changes[0].status == "ready"
    assert plan.changes[0].url is None


async def test_a_lookup_on_a_relationship_with_no_key_field_is_refused_under_a_policy() -> None:
    fake = FakeApp()
    policy = fake.bind(allow.read(tables.all()), ANY_SCHEMA)
    async with client(fake, policy=policy) as qb:
        table = qb.app(APP).table("Tasks")
        relationship = (await table.relationships())[0]
        keyless = replace(relationship, foreign_key_field_id=None)
        with pytest.raises(PolicyRefusedError):
            await table.ensure_lookup_field(keyless, "Total Hours")


async def test_a_field_made_earlier_in_a_plan_can_be_changed_later_in_it() -> None:
    fake = FakeApp()
    grants = allow.schema([TASKS, PROJECTS], "create_field", "update_field", "lookup", "link")
    policy = fake.bind(allow.read(tables.all(), fields.all()), grants)
    changes = [
        CreateField(table="Tasks", label="Due", type="date"),
        UpdateField(table="Tasks", field="Due", label="Due Date", required=True),
        CreateField(table="Tasks", label="Owner", type="text", required=True),
        CreateLookupField(child_table="Tasks", foreign_key="Project", parent_field="Total Hours"),
        UpdateField(table="Tasks", field="Project - Total Hours", label="Project Hours"),
    ]
    async with client(fake, policy=policy) as qb:
        app = qb.app(APP)
        plan = await app.preview_schema_changes(changes)
        assert not plan.blockers, plan.blockers
        result = await app.apply_schema_changes(plan)
    assert len(result.applied) == len(changes)
    labels = {item["label"]: item for item in fake.fields[TASKS]}
    assert {"Due Date", "Owner", "Project Hours"} <= set(labels)
    assert labels["Due Date"]["required"] is True


async def test_a_plan_sets_defaults_choices_and_number_display() -> None:
    fake = FakeApp()
    grants = allow.schema([TASKS], "create_field", "update_field")
    policy = fake.bind(allow.read(tables.all(), fields.all()), grants)
    changes = [
        CreateField(table="Tasks", label="Stage", type="text-multiple-choice", choices=("A", "B"),
                    default="A", allow_new_choices=False),
        CreateField(table="Tasks", label="Start", type="date", default_today=True),
        CreateField(table="Tasks", label="Owner", type="user", default_current_user=True),
        UpdateField(table="Tasks", field="Hours", decimal_places=2, thousands_separators=False,
                    blank_is_zero=False, default="0"),
        UpdateField(table="Tasks", field="Start", default_today=False),
    ]  # fmt: skip
    async with client(fake, policy=policy) as qb:
        app = qb.app(APP)
        plan = await app.preview_schema_changes(changes)
        assert not plan.blockers, plan.blockers
        assert plan.changes[3].settings["decimal_places"].after == 2
        assert plan.changes[4].settings["default_today"].before is True
        await app.apply_schema_changes(plan)
    props = {item["label"]: item.get("properties", {}) for item in fake.fields[TASKS]}
    assert props["Stage"] == {"choices": ["A", "B"], "defaultValue": "A", "allowNewChoices": False}
    assert props["Start"] == {"defaultToday": False}
    assert props["Owner"] == {"defaultKind": "current_user"}
    assert props["Hours"] == {
        "decimalPlaces": 2, "commaStart": 0, "blankIsZero": False, "defaultValue": "0"
    }  # fmt: skip


async def test_a_setting_a_field_already_has_is_no_change() -> None:
    fake = FakeApp()
    hours = next(item for item in fake.fields[TASKS] if item["label"] == "Hours")
    hours["properties"] = {"commaStart": 4, "blankIsZero": True}
    async with client(fake) as qb:
        plan = await qb.app(APP).preview_schema_changes(
            [UpdateField(table="Tasks", field="Hours", thousands_separators=True, default="")]
        )
    assert plan.changes[0].status == "already_done"


async def test_a_plan_says_when_a_rich_formula_isnt_allowed() -> None:
    fake = FakeApp()
    fake.fields[TASKS].append(
        {"id": 90, "label": "Bar", "fieldType": "rich-text", "mode": "formula",
         "properties": {"formula": '"a"'}}
    )  # fmt: skip
    change = UpdateField(table="Tasks", field="Bar", formula='"b"')
    grants = ["update_field", "formula"]
    for extra, blocked in (([], True), (["rich_formula"], False)):
        rule = allow.schema(TASKS, *grants, *extra)
        policy = fake.bind(allow.read(tables.all(), fields.all()), rule)
        async with client(fake, policy=policy) as qb:
            plan = await qb.app(APP).preview_schema_changes([change])
        assert any("rich_formula" in line for line in plan.blockers) is blocked


async def test_a_plan_says_when_the_apps_address_isnt_allowed_in_a_formula() -> None:
    fake = FakeApp()
    change = CreateField(table="Tasks", label="Home", type="text", formula="URLRoot() & Dbid()")
    for extra, blocked in (([], True), (["address_formula"], False)):
        rule = allow.schema(TASKS, "create_field", "formula", *extra)
        policy = fake.bind(allow.read(tables.all(), fields.all()), rule)
        async with client(fake, policy=policy) as qb:
            plan = await qb.app(APP).preview_schema_changes([change])
        assert any("address_formula" in line for line in plan.blockers) is blocked, plan.blockers


async def test_a_plan_says_when_a_formula_may_not_read_other_records() -> None:
    fake = FakeApp()
    formula = 'Size(GetRecords("{3.GT.0}"))'
    change = CreateField(table="Tasks", label="All", type="numeric", formula=formula)
    for extra, blocked in (([], True), (["query_formula"], False)):
        rule = allow.schema(TASKS, "create_field", "formula", *extra)
        read = allow.read(tables.all(), fields.all(), user_emails=True)
        async with client(fake, policy=fake.bind(read, rule)) as qb:
            plan = await qb.app(APP).preview_schema_changes([change])
        assert any("query_formula" in line for line in plan.blockers) is blocked, plan.blockers


async def test_a_rich_formula_on_a_new_table_is_refused_before_anything_is_made() -> None:
    fake = FakeApp()
    changes = [
        CreateTable(name="Visits"),
        CreateField(table="Visits", label="Bar", type="rich-text", formula='"<b>a</b>"'),
    ]
    for extra, blocked in (([], True), (["rich_formula"], False)):
        policy = fake.bind(
            allow.create_tables(),
            allow.read(tables.created()),
            allow.schema(tables.created(), "create_field", "formula", *extra),
        )
        async with client(fake, policy=policy) as qb:
            plan = await qb.app(APP).preview_schema_changes(changes)
        assert any("rich_formula" in line for line in plan.blockers) is blocked, plan.blockers


async def test_a_policy_shows_the_settings_a_plan_compares() -> None:
    # A policy used to drop these properties, so every setting read as unset and looked like a
    # change, and Field couldn't show them.
    fake = FakeApp()
    hours = next(item for item in fake.fields[TASKS] if item["label"] == "Hours")
    hours["properties"] = {"commaStart": 4, "blankIsZero": True, "doesTotal": True,
                           "defaultValue": "0"}  # fmt: skip
    policy = fake.bind(allow.read(tables.all(), fields.all()), ANY_SCHEMA)
    async with client(fake, policy=policy) as qb:
        app = qb.app(APP)
        plan = await app.preview_schema_changes(
            [UpdateField(table="Tasks", field="Hours", thousands_separators=True, totals=True,
                         blank_is_zero=True, default="0")]
        )  # fmt: skip
        found = next(f for f in await app.table(TASKS).fields() if f.label == "Hours")
    assert plan.changes[0].status == "already_done", plan.changes[0]
    assert (found.thousands_separators, found.blank_is_zero, found.totals, found.default) == (
        True, True, True, "0"
    )  # fmt: skip


async def test_a_plan_sets_text_link_and_report_settings() -> None:
    fake = FakeApp()
    policy = fake.bind(allow.read(tables.all(), fields.all()), ANY_SCHEMA)
    changes = [
        CreateField(table="Tasks", label="Notes", type="text-multi-line", lines=6,
                    max_length=500, append_only=True),
        CreateField(table="Tasks", label="Cost", type="currency", currency_symbol="€",
                    totals=True, averages=False),
        CreateField(table="Tasks", label="Map", type="url", link_text="Open map"),
        UpdateField(table="Tasks", field="Code", max_length=12),
    ]  # fmt: skip
    async with client(fake, policy=policy) as qb:
        app = qb.app(APP)
        plan = await app.preview_schema_changes(changes)
        assert not plan.blockers, plan.blockers
        assert plan.changes[3].settings["max_length"].after == 12
        await app.apply_schema_changes(plan)
    props = {item["label"]: item.get("properties", {}) for item in fake.fields[TASKS]}
    assert props["Notes"] == {"numLines": 6, "maxLength": 500, "appendOnly": True}
    assert props["Cost"] == {"currencySymbol": "€", "doesTotal": True, "doesAverage": False}
    assert props["Map"] == {"appearsAs": "Open map"}
    assert props["Code"] == {"maxLength": 12}


@pytest.mark.parametrize(
    ("change", "match"),
    [
        (CreateField(table="Tasks", label="N", type="text", decimal_places=2),
         "Decimal places only fits a field of type currency, numeric, percent, not text"),
        (CreateField(table="Tasks", label="N", type="numeric", formula="1", default="2"),
         "A default value doesn't fit a formula field"),
        (UpdateField(table="Tasks", field="Code", default_current_user=True),
         "The current user as the default only fits a field of type user"),
        (UpdateField(table="Tasks", field="Double", blank_is_zero=True, default="1"),
         "A default value doesn't fit a formula field"),
        (UpdateField(table="Tasks", field="Code", lines=3),
         "Lines shown only fits a field of type text-multi-line, not text"),
        (UpdateField(table="Tasks", field="Hours", link_text="Go"),
         "Link text only fits a field of type url, not numeric"),
        (UpdateField(table="Tasks", field="Code", max_versions=2),
         "A limit on file versions only fits a field of type file, not text"),
        (UpdateField(table="Tasks", field="Hours", currency_symbol="€"),
         "A currency symbol only fits a field of type currency, not numeric"),
    ],
)  # fmt: skip
async def test_a_setting_that_doesnt_fit_the_field_blocks_the_plan(change: Any, match: str) -> None:
    fake = FakeApp()
    async with client(fake) as qb:
        plan = await qb.app(APP).preview_schema_changes([change])
    assert any(match in item for item in plan.blockers), plan.blockers
    assert not fake.writes()


def with_file(fake: FakeApp, **properties: Any) -> dict[str, Any]:
    field = {"id": 40, "label": "Photo", "fieldType": "file", "properties": properties}
    fake.fields[TASKS].append(field)
    return field


async def test_a_plan_sets_how_many_file_versions_are_kept() -> None:
    fake = FakeApp()
    photo = with_file(fake, maxVersions=3, versionMode="keeplastversions")
    changes = [
        CreateField(table="Tasks", label="Contract", type="file", keep_all_versions=True),
        CreateField(table="Tasks", label="Drawing", type="file", max_versions=20),
        UpdateField(table="Tasks", field="Photo", max_versions=1000),
    ]
    async with client(fake) as qb:
        app = qb.app(APP)
        plan = await app.preview_schema_changes(changes)
        assert not plan.blockers, plan.blockers
        assert not any(item.warnings for item in plan.changes)
        await app.apply_schema_changes(plan)
        again = await app.preview_schema_changes(changes)
    props = {item["label"]: item.get("properties", {}) for item in fake.fields[TASKS]}
    assert props["Contract"] == {"versionMode": "keepallversions"}
    assert props["Drawing"] == {"maxVersions": 20}
    assert photo["properties"] == {"maxVersions": 1000, "versionMode": "keeplastversions"}
    assert [item.status for item in again.changes] == ["already_done"] * 3


@pytest.mark.parametrize(
    ("now", "given", "keeps"),
    [
        ({"maxVersions": 5, "versionMode": "keeplastversions"}, {"max_versions": 2}, 2),
        ({"maxVersions": 5, "versionMode": "keepallversions"}, {"keep_all_versions": False}, 5),
        ({"versionMode": "keepallversions"}, {"keep_all_versions": False}, 1),
        # Every version is kept whatever the limit, or more of them are.
        ({"maxVersions": 5, "versionMode": "keepallversions"}, {"max_versions": 2}, None),
        ({"maxVersions": 5, "versionMode": "keeplastversions"},
         {"max_versions": 2, "keep_all_versions": True}, None),
        ({"versionMode": "keeplastversions"}, {"max_versions": 2}, None),
    ],
)  # fmt: skip
async def test_a_plan_warns_when_fewer_file_versions_would_be_kept(
    now: dict[str, Any], given: dict[str, Any], keeps: int | None
) -> None:
    fake = FakeApp()
    with_file(fake, **now)
    change = UpdateField(table="Tasks", field="Photo", **given)
    async with client(fake) as qb:
        plan = await qb.app(APP).preview_schema_changes([change])
    assert plan.changes[0].status == "ready"
    warnings = " ".join(plan.changes[0].warnings)
    assert (f"keeps only the newest {keeps} there" in warnings) == (keeps is not None)


async def test_a_file_field_that_keeps_one_version_reads_as_one() -> None:
    fake = FakeApp()
    with_file(fake, versionMode="keeplastversions")  # Quickbase leaves the limit out
    change = UpdateField(table="Tasks", field="Photo", max_versions=1)
    async with client(fake) as qb:
        plan = await qb.app(APP).preview_schema_changes([change])
        found = {item.label: item for item in await qb.app(APP).table(TASKS).fields()}
    photo, hours = found["Photo"], found["Hours"]
    assert plan.changes[0].status == "already_done"
    assert (photo.max_versions, photo.keep_all_versions) == (1, False)
    assert (hours.max_versions, hours.keep_all_versions) == (None, None)


# How many requests a plan's lookups and summaries take


def lookup(parent_field: str, label: str | None = None) -> CreateLookupField:
    return CreateLookupField(
        child_table="Tasks", foreign_key="Project", parent_field=parent_field, label=label
    )


def summary(label: str, where: str | None = None) -> CreateSummaryField:
    return CreateSummaryField(
        child_table="Tasks",
        foreign_key="Project",
        label=label,
        function="sum",
        child_field="Hours",
        where=where,
    )


def project_fields(fake: FakeApp, count: int) -> None:
    fake.fields[PROJECTS] += [
        {"id": 20 + n, "label": f"P{n}", "fieldType": "text"} for n in range(count)
    ]


def lookups_of(fake: FakeApp) -> dict[str, int]:
    """Each lookup on Tasks, by label, and the parent's field it shows."""
    return {
        item["label"]: item["properties"]["lookupTargetFieldId"]
        for item in fake.fields[TASKS]
        if item.get("mode") == "lookup"
    }


async def applied(fake: FakeApp, changes: Any, **options: Any) -> list[tuple[str, str]]:
    """Plan and apply the changes, and return the requests applying them sent."""
    async with client(fake, **options) as qb:
        app = qb.app(APP)
        plan = await app.preview_schema_changes(changes)
        assert not plan.blockers, plan.blockers
        fake.sent.clear()
        result = await app.apply_schema_changes(plan)
    assert len(result.applied) == len(plan.changes)
    return [(method, path) for method, path, _ in fake.sent]


@pytest.mark.parametrize("limited", [False, True])
async def test_lookups_and_summaries_dont_read_the_app_again(limited: bool) -> None:
    fake = FakeApp()
    project_fields(fake, 19)
    changes = [lookup(f"P{n}", f"Look {n}") for n in range(19)]
    changes += [summary("Total"), summary("Long", "{6.GT.8}")]  # type: ignore[list-item]
    options = {"policy": fake.bind(allow.read(tables.all()), ANY_SCHEMA)} if limited else {}
    sent = await applied(fake, changes, **options)
    # Planning again reads the tables, and each table's fields and relationships.
    assert [method for method, _ in sent[:5]] == ["GET"] * 5
    # Then a request makes each field, and another gives a lookup its label.
    assert "GET" not in [method for method, _ in sent[5:]]
    assert len(sent) == 5 + 19 * 2 + 2
    found = lookups_of(fake)
    assert {label: found[label] for label in found if label.startswith("Look")} == {
        f"Look {n}": 20 + n for n in range(19)
    }
    made = {item["label"]: item for item in fake.fields[PROJECTS]}
    assert made["Long"]["properties"]["summaryQuery"] == "{6.GT.8}"


async def test_lookups_apply_with_no_metadata_cache() -> None:
    fake = FakeApp()
    project_fields(fake, 3)
    await applied(fake, [lookup(f"P{n}", f"L{n}") for n in range(3)], metadata_cache_seconds=0)
    assert {"L0": 20, "L1": 21, "L2": 22}.items() <= lookups_of(fake).items()


async def test_a_lookup_someone_else_adds_meanwhile_isnt_taken_for_the_new_one() -> None:
    class Busy(FakeApp):
        def _add_to_relationship(self, child: str, relationship_id: int, body: Any) -> Any:
            if body.get("lookupFieldIds") == [20]:
                super()._add_to_relationship(child, relationship_id, {"lookupFieldIds": [22]})
            return super()._add_to_relationship(child, relationship_id, body)

    fake = Busy()
    project_fields(fake, 3)
    await applied(fake, [lookup("P0", "Mine"), lookup("P1", "Next")])
    found = lookups_of(fake)
    assert (found["Mine"], found["Next"], found["Project - P2"]) == (20, 21, 22)


async def test_a_lookup_among_ones_a_policy_hides_is_reported_as_made() -> None:
    """The response lists a lookup the client can't see, so which one is new isn't clear."""
    fake = FakeApp()
    project_fields(fake, 3)
    policy = fake.bind(allow.read(tables.all()), ANY_SCHEMA, new_fields="hidden")
    fake._add_to_relationship(TASKS, 9, {"lookupFieldIds": [22]})
    async with client(fake, policy=policy) as qb:
        app = qb.app(APP)
        plan = await app.preview_schema_changes([lookup("P0")])
        assert not plan.blockers, plan.blockers
        with pytest.raises(SchemaChangeError, match="policy hides new fields") as caught:
            await app.apply_schema_changes(plan)
    assert tool_error(caught.value)["error"]["data_changed"] != "no"
    assert lookups_of(fake)["Project - P0"] == 20


async def test_a_summary_someone_else_made_meanwhile_isnt_made_twice() -> None:
    class Busy(FakeApp):
        def _create_field(self, table: str, body: Any) -> Any:
            self._add_to_relationship(
                TASKS,
                9,
                {"summaryFields": [{"label": "Total", "accumulationType": "SUM", "summaryFid": 6}]},
            )
            return super()._create_field(table, body)

    fake = Busy()
    await applied(fake, [CreateField(table="Tasks", label="Due", type="date"), summary("Total")])
    assert [item["label"] for item in fake.fields[PROJECTS]].count("Total") == 1
    assert "Total2" not in [item["label"] for item in fake.fields[PROJECTS]]


async def test_a_plan_looks_up_a_lookup_it_made_and_renames_one_it_found() -> None:
    fake = FakeApp()
    fake.tables["bqnotes"] = {"id": "bqnotes", "name": "Notes", "description": "", "keyFieldId": 3}
    fake.fields["bqnotes"] = fake.built_in()
    project_fields(fake, 2)
    changes = [
        lookup("Name", "Project Name"),  # Tasks has this one, as "Project - Name".
        lookup("P0", "Stage"),
        lookup("P1"),
        CreateRelationship(child_table="Notes", parent_table="Tasks", foreign_key="Task"),
        CreateLookupField(child_table="Notes", foreign_key="Task", parent_field="Stage"),
        CreateLookupField(child_table="Notes", foreign_key="Task", parent_field="Project Name"),
    ]
    await applied(fake, changes)
    assert lookups_of(fake) == {"Project Name": 6, "Stage": 20, "Project - P1": 21}
    ids = {item["label"]: item["id"] for item in fake.fields[TASKS]}
    shown = [item["properties"]["lookupTargetFieldId"] for item in fake.fields["bqnotes"]
             if item.get("mode") == "lookup"]  # fmt: skip
    assert shown == [ids["Stage"], ids["Project Name"]]


async def test_a_plan_looks_up_a_lookup_it_made_on_a_relationship_already_there() -> None:
    fake = FakeApp()
    project_fields(fake, 1)
    fake.tables["bqnotes"] = {"id": "bqnotes", "name": "Notes", "description": "", "keyFieldId": 3}
    fake.fields["bqnotes"] = [
        *fake.built_in(),
        {"id": 30, "label": "Task", "fieldType": "numeric", "properties": {"foreignKey": True}},
    ]
    fake.relationships.append(
        {"id": 30, "parentTableId": TASKS, "childTableId": "bqnotes",
         "foreignKeyField": {"id": 30, "label": "Task"}}
    )  # fmt: skip
    first = CreateLookupField(child_table="Notes", foreign_key="Task", parent_field="Code")
    second = CreateLookupField(child_table="Notes", foreign_key="Task", parent_field="Stage")
    await applied(fake, [first, lookup("P0", "Stage"), second])
    stage = next(item["id"] for item in fake.fields[TASKS] if item["label"] == "Stage")
    shown = [item["properties"]["lookupTargetFieldId"] for item in fake.fields["bqnotes"]
             if item.get("mode") == "lookup"]  # fmt: skip
    assert shown == [8, stage]


async def test_a_plan_renames_a_lookup_it_made_when_asked_twice() -> None:
    fake = FakeApp()
    project_fields(fake, 1)
    async with client(fake) as qb:
        app = qb.app(APP)
        plan = await app.preview_schema_changes([lookup("P0", "First"), lookup("P0", "Second")])
        assert not plan.blockers, plan.blockers
        await app.apply_schema_changes(plan)
    assert lookups_of(fake) == {"Project - Name": 6, "Second": 20}


@pytest.mark.parametrize("change", [lookup("P0"), summary("Total")])
async def test_a_new_field_quickbase_never_lists_is_an_error(change: Any) -> None:
    class Silent(FakeApp):
        def _add_to_relationship(self, child: str, relationship_id: int, body: Any) -> Any:
            return httpx.Response(200, json=[])

    fake = Silent()
    project_fields(fake, 1)
    async with client(fake) as qb:
        app = qb.app(APP)
        plan = await app.preview_schema_changes([change])
        with pytest.raises(SchemaChangeError, match="can't be found"):
            await app.apply_schema_changes(plan)


async def test_a_summary_that_isnt_clearly_the_new_one_is_looked_for() -> None:
    """Someone else's summary, made meanwhile, leaves it unclear which one is new."""

    class Busy(FakeApp):
        def _add_to_relationship(self, child: str, relationship_id: int, body: Any) -> Any:
            other = {"summaryFields": [{"label": "Other", "accumulationType": "COUNT"}]}
            super()._add_to_relationship(child, relationship_id, other)
            return super()._add_to_relationship(child, relationship_id, body)

    fake = Busy()
    sent = await applied(fake, [summary("Total")])
    assert [method for method, _ in sent[5:]] == ["POST", "GET"]


async def test_a_summary_label_taken_since_the_plan_stops_it() -> None:
    class Taken(FakeApp):
        def _add_to_relationship(self, child: str, relationship_id: int, body: Any) -> Any:
            self.fields[PROJECTS].append({"id": 90, "label": "Total", "fieldType": "text"})
            return super()._add_to_relationship(child, relationship_id, body)

    async with client(Taken()) as qb:
        app = qb.app(APP)
        plan = await app.preview_schema_changes([summary("Total")])
        with pytest.raises(SchemaChangeError, match="isn't this summary"):
            await app.apply_schema_changes(plan)


async def test_a_relationship_takes_more_lookups_than_one_request_may_add() -> None:
    fake = FakeApp()
    project_fields(fake, 20)
    async with client(fake) as qb:
        app = qb.app(APP)
        link = await app.table("Tasks").create_relationship(
            app.table("Projects"),
            foreign_key="Backup",
            lookup_fields=[*(f"P{n}" for n in range(20)), "P0"],
        )
    sent = [body["lookupFieldIds"] for method, _, body in fake.sent if method == "POST"]
    assert [len(item) for item in sent] == [9, 9, 2]
    assert len(link.lookup_field_ids) == 20
    assert sorted(lookups_of(fake).values()) == [6, *range(20, 40)]


async def test_a_relationship_says_when_some_of_its_lookups_failed() -> None:
    fake = FakeApp()
    project_fields(fake, 10)
    fake.fail = f"POST /tables/{TASKS}/relationship/"
    async with client(fake) as qb:
        app = qb.app(APP)
        with pytest.raises(QuickbaseError, match="created with 9 of its 10 lookups") as caught:
            await app.table("Tasks").create_relationship(
                app.table("Projects"),
                foreign_key="Backup",
                lookup_fields=[f"P{n}" for n in range(10)],
            )
    assert tool_error(caught.value)["error"]["data_changed"] != "no"
