"""Work out what a write would change. No network access.

A stored value and the value written for it can look different and mean the same, such as `5` and
`"5"`, or an email and a user. Each type is compared as Quickbase holds it, and whenever that can't
be certain, it counts as a change, so that a preview never hides one. See docs/api-notes.md for how
each type reads back.
"""

from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, TypeVar

from ._models import (
    RECORD_ID_FIELD,
    AppTrigger,
    Field,
    FieldIndex,
    FileAttachment,
    Record,
    User,
    ValueChange,
)
from ._writes import FILE_FIELD_TYPE, require_id

# Records to read in one query. Quickbase's limit on a query's length isn't confirmed.
PREVIEW_BATCH_SIZE = 100
_NUMERIC_TYPES = frozenset({"numeric", "currency", "percent", "rating", "duration"})
_MISSING = object()
_T = TypeVar("_T")


@dataclass(frozen=True, slots=True, kw_only=True)
class RecordChange:
    """What a write would change on one record.

    Attributes:
        record_id: The record's Record ID#.
        fields: What would change, as `{field label: ValueChange}`.
    """

    record_id: int
    fields: Mapping[str, ValueChange]

    def __repr__(self) -> str:
        return f"RecordChange(record_id={self.record_id!r}, fields={sorted(self.fields)!r})"


@dataclass(frozen=True, slots=True, kw_only=True)
class UpdatePreview:
    """What `update()` would do if the records stayed as they are now.

    Attributes:
        changes: The records that would change, in the order of your rows.
        unchanged_ids: The records that already hold these values.
        missing_ids: The records that don't exist, or that the token can't see. `update()` would
            report these as failed rows.
        triggers: The active webhooks, Quickbase actions, email notifications, and automations on
            the table, which the update may set off. Quickbase doesn't say which changes set each
            one off, so some may not run. None if they couldn't be read.
    """

    changes: tuple[RecordChange, ...] = ()
    unchanged_ids: tuple[int, ...] = ()
    missing_ids: tuple[int, ...] = ()
    triggers: tuple[AppTrigger, ...] | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ConfirmedUpdatePreview(UpdatePreview):
    """What a `preview_update` operation found, with the confirmation an update with
    `require_preview` needs to run. Private."""

    confirmation: str = ""


@dataclass(frozen=True, slots=True, kw_only=True)
class NewRecord:
    """What a write would create: one new record.

    Attributes:
        fields: What it would hold, as `{field label: value}`, with only the fields the row sets.
            A file shows only its name, and an empty value reads as None.
    """

    fields: Mapping[str, Any]

    def __repr__(self) -> str:
        return f"NewRecord(fields={sorted(self.fields)!r})"


@dataclass(frozen=True, slots=True, kw_only=True)
class InsertPreview:
    """What `insert()` would create.

    Attributes:
        records: The new records, in the order of your rows.
        triggers: The active webhooks, Quickbase actions, email notifications, and automations on
            the table, which the insert may set off, or None if they couldn't be read.
    """

    records: tuple[NewRecord, ...] = ()
    triggers: tuple[AppTrigger, ...] | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ConfirmedInsertPreview(InsertPreview):
    """What a `preview_insert` operation found, with its confirmation. Private."""

    confirmation: str = ""


@dataclass(frozen=True, slots=True, kw_only=True)
class UpsertPreview:
    """What `upsert()` would do if the records stayed as they are now.

    Attributes:
        created: The rows no record matches, which would be new records, in the order of your rows.
        changes: The records a row matches that would change, in the order of your rows.
        unchanged_ids: The records a row matches that already hold its values.
        triggers: The active webhooks, Quickbase actions, email notifications, and automations on
            the table, which the upsert may set off, or None if they couldn't be read.
    """

    created: tuple[NewRecord, ...] = ()
    changes: tuple[RecordChange, ...] = ()
    unchanged_ids: tuple[int, ...] = ()
    triggers: tuple[AppTrigger, ...] | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class ConfirmedUpsertPreview(UpsertPreview):
    """What a `preview_upsert` operation found, with its confirmation. Private."""

    confirmation: str = ""


