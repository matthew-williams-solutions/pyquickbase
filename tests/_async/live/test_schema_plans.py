"""Schema plans against a real app, on temporary tables.

These check what mocks can't: that each change a plan makes is the one Quickbase applies, that
planning again finds them all done, and that the operations' confirmation holds against real
metadata.
"""

import secrets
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
    InvalidConfirmationError,
    Policy,
    UpdateField,
    UpdateTable,
    allow,
    tool_result,
)

pytestmark = pytest.mark.anyio


async def test_a_plan_links_tables_and_planning_again_finds_it_done(
    qb: AsyncQuickbase, scratch: Any
) -> None:
    parent = scratch.table(("Name", "text"))
    child = scratch.table(("Title", "text"))
    parent_name, child_name = parent.info().name, child.info().name
    child.insert([{"Title": "a"}, {"Title": "b"}])
    changes = [
        CreateField(table=child_name, label="Hours", type="numeric"),
        CreateField(table=child_name, label="Double", type="numeric", formula="[Hours] * 2"),
        CreateRelationship(child_table=child_name, parent_table=parent_name, foreign_key="Parent"),
        CreateLookupField(child_table=child_name, foreign_key="Parent", parent_field="Name"),
        CreateSummaryField(
            child_table=child_name, foreign_key="Parent", label="Total Hours", child_field="Hours"
        ),
        CreateSummaryField(
            child_table=child_name, foreign_key="Parent", label="Count", function="count"
        ),
    ]
    app = qb.app(scratch.app_id)
    plan = await app.preview_schema_changes(changes)
    assert [item.status for item in plan.changes] == ["ready"] * 6, plan.blockers
    result = await app.apply_schema_changes(plan)
    assert len(result.applied) == 6

    again = await app.preview_schema_changes(changes)
    assert [item.status for item in again.changes] == ["already_done"] * 6
    labels = {item.label for item in await app.table(child_name).fields(refresh=True)}
    assert {"Hours", "Double", "Parent", "Parent - Name"} <= labels

    unlink = await app.preview_schema_changes(
        [DeleteRelationship(child_table=child_name, foreign_key="Parent")]
    )
    warnings = " ".join(unlink.changes[0].warnings)
    assert '"Parent - Name"' in warnings
    assert '"Total Hours"' in warnings
    await app.apply_schema_changes(unlink)
    assert await app.table(child_name).relationships(refresh=True) == []
    labels = {item.label for item in await app.table(child_name).fields(refresh=True)}
    assert "Parent" in labels
    assert "Parent - Name" not in labels


async def test_a_plan_counts_what_a_deletion_loses(qb: AsyncQuickbase, scratch: Any) -> None:
    table = scratch.table(("Title", "text"), ("Code", "text"))
    table.insert([{"Title": "a", "Code": "x"}, {"Title": "b", "Code": "x"}, {"Title": "c"}])
    name = table.info().name
    app = qb.app(scratch.app_id)
    plan = await app.preview_schema_changes(
        [
            DeleteField(table=name, field="Code"),
            UpdateField(table=name, field="Title", required=True),
            UpdateField(table=name, field="Title", unique=True),
        ]
    )
    code, required, unique = plan.changes
    assert code.affected_records == 2
    assert required.status == "ready"
    assert unique.status == "ready"
    duplicate = await app.preview_schema_changes(
        [UpdateField(table=name, field="Code", unique=True)]
    )
    assert "1 value is each held by more than one record, 2 records in all" in duplicate.blockers[0]


async def test_a_plan_can_create_change_and_drop_a_table(qb: AsyncQuickbase, scratch: Any) -> None:
    name = f"ZZ Live {secrets.token_hex(4)}"
    app = qb.app(scratch.app_id)
    plan = await app.preview_schema_changes(
        [
            CreateTable(name=name, single_record_name="Visit"),
            CreateField(table=name, label="Notes", type="text"),
            UpdateTable(table=name, description="Made by a plan."),
        ]
    )
    assert not plan.blockers
    await app.apply_schema_changes(plan)
    made = scratch.client.app(scratch.app_id).table(name)
    scratch.created.append(made)
    assert made.info().description == "Made by a plan."
    drop = await app.preview_schema_changes([DeleteTable(table=name)])
    assert drop.changes[0].affected_records == 0
    await app.apply_schema_changes(drop)
    scratch.created.remove(made)
    assert name not in {item.name for item in await app.tables(refresh=True)}


async def test_operations_hold_a_model_to_its_limits(scratch: Any) -> None:
    table = scratch.table(("Title", "text"), ("Salary", "numeric"))
    info = table.info()
    title, salary = table.resolve_field_ids(["Title", "Salary"])
    policy = Policy(
        rules=[
            allow.read(info.id, [title], filter=[title, salary]),
            allow.schema(info.id, "create_field", "formula"),
        ]
    )
    bound = policy.bind(scratch.client.app(scratch.app_id))
    async with AsyncQuickbase(realm=scratch.realm, token=scratch.token, policy=bound) as limited:
        app = limited.app(scratch.app_id)
        plan = await app.operation("preview_schema_changes")
        apply = await app.operation("apply_schema_changes")
        hidden = {"action": "create_field", "table": info.name, "label": "Pay", "type": "numeric",
                  "formula": "[Salary] / 12"}  # fmt: skip
        refused = tool_result(await plan.run({"changes": [hidden]}))
        assert "uses [Salary]" in refused["blockers"][0]
        assert "confirmation" not in refused

        shown = {**hidden, "label": "Shout", "type": "text", "formula": "Upper([Title])"}
        planned = tool_result(await plan.run({"changes": [shown]}))
        with pytest.raises(InvalidConfirmationError, match="these arguments differ"):
            await apply.run({"changes": [hidden], "confirmation": planned["confirmation"]})
        result = await apply.run({"changes": [shown], "confirmation": planned["confirmation"]})
        assert len(result.applied) == 1
    labels = {item.label for item in table.fields(refresh=True)}
    assert "Shout" in labels
    assert "Pay" not in labels


