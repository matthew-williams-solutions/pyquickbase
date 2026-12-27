"""CSV and Excel files against a real app, on temporary tables."""

import io
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pytest

from pyquickbase import AsyncQuickbase, InvalidValueError, ParentMatch

pytestmark = pytest.mark.anyio

FIELDS = (
    ("Title", "text"),
    ("Hours", "numeric"),
    ("Share", "percent"),
    ("Due", "date"),
    ("Started", "timestamp"),
    ("Done", "checkbox"),
    ("Who", "user"),
    ("Tags", "multitext", {"choices": ["red", "blue", "green"]}),
)
SELECT = ["Title", "Hours", "Share", "Due", "Started", "Done", "Tags"]


async def owner_email(tasks: Any) -> str:
    """The token owner's email, from a record they own."""
    record_id = (await tasks.insert([{"Title": "owner"}])).created_ids[0]
    record = await tasks.get(record_id, select=["Record Owner"])
    await tasks.delete(f"{{3.EX.'{record_id}'}}")
    return record["Record Owner"].email


async def test_a_csv_with_text_values_is_written_exactly(qb: AsyncQuickbase, scratch: Any) -> None:
    table = scratch.table(*FIELDS)
    tasks = qb.app(scratch.app_id).table(table.info().id)
    email = await owner_email(tasks)
    text = io.StringIO(
        "Title,Hours,Share,Due,Started,Done,Who,Tags\n"
        f'Pour slab,"1,234.5",45%,2027-01-15,2027-01-15T09:30:00Z,yes,{email.upper()},red; blue\n'
        "Frame walls,,0.5,,,no,,\n"
    )
    rows = await tasks.rows_from_file(text)
    assert rows.ok, rows.failed_rows
    result = await tasks.insert(rows)
    first = await tasks.get(result.created_ids[0], select=[*SELECT, "Who"])
    assert first is not None
    assert first["Hours"] == 1234.5
    assert first["Share"] == 0.45
    assert first["Due"] == date(2027, 1, 15)
    assert first["Started"] == datetime(2027, 1, 15, 9, 30, tzinfo=UTC)
    assert first["Done"] is True
    assert first["Who"].email.casefold() == email.casefold()
    assert sorted(first["Tags"]) == ["blue", "red"]
    second = await tasks.get(result.created_ids[1], select=["Hours", "Share", "Done"])
    assert second is not None
    assert (second["Hours"], second["Share"], second["Done"]) == (None, 0.5, False)


@pytest.mark.parametrize("suffix", ["csv", "xlsx"])
async def test_an_export_reads_back_without_a_change(
    qb: AsyncQuickbase, scratch: Any, tmp_path: Path, suffix: str
) -> None:
    table = scratch.table(*FIELDS)
    scratch.fill(
        table,
        [
            {
                "Title": "=HYPERLINK(1)",
                "Hours": 8.25,
                "Share": 0.125,
                "Due": date(2027, 1, 15),
                "Started": datetime(2027, 1, 15, 9, 30, tzinfo=UTC),
                "Done": True,
                "Tags": ["red", "green"],
            },
            {"Title": "Frame walls"},
        ],
    )
    tasks = qb.app(scratch.app_id).table(table.info().id)
    path = tmp_path / f"tasks.{suffix}"
    records = tasks.query(select=SELECT)
    written = await (records.to_csv(path) if suffix == "csv" else records.to_excel(path))
    assert written == 2
    rows = await tasks.rows_from_file(path)
    assert rows.ok, rows.failed_rows
    preview = await tasks.preview_update(rows)
    assert preview.changes == ()
    assert len(preview.unchanged_ids) == 2


async def test_a_value_quickbase_would_lose_is_refused_before_sending(
    qb: AsyncQuickbase, scratch: Any
) -> None:
    table = scratch.table(*FIELDS)
    tasks = qb.app(scratch.app_id).table(table.info().id)
    with pytest.raises(InvalidValueError, match="leave the field empty"):
        await tasks.insert([{"Title": "x", "Hours": "1,234.5"}])
    with pytest.raises(InvalidValueError, match="without an id"):
        await tasks.insert([{"Title": "x", "Who": {"email": "someone@example.com"}}])
    assert await tasks.count() == 0


async def test_a_migration_links_children_by_their_old_ids_and_can_run_twice(
    qb: AsyncQuickbase, scratch: Any
) -> None:
    app = qb.app(scratch.app_id)
    parent = scratch.table(("Old ID", "text", {"unique": True}), ("Name", "text"))
    child = scratch.table(("Old ID", "text", {"unique": True}), ("Title", "text"))
    projects, tasks = app.table(parent.info().id), app.table(child.info().id)
    await tasks.create_relationship(projects, foreign_key="Related Project")
    text = "Old ID,Name\nP-1,Site office\np-2 OR p-3,Yard\n"
    await projects.upsert(await projects.rows_from_file(io.StringIO(text)), merge_on="Old ID")
    columns = {"Project": ParentMatch("Related Project", "Old ID")}
    text = "Old ID,Title,Project\nT-1,Pour slab,p-1\nT-2,Fence,P-2 or P-3\nT-3,Sweep,\n"
    for created in (3, 0):
        rows = await tasks.rows_from_file(io.StringIO(text), columns=columns)
        assert rows.ok, rows.failed_rows
        result = await tasks.upsert(rows, merge_on="Old ID")
        assert len(result.created_ids) == created
    found = {
        record["Title"]: record["Related Project"]
        async for record in tasks.query(select=["Title", "Related Project"])
    }
    by_name = {
        record["Name"]: record["Record ID#"] async for record in projects.query(select=["Name"])
    }
    assert found == {"Pour slab": by_name["Site office"], "Fence": by_name["Yard"], "Sweep": None}
    text = "Old ID,Title,Project\nT-4,Paint,P-9\n"
    rows = await tasks.rows_from_file(io.StringIO(text), columns=columns)
    assert [error.row for error in rows.failed_rows] == [2]