def merge_rows(rows: Sequence[Mapping[str, Mapping[str, Any]]]) -> dict[int, dict[int, Any]]:
    """Group built rows by record, as `{record ID: {field ID: value}}`. A later row wins."""
    merged: dict[int, dict[int, Any]] = {}
    for row in rows:
        record_id = row[str(RECORD_ID_FIELD)]["value"]
        require_id("Record ID#", record_id)
        cells = merged.setdefault(record_id, {})
        for key, cell in row.items():
            if int(key) != RECORD_ID_FIELD:
                cells[int(key)] = cell["value"]
    return merged


def id_batches(ids: Sequence[_T], limit: int | None = None) -> Iterator[Sequence[_T]]:
    """Split record IDs, or `merge_on` values, into queries, each reaching no more than `limit`
    records."""
    size = PREVIEW_BATCH_SIZE if limit is None else min(PREVIEW_BATCH_SIZE, limit)
    for start in range(0, len(ids), size):
        yield ids[start : start + size]


def _is_empty(value: Any) -> bool:
    return value is None or value == "" or value == []


def _same_number(before: Any, after: Any) -> bool:
    if isinstance(before, bool) or isinstance(after, bool):
        return False
    try:
        return Decimal(str(before)) == Decimal(str(after))
    except InvalidOperation:
        return False


def _same_user(before: Any, after: Any) -> bool:
    if not isinstance(before, User):
        return False
    if isinstance(after, User):
        wanted: Any = after.id
    else:
        wanted = after.get("id") if isinstance(after, Mapping) else after  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    if not isinstance(wanted, str):
        return False
    held = [before.email, before.id]
    return wanted.casefold() in {item.casefold() for item in held if item}


def _same_users(before: Any, after: Any) -> bool:
    if not isinstance(before, list) or not isinstance(after, list) or len(before) != len(after):  # pyright: ignore[reportUnknownArgumentType]
        return False
    return all(any(_same_user(held, item) for held in before) for item in after)  # pyright: ignore[reportUnknownVariableType]


def _same_time(before: Any, after: Any) -> bool:
    """Compare to the second, because that's how a timestamp reads back."""
    if not isinstance(before, datetime) or not isinstance(after, str):
        return False
    try:
        written = datetime.fromisoformat(after)
    except ValueError:
        return False
    if written.tzinfo is None:
        return False
    return before.replace(microsecond=0) == written.replace(microsecond=0)


def _same_date(before: Any, after: Any) -> bool:
    if not isinstance(before, date) or not isinstance(after, str):
        return False
    try:
        return before == date.fromisoformat(after)
    except ValueError:
        return False


def is_same(item: Field, before: Any, after: Any) -> bool:
    """Whether writing `after` would leave a field that holds `before` as it is."""
    if item.type == FILE_FIELD_TYPE:
        return False  # An upload always adds a version.
    if item.type == "checkbox":
        # Clearing a checkbox unticks it. Anything else, such as "true", counts as a change.
        return (isinstance(after, bool) or after == "") and (before is True) == (after is True)
    if _is_empty(after):
        return _is_empty(before)
    if _is_empty(before):
        return False
    if item.type in _NUMERIC_TYPES:
        return _same_number(before, after)
    if item.type == "date":
        return _same_date(before, after)
    if item.type == "timestamp":
        return _same_time(before, after)
    if item.type == "user":
        return _same_user(before, after)
    if item.type == "multiuser":
        return _same_users(before, after)
    if item.type == "multitext":
        return (
            isinstance(before, list)
            and isinstance(after, list)
            and sorted(map(str, before)) == sorted(map(str, after))  # pyright: ignore[reportUnknownArgumentType]
        )
    if isinstance(after, bool | list | dict):
        return False
    return isinstance(before, str) and before == str(after)