async def test_field_settings_read_back_through_a_policy(qb: AsyncQuickbase, scratch: Any) -> None:
    table = scratch.table(("Title", "text"))
    name = table.info().name
    changes = [
        CreateField(table=name, label="Notes", type="text-multi-line", lines=6, max_length=500,
                    append_only=True),
        CreateField(table=name, label="Cost", type="currency", currency_symbol="€", totals=True,
                    averages=False, decimal_places=2, thousands_separators=False,
                    blank_is_zero=False, default="0"),
        CreateField(table=name, label="Site", type="url", link_text="Open site"),
        CreateField(table=name, label="Start", type="date", default_today=True),
        CreateField(table=name, label="Owner", type="user", default_current_user=True),
        CreateField(table=name, label="Drawing", type="file", max_versions=1),
        CreateField(table=name, label="Contract", type="file", keep_all_versions=True),
        UpdateField(table=name, field="Title", max_length=40, default="Untitled"),
    ]  # fmt: skip
    app = qb.app(scratch.app_id)
    plan = await app.preview_schema_changes(changes)
    assert not plan.blockers, plan.blockers
    await app.apply_schema_changes(plan)

    info = table.info()
    policy = Policy(
        rules=[allow.read(info.id), allow.schema(info.id, "create_field", "update_field")]
    )
    bound = policy.bind(scratch.client.app(scratch.app_id))
    async with AsyncQuickbase(realm=scratch.realm, token=scratch.token, policy=bound) as limited:
        again = await limited.app(scratch.app_id).preview_schema_changes(changes)
        assert [item.status for item in again.changes] == ["already_done"] * len(changes), [
            (item.description, item.settings) for item in again.changes
        ]
        found = {
            item.label: item for item in await limited.app(scratch.app_id).table(info.id).fields()
        }
    notes, cost, site = found["Notes"], found["Cost"], found["Site"]
    assert (notes.lines, notes.max_length, notes.append_only) == (6, 500, True)
    assert (cost.currency_symbol, cost.totals, cost.averages, cost.decimal_places) == (
        "€",
        True,
        False,
        2,
    )
    assert (cost.thousands_separators, cost.blank_is_zero, cost.default) == (False, False, "0")
    assert site.link_text == "Open site"
    assert found["Start"].default_today is True
    drawing, contract = found["Drawing"], found["Contract"]
    assert (drawing.max_versions, drawing.keep_all_versions) == (1, False)
    assert contract.keep_all_versions is True
    assert found["Owner"].default_current_user is True
    assert (found["Title"].max_length, found["Title"].default) == (40, "Untitled")


async def test_lookups_and_summaries_take_few_requests(scratch: Any) -> None:
    parent = scratch.table(*[(f"P{n}", "text") for n in range(11)])
    child = scratch.table(("Hours", "numeric"))
    sent: list[str] = []

    async def count(request: httpx.Request) -> None:
        sent.append(request.method)

    http = httpx.AsyncClient(timeout=60, event_hooks={"request": [count]})
    async with (
        http,
        AsyncQuickbase(realm=scratch.realm, token=scratch.token, http_client=http) as qb,
    ):
        app = qb.app(scratch.app_id)
        tasks, projects = app.table(child.info().id), app.table(parent.info().id)
        # More than Quickbase adds in one request.
        link = await tasks.create_relationship(
            projects, foreign_key="Project", lookup_fields=[f"P{n}" for n in range(10)]
        )
        assert len(link.lookup_field_ids) == 10
        await tasks.create_relationship(projects, foreign_key="Backup")
        names = {"child_table": child.info().name, "foreign_key": "Backup"}
        plan = await app.preview_schema_changes(
            [
                *(CreateLookupField(**names, parent_field=f"P{n}", label=f"L{n}")
                  for n in range(4)),
                CreateLookupField(**names, parent_field="P10"),
                CreateSummaryField(**names, label="Total", function="sum", child_field="Hours"),
                CreateSummaryField(**names, label="Tasks", function="count"),
            ]
        )  # fmt: skip
        assert not plan.blockers, plan.blockers
        sent.clear()
        await app.apply_schema_changes(plan)
        # Planning again reads, then each field is one request, and each label another.
        assert sent == ["GET"] * 5 + ["POST"] * (4 * 2 + 1 + 2)
        targets = {item.label: item.lookup_target_field_id for item in await tasks.fields()}
        ids = await projects.resolve_field_ids([*(f"P{n}" for n in range(4)), "P10"])
        assert [targets[name] for name in ("L0", "L1", "L2", "L3", "Backup - P10")] == ids
        again = await app.preview_schema_changes([item.change for item in plan.changes])
        assert {item.status for item in again.changes} == {"already_done"}