def _shown(item: Field, value: Any, *, written: bool) -> Any:
    """A value as a preview shows it: a file's name, and None for anything empty."""
    if item.type == FILE_FIELD_TYPE:
        return _written_file_name(value) if written else _stored_file_name(value)
    if item.type == "checkbox" and value == "":
        return False
    return None if _is_empty(value) else value


def _written_file_name(value: Any) -> Any:
    return value.get("fileName") if isinstance(value, Mapping) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]


def _stored_file_name(value: Any) -> Any:
    """Only the name, as a stored file's value also holds who uploaded each version."""
    return value.latest.file_name if isinstance(value, FileAttachment) else None


def build_update_preview(
    rows: Mapping[int, Mapping[int, Any]], current: Mapping[int, Record], fields: FieldIndex
) -> UpdatePreview:
    """Compare what would be written with what the records hold."""
    changes: list[RecordChange] = []
    unchanged: list[int] = []
    missing: list[int] = []
    for record_id, cells in rows.items():
        record = current.get(record_id)
        if record is None:
            missing.append(record_id)
            continue
        changed: dict[str, ValueChange] = {}
        for field_id, after in cells.items():
            item = fields.resolve(field_id)
            before = record.get(field_id, _MISSING)
            if before is _MISSING or not is_same(item, before, after):
                changed[item.label] = ValueChange(
                    before=None if before is _MISSING else _shown(item, before, written=False),
                    after=_shown(item, after, written=True),
                )
        if changed:
            changes.append(RecordChange(record_id=record_id, fields=changed))
        else:
            unchanged.append(record_id)
    return UpdatePreview(
        changes=tuple(changes), unchanged_ids=tuple(unchanged), missing_ids=tuple(missing)
    )


def _new_record(cells: Mapping[int, Any], fields: FieldIndex) -> NewRecord:
    shown: dict[str, Any] = {}
    for field_id, value in cells.items():
        item = fields.resolve(field_id)
        shown[item.label] = _shown(item, value, written=True)
    return NewRecord(fields=shown)


def _cells(row: Mapping[str, Mapping[str, Any]]) -> dict[int, Any]:
    return {int(key): cell["value"] for key, cell in row.items()}


def build_insert_preview(
    rows: Sequence[Mapping[str, Mapping[str, Any]]], fields: FieldIndex
) -> InsertPreview:
    """What built rows would create, each as its own record."""
    return InsertPreview(records=tuple(_new_record(_cells(row), fields) for row in rows))


def merge_by_key(
    rows: Sequence[Mapping[str, Mapping[str, Any]]], key_field_id: int
) -> list[dict[int, Any]]:
    """Group built rows by their `merge_on` value, in order, a later row winning for a field, as
    Quickbase makes a later row with the same key change the record the earlier one wrote."""
    merged: dict[str, dict[int, Any]] = {}
    for row in rows:
        cells = _cells(row)
        key = repr(cells[key_field_id])
        merged.setdefault(key, {}).update(cells)
    return list(merged.values())


def build_upsert_preview(
    rows: Sequence[Mapping[int, Any]],
    current: Sequence[Record],
    key_field_id: int,
    fields: FieldIndex,
) -> UpsertPreview:
    """Match each merged row to the record holding its `merge_on` value, as Quickbase would,
    then compare it as an update, or show it as a new record when nothing matches."""
    key_field = fields.resolve(key_field_id)
    created: list[NewRecord] = []
    changes: list[RecordChange] = []
    unchanged: list[int] = []
    for cells in rows:
        wanted = cells[key_field_id]
        record = next(
            (
                found
                for found in current
                if is_same(key_field, found.get(key_field_id, None), wanted)
            ),
            None,
        )
        if record is None:
            created.append(_new_record(cells, fields))
            continue
        compared = build_update_preview({record.id: cells}, {record.id: record}, fields)
        changes.extend(compared.changes)
        unchanged.extend(compared.unchanged_ids)
    return UpsertPreview(
        created=tuple(created), changes=tuple(changes), unchanged_ids=tuple(unchanged)
    )
