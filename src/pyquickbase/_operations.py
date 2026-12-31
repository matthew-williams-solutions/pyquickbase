"""Describe a table operation as JSON Schema, and check a model's arguments. No network access.

Each operation is one entry in `_KINDS`: the fields it uses, its schema, and the check that turns a
model's arguments into a table call. Both come from the same lists of fields, so a model is never
offered something the check would refuse, or allowed something it wasn't offered. Adding an
operation means adding an entry, without touching the others.

The lists come from `BoundPolicy.offers()`, narrowed by the tool's own `fields`, so what's offered
is exactly what the policy allows. It's still checked on every request.
Error messages follow `_where_data.py`: they say where the mistake is and what's allowed, and don't
repeat the values they were given.
"""

import json
import math
import re
from collections import Counter
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Generic, Literal, Protocol, TypeVar, cast, get_args

from ._bound import BoundPolicy, ToolField
from ._confirm import ConfirmationKind
from ._decision import NamedItem, PolicyDecision
from ._models import RECORD_ID_FIELD, Field, FieldIndex, ReportInfo
from ._query import NO_VALUE, Condition, FieldRef, Group, WhereExpression
from ._read_request import ReadRequest
from ._summary import STATISTICS, GroupSort, GroupSortKind, Period, PeriodUnit
from ._where_data import case_hint, normalize_where, where_from_dict, where_schema
from ._writes import FileUpload, address_part
from .errors import (
    ConfigurationError,
    InvalidQueryError,
    InvalidValueError,
    PolicyRefusedError,
    QuickbaseError,
    UnknownFieldError,
    UnknownReportError,
)

TableOperationName = Literal[
    "query",
    "count",
    "summarize",
    "insert",
    "update",
    "upsert",
    "delete",
    "preview_insert",
    "preview_update",
    "preview_upsert",
    "preview_delete",
    "run_report",
    "run_summary_report",
    "run_formula",
    "download_file",
    "delete_file_version",
]
"""What an `TableOperation` does. Each runs the table or report method of the same name."""

DEFAULT_LIMIT = 20
DEFAULT_MAX_RECORDS = 100
DEFAULT_MAX_SUMMARY_RECORDS = 10_000
DEFAULT_MAX_ROWS = 100
_MAX_SORT_FIELDS = 5

_NUMERIC_TYPES = frozenset({"numeric", "currency", "percent", "rating", "duration"})
_DATE_TYPES = frozenset({"date", "timestamp"})
_RANGE_TYPES = _NUMERIC_TYPES | _DATE_TYPES | {"timeofday", "recordid"}
_UNGROUPABLE_TYPES = frozenset({"multitext", "multiuser", "file"})
_USER_TYPES = frozenset({"user", "multiuser"})
# Quickbase takes any text for a user, and makes a new user of an address it doesn't know, so a
# value must look like an email address, and the operation checks that each one is a user's.
_EMAIL = re.compile(r"[^@\s]+@[^@\s]+\.[^@\s]+")
_USER_TEXT = "A person's email address. They must already be a Quickbase user."
# Record ID, date created, date modified, record owner, and last modified by.
_TEXT_TYPES = frozenset(
    {
        "text",
        "text-multiple-choice",
        "text-multi-line",
        "rich-text",
        "email",
        "url",
        "phone",
        "predecessor",
    }
)
_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_TIME_OF_DAY = re.compile(r"[0-9]{2}:[0-9]{2}(:[0-9]{2})?")
_RECORD_ID_LABEL = "Record ID#"
_RECORD_ID_SCHEMA = {"type": "integer", "minimum": 1}


@dataclass(frozen=True, slots=True, kw_only=True)
class Allowed:
    """What an operation may use, after every limit on the client and the tool."""

    readable: tuple[Field, ...] = ()
    filterable: tuple[Field, ...] = ()
    sortable: tuple[Field, ...] = ()
    insertable: tuple[Field, ...] = ()
    updatable: tuple[Field, ...] = ()
    previewable: tuple[Field, ...] = ()
    upsertable: tuple[Field, ...] = ()
    """Fields it may both set on a new record and change, which an upsert's rows can hold."""
    upsert_previewable: tuple[Field, ...] = ()
    """Of those, the ones it may also read, which a preview of an upsert compares."""
    downloadable: tuple[Field, ...] = ()
    file_deletable: tuple[Field, ...] = ()
    can_delete: bool = False
    reports: tuple[ReportInfo, ...] = ()
    summary_reports: tuple[ReportInfo, ...] = ()
    max_records: int | None = None
    can_run_formula: bool = True
    address_parts: Mapping[int, Mapping[str, Field]] = field(default_factory=dict[int, Any])
    """Each address field's parts, by the names `Field.address_parts` gives them."""


class _Addressable(Protocol):
    """What an address and its parts are known by, in a `Field` and a `ToolField` alike."""

    @property
    def id(self) -> int: ...
    @property
    def label(self) -> str: ...
    @property
    def type(self) -> str: ...
    @property
    def mode(self) -> str | None: ...
    @property
    def address_parts(self) -> Mapping[str, int]: ...


_Item = TypeVar("_Item", bound=_Addressable)


class _Addresses(Generic[_Item]):
    """Writes an address as one field, holding its parts, where every part may be written.

    Quickbase refuses a write to the address itself, and takes one to each part. The parts of two
    addresses on a table have the same labels, such as `City`, and a tool names fields by label, so
    a part whose label another field offered also has is only written through its address.
    """

    def __init__(self, fields: Sequence[_Item]) -> None:
        by_id = {item.id: item for item in fields}
        self._fields = fields
        self.parts: dict[int, dict[str, _Item]] = {
            item.id: {name: by_id[part] for name, part in item.address_parts.items()}
            for item in fields
            if item.type == "address"
            and item.mode is None
            and item.address_parts
            and all(part in by_id for part in item.address_parts.values())
        }

    def __call__(self, offered: Sequence[_Item]) -> tuple[_Item, ...]:
        ids = {item.id for item in offered}
        whole = {
            address
            for address, parts in self.parts.items()
            if all(part.id in ids for part in parts.values())
        }
        labels = Counter(item.label for item in offered)
        covered = {
            part.id
            for address in whole
            for part in self.parts[address].values()
            if labels[part.label] > 1
        }
        return tuple(
            item
            for item in self._fields
            if (item.id in ids and item.id not in covered) or item.id in whole
        )


def _labels(fields: Sequence[Field]) -> list[str]:
    return [item.label for item in fields]


def _glossary(fields: Sequence[Field], descriptions: Mapping[int, str]) -> str:
    entries = [
        f"{item.label}: {descriptions[item.id]}" for item in fields if item.id in descriptions
    ]
    return f" Fields: {' '.join(entries)}" if entries else ""


def _check_names(data: Mapping[str, Any], allowed: Sequence[str], required: Sequence[str]) -> None:
    unknown = set(data) - set(allowed)
    if unknown:
        raise InvalidQueryError(
            f"The arguments have a key this tool doesn't take. Use only: {', '.join(allowed)}."
        )
    missing = [name for name in required if name not in data]
    if missing:
        raise InvalidQueryError(f"The arguments need {', '.join(missing)}.")


def _whole(value: Any, name: str, *, minimum: int, maximum: int | None = None) -> int:
    if type(value) is not int or value < minimum or (maximum is not None and value > maximum):
        top = "" if maximum is None else f" to {maximum}"
        raise InvalidQueryError(f"{name} must be a whole number from {minimum}{top}.")
    return value


def _field_names(value: Any, name: str, offered: Sequence[Field]) -> list[str]:
    labels = _labels(offered)
    if not isinstance(value, list) or not value:
        raise InvalidQueryError(f"{name} must be a list with at least one field.")
    items = cast(list[Any], value)
    for index, item in enumerate(items):
        if item not in labels:
            raise InvalidQueryError(
                f"{name}[{index}] ({item!r}) isn't a field this tool may use there."
                f"{case_hint(item, labels)}"
            )
    if len(set(items)) != len(items):
        raise InvalidQueryError(f"{name} names a field more than once.")
    return cast(list[str], items)


_DIRECTIONS = {"asc": "asc", "ascending": "asc", "desc": "desc", "descending": "desc"}
# Words a model writes for summarize's arguments, read as the ones the schema lists.
_AGGREGATE_ALIASES = {
    "total": "sum",
    "average": "avg",
    "mean": "avg",
    "minimum": "min",
    "maximum": "max",
    "stdev": "std_dev",
    "stddev": "std_dev",
    "standard_deviation": "std_dev",
    "count_distinct": "distinct_count",
    "unique_count": "distinct_count",
}
# Keys a model writes for an order_by item's direction, other than direction itself.
_DIRECTION_KEYS = ("order", "dir", "sort_order")


def _sort_item(item: Any) -> Any:
    """An order_by item as `{"field": ..., "direction": ...}`, from the shapes models write: a
    bare label, `"order": "DESC"`, or `"descending": true`. Anything else is left to be refused."""
    if isinstance(item, str):
        return {"field": item, "direction": "asc"}
    if not isinstance(item, Mapping):
        return item
    entry = dict(cast(Mapping[str, Any], item))
    if "direction" not in entry:
        for key in _DIRECTION_KEYS:
            if key in entry:
                entry["direction"] = entry.pop(key)
                break
    for key, value in (("descending", "desc"), ("ascending", "asc")):
        if "direction" not in entry and isinstance(entry.get(key), bool):
            flag = entry.pop(key)
            entry["direction"] = value if flag else ("asc" if value == "desc" else "desc")
    direction = entry.get("direction")
    if isinstance(direction, str):
        entry["direction"] = _DIRECTIONS.get(direction.strip().casefold(), direction)
    return entry


def normalize_arguments(data: Mapping[str, Any], offered: Collection[str]) -> dict[str, Any]:
    """Arguments in the spelling the schema lists, from the ones models tend to write: `sort` for
    `order_by`, one item for a list, `total` for `sum`, and the aliases of `normalize_where()`.
    Each alias means exactly one thing, and labels are never guessed, so nothing here changes what
    a call does."""
    found = dict(data)
    if "sort" in found and "order_by" not in found and "order_by" in offered:
        found["order_by"] = found.pop("sort")
    if "order_by" in found:
        order: Any = found["order_by"]
        if isinstance(order, str | Mapping):
            order = [order]
        if isinstance(order, list | tuple):
            found["order_by"] = [_sort_item(item) for item in cast(list[Any], order)]
    for old, new in _AGGREGATE_ALIASES.items():
        if old in found and new not in found and new in offered:
            found[new] = found.pop(old)
    if "where" in found:
        found["where"] = normalize_where(found["where"])
    return found


def _sort(value: Any, offered: Sequence[Field]) -> list[int]:
    """Read `order_by` as field IDs, negative for descending, which no label can make ambiguous."""
    ids = {item.label: item.id for item in offered}
    if not isinstance(value, list) or not value or len(value) > _MAX_SORT_FIELDS:  # pyright: ignore[reportUnknownArgumentType]
        raise InvalidQueryError(f"order_by must be a list of 1 to {_MAX_SORT_FIELDS} fields.")
    found: list[int] = []
    for index, item in enumerate(cast(list[Any], value)):
        path = f"order_by[{index}]"
        if not isinstance(item, Mapping) or not set(item) <= {"field", "direction"}:  # pyright: ignore[reportUnknownArgumentType]
            raise InvalidQueryError(
                f'{path} must be {{"field": ..., "direction": "asc" or "desc"}}.'
            )
        entry = cast(Mapping[str, Any], item)
        if entry.get("field") not in ids:
            hint = case_hint(entry.get("field"), ids)
            raise InvalidQueryError(f"{path}.field isn't a field this tool may sort by.{hint}")
        direction = entry.get("direction", "asc")
        if direction not in ("asc", "desc"):
            raise InvalidQueryError(f"{path}.direction must be asc or desc.")
        field_id = ids[entry["field"]]
        found.append(-field_id if direction == "desc" else field_id)
    return found


def _period(item: Mapping[str, Any], path: str, dates: Sequence[Field]) -> Period:
    if set(item) != {"field", "unit"}:
        raise InvalidQueryError(f'{path} must be a label, or {{"field": ..., "unit": ...}}.')
    if item["field"] not in _labels(dates):
        raise InvalidQueryError(f"{path}.field isn't a date field this tool may group by.")
    if item["unit"] not in get_args(PeriodUnit):
        raise InvalidQueryError(f"{path}.unit must be one of: {', '.join(get_args(PeriodUnit))}.")
    return Period(item["field"], item["unit"])


@dataclass(frozen=True, slots=True)
class _Converter:
    field: Field
    parts: Mapping[str, Field] | None = None

    def __call__(self, value: Any, path: str) -> Any:
        """Turn a JSON value into what a write takes, or raise. None clears the field."""
        item = self.field
        kind = item.type
        if self.parts is not None:
            return _address_value(value, path, self.parts)
        if kind == "file":
            # Quickbase ignores null on a file field, so it can't clear one.
            return _file_upload(value, path)
        if value is None:
            return None
        if kind in _TEXT_TYPES:
            if not isinstance(value, str):
                raise InvalidValueError(f"{path} must be text.")
            if _closed_choices(item) and value not in item.choices:
                hint = case_hint(value, item.choices).replace("Labels", "Choices")
                raise InvalidValueError(f"{path} must be one of the field's choices.{hint}")
            return value
        if kind == "duration":
            whole = isinstance(value, int) or (isinstance(value, float) and value.is_integer())
            if isinstance(value, bool) or not whole:
                raise InvalidValueError(
                    f"{path} must be whole milliseconds, such as 3600000 for an hour."
                )
            return int(value)
        if kind in _NUMERIC_TYPES:
            if isinstance(value, bool) or not isinstance(value, int | float):
                raise InvalidValueError(f"{path} must be a number.")
            if isinstance(value, float) and not math.isfinite(value):
                raise InvalidValueError(f"{path} must be a finite number.")
            return value
        if kind == "checkbox":
            if not isinstance(value, bool):
                raise InvalidValueError(f"{path} must be true or false.")
            return value
        if kind == "date":
            return _date(value, path)
        if kind == "timestamp":
            return _timestamp(value, path)
        if kind == "timeofday":
            if not isinstance(value, str) or not _TIME_OF_DAY.fullmatch(value):
                raise InvalidValueError(f"{path} must be a time of day as HH:MM or HH:MM:SS.")
            return value
        if kind == "multitext":
            items = cast(list[Any], value) if isinstance(value, list) else None
            if items is None or not all(isinstance(entry, str) for entry in items):
                raise InvalidValueError(f"{path} must be a list of text.")
            return items
        if kind == "user":
            if not isinstance(value, str) or not _EMAIL.fullmatch(value.strip()):
                raise InvalidValueError(f"{path} must be a person's email address.")
            return value.strip()
        if kind == "multiuser":
            items = cast(list[Any], value) if isinstance(value, list) else None
            if items is None or not all(
                isinstance(entry, str) and _EMAIL.fullmatch(entry.strip()) for entry in items
            ):
                raise InvalidValueError(f"{path} must be a list of email addresses.")
            return [cast(str, entry).strip() for entry in items]
        raise InvalidValueError(f"{path} can't be written by this tool.")  # pragma: no cover


def _address_value(value: Any, path: str, parts: Mapping[str, Field]) -> dict[str, Any]:
    """An address as its parts, each checked like its own field. Null clears every part."""
    if value is None:
        return dict.fromkeys(parts)
    if not isinstance(value, Mapping) or not value:
        raise InvalidValueError(
            f"{path} must be an object of the address's parts: {', '.join(parts)}."
        )
    found: dict[str, Any] = {}
    for name, part_value in cast(Mapping[Any, Any], value).items():
        part = address_part(name) if isinstance(name, str) else ""
        if part not in parts:
            raise InvalidValueError(
                f"{path}.{name} isn't a part of the address. Use: {', '.join(parts)}."
            )
        found[part] = _Converter(parts[part])(part_value, f"{path}.{part}")
    return found


def _closed_choices(item: Field) -> bool:
    """Whether a field only takes its listed choices."""
    return item.type == "text-multiple-choice" and bool(item.choices) and not item.allow_new_choices


def _date(value: Any, path: str) -> date:
    try:
        if isinstance(value, str) and _ISO_DATE.fullmatch(value):
            return date.fromisoformat(value)
    except ValueError:
        pass
    raise InvalidValueError(f"{path} must be a date as YYYY-MM-DD.")


def _timestamp(value: Any, path: str) -> datetime:
    problem = f"{path} must be an ISO 8601 time with a time zone, like 2026-12-01T09:30:00Z."
    if not isinstance(value, str) or "T" not in value:
        raise InvalidValueError(problem)
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        raise InvalidValueError(problem) from None
    if parsed.tzinfo is None:
        raise InvalidValueError(problem)
    return parsed


def _value_schema(
    item: Field, description: str | None, parts: Mapping[str, Field] | None = None
) -> dict[str, Any]:
    kind = item.type
    schema: dict[str, Any]
    if parts is not None:
        schema = {
            "type": ["object", "null"],
            "properties": {name: _value_schema(part, None) for name, part in parts.items()},
            "additionalProperties": False,
            "minProperties": 1,
            "description": "An address, by its parts. A part left out stays as it is, and null "
            "clears it. Null for the whole address clears every part.",
        }
    elif kind in _TEXT_TYPES:
        schema = {"type": ["string", "null"]}
        if _closed_choices(item):
            schema = {"enum": [*item.choices, None]}
    elif kind == "duration":
        schema = {
            "type": ["integer", "null"],
            "description": "A length of time in whole milliseconds, so an hour is 3600000.",
        }
    elif kind == "percent":
        schema = {"type": ["number", "null"], "description": "A fraction, so 50% is 0.5."}
    elif kind in _NUMERIC_TYPES:
        schema = {"type": ["number", "null"]}
    elif kind == "checkbox":
        schema = {"type": ["boolean", "null"]}
    elif kind == "date":
        schema = {"type": ["string", "null"], "description": "A date, as YYYY-MM-DD."}
    elif kind == "timestamp":
        schema = {
            "type": ["string", "null"],
            "description": "A time, as ISO 8601 with a time zone, like 2026-12-01T09:30:00Z.",
        }
    elif kind == "timeofday":
        schema = {"type": ["string", "null"], "description": "A time of day, as HH:MM:SS."}
    elif kind == "file":
        schema = {
            "type": "object",
            "properties": {
                "file_name": {"type": "string", "minLength": 1},
                "text": {"type": "string"},
            },
            "required": ["file_name", "text"],
            "additionalProperties": False,
            "description": "A new version of the file, from its text.",
        }
    elif kind == "user":
        schema = {"type": ["string", "null"], "description": _USER_TEXT}
    elif kind == "multiuser":
        schema = {
            "type": ["array", "null"],
            "items": {"type": "string"},
            "description": "Email addresses of people who are already Quickbase users.",
        }
    else:
        schema = {"type": ["array", "null"], "items": {"type": "string"}}
    if description:
        found = schema.get("description")
        schema["description"] = f"{description} {found}" if found else description
    return schema


def _file_upload(value: Any, path: str) -> FileUpload:
    if isinstance(value, FileUpload):
        # Put there by the application, as a model's arguments are JSON and can't hold one.
        return value
    shape = f'{path} must be {{"file_name": ..., "text": ...}}, with the file\'s text.'
    if not isinstance(value, Mapping) or set(value) != {"file_name", "text"}:  # pyright: ignore[reportUnknownArgumentType]
        raise InvalidValueError(shape)
    upload = cast(Mapping[str, Any], value)
    name, text = upload["file_name"], upload["text"]
    if not isinstance(name, str) or not name.strip() or not isinstance(text, str):
        raise InvalidValueError(shape)
    return FileUpload(name, text.encode("utf-8"))


def _whole_id(value: Any, path: str) -> int:
    if type(value) is not int or value < 1:
        raise InvalidValueError(f"{path} must be a positive whole number.")
    return value


def _array_of(labels: list[str], description: str) -> dict[str, Any]:
    return {
        "type": "array",
        "items": {"enum": labels},
        "minItems": 1,
        "uniqueItems": True,
        "description": description,
    }


def _object(properties: dict[str, Any], required: Sequence[str] = ()) -> dict[str, Any]:
    schema: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
    }
    if required:
        schema["required"] = list(required)
    # Separates every part, so that changing one in a tool's schema can't change another.
    return json.loads(json.dumps(schema))


@dataclass(frozen=True, slots=True, kw_only=True)
class Context:
    """Everything an operation's schema and checks are built from."""

    allowed: Allowed
    descriptions: Mapping[int, str]
    report_descriptions: Mapping[str, str]
    limit: int
    max_rows: int
    formula: str | None
    scope: WhereExpression | None = None
    scope_text: str = ""
    """The scope as a model reads it, such as `Billable is true`."""
    scope_labels: frozenset[str] = frozenset()
    """The labels of the fields the scope uses, which a write can't set."""
    require_preview: bool = False
    max_default_fields: int | None = None
    """For `query`: the most default fields to return when `select` is left out."""


@dataclass(frozen=True, slots=True, kw_only=True)
class Call:
    """What to call, with checked arguments.

    `method` is a table method, or a report method when `report_id` is set. `record_ids` are the
    records a call names directly, which a scope has to be checked against before it runs.
    `most` is how many records its `where` may match, which is counted before it runs.
    """

    method: str
    arguments: dict[str, Any] = field(default_factory=dict[str, Any])
    report_id: str | None = None
    record_ids: tuple[int, ...] = ()
    most: int | None = None
    # A summary's groups: how to sort them, and which of them to return.
    group_sort: tuple[GroupSort, ...] = ()
    group_limit: int | None = None
    group_skip: int = 0
    # How many default fields a query left out, because there are more than max_default_fields.
    fields_left_out: int = 0


# Parts of a schema, each with the check that reads it back.


def _where(ctx: Context, *, required: bool) -> dict[str, Any]:
    filterable = ctx.allowed.filterable
    if not filterable:
        return {}
    schema = where_schema(fields=filterable)
    limited = (
        f" Every record this tool reaches also matches: {ctx.scope_text}." if ctx.scope_text else ""
    )
    schema["description"] = (
        f"{schema['description']}{' Required.' if required else ''}{limited}"
        f"{_glossary(filterable, ctx.descriptions)}"
    )
    return {"where": schema}


def _read_where(
    ctx: Context, data: Any, scope: WhereExpression | None, *, required: bool
) -> WhereExpression | None:
    if data is None:
        if required:
            raise InvalidQueryError("where is required, and can't be empty.")
        return scope
    if not isinstance(data, Mapping):
        raise InvalidQueryError("where must be an object.")
    condition = where_from_dict(cast(Mapping[str, Any], data), fields=ctx.allowed.filterable)
    return condition if scope is None else scope & condition


def _select(ctx: Context) -> dict[str, Any]:
    readable = ctx.allowed.readable
    if not readable:
        return {}
    description = "The fields to return. Defaults to the table's usual fields."
    return {
        "select": _array_of(_labels(readable), description + _glossary(readable, ctx.descriptions))
    }


def _order_by(ctx: Context) -> dict[str, Any]:
    sortable = ctx.allowed.sortable
    if not sortable:
        return {}
    return {
        "order_by": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "field": {"enum": _labels(sortable)},
                    "direction": {"enum": ["asc", "desc"]},
                },
                "required": ["field"],
                "additionalProperties": False,
            },
            "minItems": 1,
            "maxItems": _MAX_SORT_FIELDS,
            "description": "The fields to sort by, first to last. Direction defaults to asc."
            + _glossary(sortable, ctx.descriptions),
        }
    }


def _delete_where(ctx: Context) -> dict[str, Any]:
    found = _where(ctx, required=True)
    if found:
        found["where"]["description"] += (
            f" A delete that matches more than {ctx.limit} records is refused, and deletes nothing."
        )
    return found


def _limit(ctx: Context, what: str = "records") -> dict[str, Any]:
    default = min(DEFAULT_LIMIT, ctx.limit)
    return {
        "limit": {
            "type": "integer",
            "minimum": 1,
            "maximum": ctx.limit,
            "description": f"The most {what} to return. Defaults to {default}.",
        }
    }


def _read_limit(ctx: Context, arguments: Mapping[str, Any]) -> int:
    default = min(DEFAULT_LIMIT, ctx.limit)
    return _whole(arguments.get("limit", default), "limit", minimum=1, maximum=ctx.limit)


_SKIP = {
    "skip": {
        "type": "integer",
        "minimum": 0,
        "description": "How many to pass over first. Use the previous result's page.next_skip.",
    }
}


def _record_id(description: str) -> dict[str, Any]:
    return {"record_id": {**_RECORD_ID_SCHEMA, "description": description}}


def _file_field(fields: Sequence[Field], ctx: Context) -> dict[str, Any]:
    return {
        "field": {
            "enum": _labels(fields),
            "description": "The file field." + _glossary(fields, ctx.descriptions),
        }
    }


def _read_file_field(value: Any, fields: Sequence[Field]) -> str:
    if value not in _labels(fields):
        raise InvalidQueryError("field isn't a file field this tool may use.")
    return cast(str, value)


def _report(reports: Sequence[ReportInfo], ctx: Context) -> dict[str, Any]:
    entries = [
        f"{item.id}: {item.name}"
        + (f", {ctx.report_descriptions[item.id]}" if item.id in ctx.report_descriptions else "")
        for item in reports
    ]
    return {
        "report": {
            "enum": [item.id for item in reports],
            "description": f"The report's ID, or its name. Reports: {'; '.join(entries)}.",
        }
    }


def _find_report(value: Any, reports: Sequence[ReportInfo]) -> str | None:
    """The ID of the listed report that `value` names, as its ID, its ID as a number, or its exact
    name ignoring case, as models send all three. None if it names none of them."""
    ids = [item.id for item in reports]
    if isinstance(value, str) and value in ids:
        return value
    if isinstance(value, int) and not isinstance(value, bool) and str(value) in ids:
        return str(value)
    if isinstance(value, str):
        named = [item.id for item in reports if item.name.casefold() == value.casefold()]
        if len(named) > 1:
            raise InvalidQueryError(
                "Several reports this tool may run have that name. Use the report's ID instead."
            )
        if named:
            return named[0]
    return None


def _read_report(
    value: Any, reports: Sequence[ReportInfo], other: Sequence[ReportInfo], *, summary: bool
) -> str:
    found = _find_report(value, reports)
    if found is not None:
        return found
    try:
        elsewhere = _find_report(value, other)
    except InvalidQueryError:
        elsewhere = None
    if elsewhere is not None:
        # The ID is one the client may run anyway, so naming it reveals nothing.
        kind, use = (
            ("a table", "run_report") if summary else ("a summary or chart", "run_summary_report")
        )
        raise InvalidQueryError(
            f"Report {elsewhere} isn't a report this tool may run: it's {kind} report, so use the "
            f"{use} operation."
        )
    raise InvalidQueryError(
        "report isn't a report this tool may run. Use an ID or name its schema lists."
    )


def _records(ctx: Context, *, update: bool, group: str) -> dict[str, Any]:
    offered: Sequence[Field] = getattr(ctx.allowed, group)
    properties: dict[str, Any] = {}
    if update:
        properties[_RECORD_ID_LABEL] = {**_RECORD_ID_SCHEMA, "description": "The record to change."}
    offered = [item for item in offered if item.label not in ctx.scope_labels]
    for item in offered:
        properties[item.label] = _value_schema(
            item, ctx.descriptions.get(item.id), ctx.allowed.address_parts.get(item.id)
        )
    record: dict[str, Any] = {
        "type": "object",
        "properties": properties,
        "additionalProperties": False,
        "minProperties": 2 if update else 1,
    }
    required = [_RECORD_ID_LABEL] if update else [item.label for item in offered if item.required]
    if required:
        record["required"] = required
    return {
        "records": {
            "type": "array",
            "items": record,
            "minItems": 1,
            "maxItems": ctx.max_rows,
            "description": "The records. A field set to null is cleared, except a file field."
            + _scope_note(ctx, update=update),
        }
    }


def _merge_fields(ctx: Context, group: str) -> list[Field]:
    """The unique fields an upsert in this group may match on, which every row sets."""
    offered: Sequence[Field] = getattr(ctx.allowed, group)
    return [item for item in offered if item.unique and item.label not in ctx.scope_labels]


def _upsert_records(ctx: Context, group: str) -> dict[str, Any]:
    labels = [item.label for item in _merge_fields(ctx, group)]
    return {
        **_records(ctx, update=False, group=group),
        "merge_on": {
            "type": "string",
            "enum": labels,
            "description": "The unique field that says which record a row is: a row whose value "
            "matches a record's changes that record, and any other row creates one. Every row "
            "must set it.",
        },
    }


def _upsert_available(group: str) -> Callable[[Allowed, str | None], str | None]:
    def check(allowed: Allowed, formula: str | None) -> str | None:
        offered: Sequence[Field] = getattr(allowed, group)
        if not offered:
            return "it may not both create and change records in this table"
        if not any(item.unique for item in offered):
            return "it may not set any unique field of this table, which an upsert matches on"
        return None

    return check


def _scope_note(ctx: Context, *, update: bool) -> str:
    if not ctx.scope_text:
        return ""
    if update:
        return (
            f" This tool only changes records that match its scope ({ctx.scope_text}), and can't "
            "change the fields the scope uses."
        )
    return (
        f" Every new record is made to match this tool's scope ({ctx.scope_text}), so the "
        "fields it uses are filled in and can't be set."
    )


def _read_records(ctx: Context, value: Any, *, update: bool, group: str) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not value:
        raise InvalidValueError("records must be a list with at least one record.")
    rows = cast(list[Any], value)
    if len(rows) > ctx.max_rows:
        raise InvalidValueError(
            f"records can have at most {ctx.max_rows} records. Send the rest separately."
        )
    offered: Sequence[Field] = getattr(ctx.allowed, group)
    converters = {
        item.label: _Converter(item, ctx.allowed.address_parts.get(item.id)) for item in offered
    }
    readable = {item.label for item in ctx.allowed.readable}
    built: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        path = f"records[{index}]"
        if not isinstance(row, Mapping) or not row:
            raise InvalidValueError(f"{path} must be an object with at least one field.")
        cells: dict[str, Any] = {}
        for key, item in cast(Mapping[str, Any], row).items():
            if update and key == _RECORD_ID_LABEL:
                cells[key] = _whole_id(item, f"{path}.{_RECORD_ID_LABEL}")
                continue
            converter = converters.get(key)
            if key in ctx.scope_labels:
                does = "no change may alter it" if update else "it's filled in on every new record"
                raise InvalidValueError(
                    f"{path}.{key} is fixed by this tool's scope ({ctx.scope_text}), so {does}. "
                    "Leave it out."
                )
            if converter is None and key in readable:
                # The label is one the tool offers to read, so naming it reveals nothing.
                raise InvalidValueError(
                    f"{path}.{key} can be read, but this tool may not write it. Leave it out."
                )
            if converter is None:
                raise InvalidValueError(
                    f"{path} has a field this tool may not write. Use only the fields its schema "
                    f"lists.{case_hint(key, [*converters, *readable])}"
                )
            cells[key] = converter(item, f"{path}.{key}")
        if update and _RECORD_ID_LABEL not in cells:
            raise InvalidValueError(f"{path} needs {_RECORD_ID_LABEL}, to say which record.")
        if update and len(cells) == 1:
            raise InvalidValueError(f"{path} doesn't change any field.")
        built.append(cells)
    return built


def _summary_fields(ctx: Context) -> dict[str, Sequence[Field]]:
    readable = ctx.allowed.readable
    groupable = [item for item in readable if item.type not in _UNGROUPABLE_TYPES]
    return {
        "group_by": groupable,
        "dates": [item for item in readable if item.type in _DATE_TYPES],
        **{
            name: groupable
            if statistic.takes is None
            else [item for item in readable if item.type in statistic.takes]
            for name, statistic in STATISTICS.items()
        },
    }


def _summary(ctx: Context) -> dict[str, Any]:
    offered = _summary_fields(ctx)
    parts: dict[str, Any] = {}
    groupable, dates = offered["group_by"], offered["dates"]
    if groupable:
        choices: list[Any] = [{"enum": _labels(groupable)}]
        if dates:
            choices.append(
                {
                    "type": "object",
                    "properties": {
                        "field": {"enum": _labels(dates)},
                        "unit": {"enum": list(get_args(PeriodUnit))},
                    },
                    "required": ["field", "unit"],
                    "additionalProperties": False,
                }
            )
        parts["group_by"] = {
            "type": "array",
            "items": {"anyOf": choices} if len(choices) > 1 else choices[0],
            "minItems": 1,
            "description": "The fields to group by. Group a date by day, week, month, quarter, "
            'or year with {"field": ..., "unit": ...}. Without this, there\'s one group.'
            + _glossary(groupable, ctx.descriptions),
        }
    for name, statistic in STATISTICS.items():
        if offered[name]:
            parts[name] = _array_of(_labels(offered[name]), f"Fields to {statistic.does}.")
    if dates:
        parts["compare_periods"] = {
            "type": "boolean",
            "description": "Add each group's change since the period before, such as month over "
            "month. group_by needs exactly one date with a unit.",
        }
    parts["order_by"] = {
        "type": "array",
        "minItems": 1,
        "maxItems": _MAX_SORT_FIELDS,
        "items": {
            "type": "object",
            "properties": {
                "by": {"enum": list(get_args(GroupSortKind))},
                "field": {"type": "string"},
                "direction": {"enum": ["asc", "desc"]},
            },
            "required": ["by"],
            "additionalProperties": False,
        },
        "description": 'How to sort the groups, first to last: by "count", by "group" and a '
        'group_by field, or by a statistic, such as "sum", and a field it calculates. Empty '
        "values sort last. Without this, groups are in order of their values. For the most or "
        'the top groups, sort by count or a total, "desc", and set limit.',
    }
    parts["limit"] = {
        "type": "integer",
        "minimum": 1,
        "description": "The most groups to return. Every matching record is still summarized.",
    }
    parts["skip"] = {
        "type": "integer",
        "minimum": 0,
        "description": "How many groups to pass over first. Use the last result's page.next_skip.",
    }
    return parts


def _read_summary(ctx: Context, arguments: Mapping[str, Any]) -> dict[str, Any]:
    offered = _summary_fields(ctx)
    found: dict[str, Any] = {"max_records_scanned": ctx.limit}
    if "group_by" in arguments:
        value = arguments["group_by"]
        if not isinstance(value, list) or not value:
            raise InvalidQueryError("group_by must be a list with at least one field.")
        groups: list[Any] = []
        for index, item in enumerate(cast(list[Any], value)):
            path = f"group_by[{index}]"
            if isinstance(item, Mapping):
                groups.append(_period(cast(Mapping[str, Any], item), path, offered["dates"]))
            elif item in _labels(offered["group_by"]):
                groups.append(item)
            else:
                hint = case_hint(item, _labels(offered["group_by"]))
                raise InvalidQueryError(f"{path} isn't a field this tool may group by.{hint}")
        found["group_by"] = groups
    for key in STATISTICS:
        if key in arguments:
            found[key] = _field_names(arguments[key], key, offered[key])
    if "compare_periods" in arguments:
        compare = arguments["compare_periods"]
        if not isinstance(compare, bool):
            raise InvalidQueryError("compare_periods must be true or false.")
        found["compare_periods"] = compare
    return found


def _group_sort(value: Any, summary: Mapping[str, Any]) -> tuple[GroupSort, ...]:
    """Read a summary's `order_by`, checking each field is one the summary groups or calculates."""
    if not isinstance(value, list) or not value or len(value) > _MAX_SORT_FIELDS:  # pyright: ignore[reportUnknownArgumentType]
        raise InvalidQueryError(f"order_by must be a list of 1 to {_MAX_SORT_FIELDS} sorts.")
    groups = [
        str(item.field if isinstance(item, Period) else item)
        for item in cast(list[Any], summary.get("group_by", []))
    ]
    found: list[GroupSort] = []
    for index, item in enumerate(cast(list[Any], value)):
        path = f"order_by[{index}]"
        if not isinstance(item, Mapping) or not set(item) <= {"by", "field", "direction"}:  # pyright: ignore[reportUnknownArgumentType]
            raise InvalidQueryError(
                f'{path} must be {{"by": ..., "field": ..., "direction": ...}}.'
            )
        entry = cast(Mapping[str, Any], item)
        kind = entry.get("by")
        if kind not in get_args(GroupSortKind):
            kinds = ", ".join(get_args(GroupSortKind))
            raise InvalidQueryError(f"{path}.by must be one of: {kinds}.")
        direction = entry.get("direction", "asc")
        if direction not in ("asc", "desc"):
            raise InvalidQueryError(f"{path}.direction must be asc or desc.")
        label = entry.get("field")
        if kind == "count":
            if label is not None:
                raise InvalidQueryError(f"{path} sorts by count, which takes no field.")
        else:
            offered: list[str] = groups if kind == "group" else list(summary.get(str(kind), []))
            if label not in offered:
                what = "group_by" if kind == "group" else kind
                hint = case_hint(label, offered)
                raise InvalidQueryError(
                    f"{path}.field must be a field this summary has in {what}.{hint}"
                )
        found.append(GroupSort(cast(GroupSortKind, kind), label, direction == "desc"))
    return tuple(found)


# The operations.

Plan = Callable[[Context, Mapping[str, Any], WhereExpression | None], Call]


@dataclass(frozen=True, slots=True, kw_only=True)
class Kind:
    """One operation: what it needs, its schema, and how its arguments become a call.

    `fields` names the groups of `Allowed` it offers, which descriptions must be for. `available`
    says why it can't run, or returns None if it can.
    """

    fields: tuple[str, ...]
    properties: Callable[[Context], dict[str, Any]]
    required: tuple[str, ...] = ()
    plan: Plan
    available: Callable[[Allowed, str | None], str | None]
    scoped: bool = True


def _always(allowed: Allowed, formula: str | None) -> str | None:
    return None


def _needs(group: str, reason: str) -> Callable[[Allowed, str | None], str | None]:
    def check(allowed: Allowed, formula: str | None) -> str | None:
        return None if getattr(allowed, group) else reason

    return check


def _plan_query(ctx: Context, arguments: Mapping[str, Any], scope: WhereExpression | None) -> Call:
    found: dict[str, Any] = {
        "where": _read_where(ctx, arguments.get("where"), scope, required=False),
        "limit": _read_limit(ctx, arguments),
        "skip": _whole(arguments.get("skip", 0), "skip", minimum=0),
    }
    left_out = 0
    if "select" in arguments:
        found["select"] = _field_names(arguments["select"], "select", ctx.allowed.readable)
    elif ctx.max_default_fields is not None:
        defaults = [item for item in ctx.allowed.readable if item.appears_by_default]
        if len(defaults) > ctx.max_default_fields:
            found["select"] = _labels(defaults[: ctx.max_default_fields])
            left_out = len(defaults) - ctx.max_default_fields
    if "order_by" in arguments:
        found["order_by"] = _sort(arguments["order_by"], ctx.allowed.sortable)
    return Call(method="query_page", arguments=found, fields_left_out=left_out)


def _plan_where(method: str, *, required: bool, capped: bool = False) -> Plan:
    def build(ctx: Context, arguments: Mapping[str, Any], scope: WhereExpression | None) -> Call:
        where = _read_where(ctx, arguments.get("where"), scope, required=required)
        return Call(method=method, arguments={"where": where}, most=ctx.limit if capped else None)

    return build


def _plan_summarize(
    ctx: Context, arguments: Mapping[str, Any], scope: WhereExpression | None
) -> Call:
    found = _read_summary(ctx, arguments)
    found["where"] = _read_where(ctx, arguments.get("where"), scope, required=False)
    order = _group_sort(arguments["order_by"], found) if "order_by" in arguments else ()
    limit = arguments.get("limit")
    return Call(
        method="summarize",
        arguments=found,
        group_sort=order,
        group_limit=None if limit is None else _whole(limit, "limit", minimum=1),
        group_skip=_whole(arguments.get("skip", 0), "skip", minimum=0),
    )


def _plan_records(method: str, *, update: bool, group: str) -> Plan:
    def build(ctx: Context, arguments: Mapping[str, Any], scope: WhereExpression | None) -> Call:
        rows = _read_records(ctx, arguments["records"], update=update, group=group)
        ids = tuple(sorted({row[_RECORD_ID_LABEL] for row in rows})) if update else ()
        return Call(method=method, arguments={"rows": rows}, record_ids=ids)

    return build


def _plan_upsert(method: str, *, group: str) -> Plan:
    def build(ctx: Context, arguments: Mapping[str, Any], scope: WhereExpression | None) -> Call:
        merge_on = arguments["merge_on"]
        labels = [item.label for item in _merge_fields(ctx, group)]
        if merge_on not in labels:
            raise InvalidValueError(f"merge_on must be one of: {', '.join(labels)}.")
        rows = _read_records(ctx, arguments["records"], update=False, group=group)
        for index, row in enumerate(rows):
            if merge_on not in row or row[merge_on] is None:
                raise InvalidValueError(
                    f"records[{index}] needs {merge_on}, to say which record it is."
                )
        return Call(method=method, arguments={"rows": rows, "merge_on": merge_on})

    return build


def _plan_preview_delete(
    ctx: Context, arguments: Mapping[str, Any], scope: WhereExpression | None
) -> Call:
    found: dict[str, Any] = {
        "where": _read_where(ctx, arguments.get("where"), scope, required=True),
        "limit": _read_limit(ctx, arguments),
    }
    if "select" in arguments:
        found["select"] = _field_names(arguments["select"], "select", ctx.allowed.readable)
    return Call(method="preview_delete", arguments=found)


def _no_scope(scope: WhereExpression | None) -> None:
    if scope is not None:
        raise InvalidQueryError("A report runs with its own filter, so it can't take a scope.")


def _plan_report(ctx: Context, arguments: Mapping[str, Any], scope: WhereExpression | None) -> Call:
    _no_scope(scope)
    report_id = _read_report(
        arguments["report"], ctx.allowed.reports, ctx.allowed.summary_reports, summary=False
    )
    found = {
        "limit": _read_limit(ctx, arguments),
        "skip": _whole(arguments.get("skip", 0), "skip", minimum=0),
    }
    return Call(method="run_page", arguments=found, report_id=report_id)


def _plan_summary_report(
    ctx: Context, arguments: Mapping[str, Any], scope: WhereExpression | None
) -> Call:
    _no_scope(scope)
    report_id = _read_report(
        arguments["report"], ctx.allowed.summary_reports, ctx.allowed.reports, summary=True
    )
    found = {"max_total": _read_limit(ctx, arguments)}
    return Call(method="run_summary", arguments=found, report_id=report_id)


def _plan_formula(
    ctx: Context, arguments: Mapping[str, Any], scope: WhereExpression | None
) -> Call:
    found: dict[str, Any] = {"formula": ctx.formula}
    ids: tuple[int, ...] = ()
    if "record_id" in arguments:
        found["record_id"] = _whole(arguments["record_id"], "record_id", minimum=1)
        ids = (found["record_id"],)
    elif scope is not None:
        raise InvalidQueryError("record_id is required, as this tool is limited to some records.")
    return Call(method="run_formula", arguments=found, record_ids=ids)


def _plan_download(
    ctx: Context, arguments: Mapping[str, Any], scope: WhereExpression | None
) -> Call:
    record_id = _whole(arguments["record_id"], "record_id", minimum=1)
    found: dict[str, Any] = {
        "record_id": record_id,
        "field": _read_file_field(arguments["field"], ctx.allowed.downloadable),
    }
    if "version" in arguments:
        found["version"] = _whole(arguments["version"], "version", minimum=1)
    return Call(method="download_file", arguments=found, record_ids=(record_id,))


def _plan_delete_file(
    ctx: Context, arguments: Mapping[str, Any], scope: WhereExpression | None
) -> Call:
    record_id = _whole(arguments["record_id"], "record_id", minimum=1)
    found = {
        "record_id": record_id,
        "field": _read_file_field(arguments["field"], ctx.allowed.file_deletable),
        "version": _whole(arguments["version"], "version", minimum=1),
    }
    return Call(method="delete_file_version", arguments=found, record_ids=(record_id,))


def _version(description: str) -> dict[str, Any]:
    return {"version": {"type": "integer", "minimum": 1, "description": description}}


_KINDS: dict[TableOperationName, Kind] = {
    "query": Kind(
        fields=("readable", "filterable", "sortable"),
        properties=lambda ctx: {
            **_where(ctx, required=False),
            **_select(ctx),
            **_order_by(ctx),
            **_limit(ctx),
            **_SKIP,
        },
        plan=_plan_query,
        available=_always,
    ),
    "count": Kind(
        fields=("filterable",),
        properties=lambda ctx: _where(ctx, required=False),
        plan=_plan_where("count", required=False),
        available=_always,
    ),
    "summarize": Kind(
        fields=("readable", "filterable"),
        properties=lambda ctx: {**_where(ctx, required=False), **_summary(ctx)},
        plan=_plan_summarize,
        available=_always,
    ),
    "insert": Kind(
        fields=("insertable",),
        properties=lambda ctx: _records(ctx, update=False, group="insertable"),
        required=("records",),
        plan=_plan_records("insert", update=False, group="insertable"),
        available=_needs("insertable", "it may not insert records into this table"),
    ),
    "upsert": Kind(
        fields=("upsertable",),
        properties=lambda ctx: _upsert_records(ctx, "upsertable"),
        required=("records", "merge_on"),
        plan=_plan_upsert("upsert", group="upsertable"),
        available=_upsert_available("upsertable"),
    ),
    "preview_insert": Kind(
        fields=("insertable",),
        properties=lambda ctx: _records(ctx, update=False, group="insertable"),
        required=("records",),
        plan=_plan_records("preview_insert", update=False, group="insertable"),
        available=_needs("insertable", "it may not insert records into this table"),
    ),
    "preview_upsert": Kind(
        fields=("upsert_previewable",),
        properties=lambda ctx: _upsert_records(ctx, "upsert_previewable"),
        required=("records", "merge_on"),
        plan=_plan_upsert("preview_upsert", group="upsert_previewable"),
        available=_upsert_available("upsert_previewable"),
    ),
    "update": Kind(
        fields=("updatable",),
        properties=lambda ctx: _records(ctx, update=True, group="updatable"),
        required=("records",),
        plan=_plan_records("update", update=True, group="updatable"),
        available=_needs("updatable", "it may not change any field of this table"),
    ),
    "preview_update": Kind(
        fields=("previewable",),
        properties=lambda ctx: _records(ctx, update=True, group="previewable"),
        required=("records",),
        plan=_plan_records("preview_update", update=True, group="previewable"),
        available=_needs("previewable", "it may not both read and change any field of this table"),
    ),
    "delete": Kind(
        fields=("filterable",),
        properties=_delete_where,
        required=("where",),
        plan=_plan_where("delete", required=True, capped=True),
        available=lambda allowed, formula: (
            None
            if allowed.can_delete and allowed.filterable
            else "it may not delete records from this table, or filter on any field"
        ),
    ),
    "preview_delete": Kind(
        fields=("readable", "filterable"),
        properties=lambda ctx: {**_where(ctx, required=True), **_select(ctx), **_limit(ctx)},
        required=("where",),
        plan=_plan_preview_delete,
        available=_needs("filterable", "it may not filter on any field of this table"),
    ),
    "run_report": Kind(
        fields=(),
        properties=lambda ctx: {
            **_report(ctx.allowed.reports, ctx),
            **_limit(ctx),
            **_SKIP,
        },
        required=("report",),
        plan=_plan_report,
        available=_needs("reports", "it may not run any table report on this table"),
        scoped=False,
    ),
    "run_summary_report": Kind(
        fields=(),
        properties=lambda ctx: {
            **_report(ctx.allowed.summary_reports, ctx),
            **_limit(ctx, "rows"),
        },
        required=("report",),
        plan=_plan_summary_report,
        available=_needs("summary_reports", "it may not run any summary report on this table"),
        scoped=False,
    ),
    "run_formula": Kind(
        fields=(),
        properties=lambda ctx: _record_id(
            "The record the formula reads. Needed if the formula uses fields."
        ),
        plan=_plan_formula,
        available=lambda allowed, formula: (
            "the client's policy doesn't allow running formulas, as one can read any table"
            if not allowed.can_run_formula
            else None
            if formula
            else "run_formula needs formula, the text your code chooses"
        ),
    ),
    "download_file": Kind(
        fields=("downloadable",),
        properties=lambda ctx: {
            **_record_id("The record that holds the file."),
            **_file_field(ctx.allowed.downloadable, ctx),
            **_version("The version to download, starting at 1. Defaults to the latest."),
        },
        required=("record_id", "field"),
        plan=_plan_download,
        available=_needs("downloadable", "it may not download from any file field of this table"),
    ),
    "delete_file_version": Kind(
        fields=("file_deletable",),
        properties=lambda ctx: {
            **_record_id("The record that holds the file."),
            **_file_field(ctx.allowed.file_deletable, ctx),
            **_version("The version to delete, starting at 1."),
        },
        required=("record_id", "field", "version"),
        plan=_plan_delete_file,
        available=_needs("file_deletable", "it may not delete files from this table"),
    ),
}


@dataclass(frozen=True, slots=True)
class OperationSpec:
    """One operation's schema and the checks that match it, for one table."""

    name: TableOperationName
    kind: Kind
    context: Context
    schema: dict[str, Any]

    def normalize(self, data: Any) -> dict[str, Any]:
        """The arguments in the spelling the schema lists. See `normalize_arguments()`."""
        if not isinstance(data, Mapping):
            raise InvalidQueryError("The arguments must be an object.")
        return normalize_arguments(cast(Mapping[str, Any], data), self.schema["properties"])

    def plan(self, data: Any, scope: WhereExpression | None) -> Call:
        """Check a model's arguments, and return the call to make. Nothing is sent."""
        if not isinstance(data, Mapping):
            raise InvalidQueryError("The arguments must be an object.")
        arguments = self.normalize(data)
        _check_names(arguments, list(self.schema["properties"]), self.kind.required)
        return self.kind.plan(self.context, arguments, scope)


def resolve_descriptions(
    descriptions: Mapping[FieldRef, str] | None, offered: Sequence[Field]
) -> dict[int, str]:
    """Key descriptions by field ID, refusing one that isn't for a field the operation uses."""
    if descriptions is None:
        return {}
    if not isinstance(descriptions, Mapping):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise InvalidQueryError("descriptions takes a dictionary of {label or ID: text}.")
    index = FieldIndex(offered)
    found: dict[int, str] = {}
    for key, text in descriptions.items():
        if not isinstance(text, str) or not text.strip():  # pyright: ignore[reportUnnecessaryIsInstance]
            raise InvalidQueryError("Each description must be text that isn't empty.")
        try:
            item = index.resolve(key)
        except UnknownFieldError:
            raise UnknownFieldError(
                f"descriptions has {key!r}, which isn't one of this operation's fields, or this "
                "client can't see it."
            ) from None
        found[item.id] = text.strip()
    return found


def allowed_for(
    fields: Sequence[Field],
    reports: Sequence[ReportInfo],
    *,
    table_id: str,
    key_field_id: int | None,
    policy: BoundPolicy | None,
    wanted: Sequence[FieldRef] | None,
    wanted_reports: Sequence[str] | None,
) -> Allowed:
    """Work out what an operation may use, from the client's policy and the tool's own fields.

    Every list comes from `BoundPolicy.offers()`, which asks the policy's one evaluator about each
    field and verb, so a field is offered exactly when a request with it would be allowed.
    """
    if wanted is not None:
        if isinstance(wanted, str):
            raise InvalidQueryError("fields takes a list of labels or IDs, not a single string.")
        index = FieldIndex(fields)
        ids = {index.resolve(ref).id for ref in wanted}
        if not ids:
            raise InvalidQueryError("fields can't be empty.")
        # An address is written through its parts, so naming it brings them along.
        ids |= {part for item in fields if item.id in ids for part in item.address_parts.values()}
        fields = [item for item in fields if item.id in ids]
    offered = _offered_reports(reports, wanted_reports)
    runnable = [item for item in offered if not item.incomplete]
    # Writing a user by email would confirm whether an address is a user's, so only where emails
    # are shown.
    users = policy is None or policy._emails_shown(table_id)  # pyright: ignore[reportPrivateUsage]
    writable = {item.id for item in writable_fields(fields, users=users)}
    if policy is None:
        readable = tuple(fields)
        result = Allowed(
            readable=readable,
            filterable=readable,
            sortable=readable,
            insertable=tuple(item for item in fields if item.id in writable),
            updatable=tuple(item for item in fields if item.id in writable),
            downloadable=tuple(item for item in fields if item.type == "file"),
            file_deletable=tuple(item for item in fields if item.type == "file"),
            can_delete=True,
            reports=tuple(runnable),
        )
    else:
        found = policy._offers_for(  # pyright: ignore[reportPrivateUsage]
            table_id,
            [(item, item.type) for item in fields],
            lambda item: item.id,
            runnable,
            lambda item: (item.id, "table" if item.type == "table" else "summary"),
        )
        result = Allowed(
            readable=found.readable,
            filterable=found.filterable,
            sortable=found.sortable,
            insertable=tuple(item for item in found.insertable if item.id in writable),
            updatable=tuple(item for item in found.updatable if item.id in writable),
            downloadable=found.downloadable,
            file_deletable=found.file_deletable,
            can_delete=found.can_delete,
            reports=found.reports,
            max_records=found.max_paging_depth,
            can_run_formula=policy.decide(
                ReadRequest(action="formula", table_id=table_id, method="POST", path="/formula/run")
            ).allowed,
        )
    insertable = result.insertable
    if key_field_id not in (None, RECORD_ID_FIELD):
        insertable = ()  # insert() refuses a table whose key field isn't Record ID#.
    shown = {item.id for item in result.readable}
    # An upsert sets fields on new records and changes them on others. Unlike insert(), it works
    # whatever the key field is, as it names the field it matches on.
    changeable = {item.id for item in result.updatable}
    upsertable = tuple(item for item in result.insertable if item.id in changeable)
    whole = _Addresses(fields)
    return Allowed(
        readable=result.readable,
        filterable=result.filterable,
        sortable=result.sortable,
        insertable=whole(insertable),
        updatable=whole(result.updatable),
        previewable=whole(tuple(item for item in result.updatable if item.id in shown)),
        upsertable=whole(upsertable),
        upsert_previewable=whole(tuple(item for item in upsertable if item.id in shown)),
        address_parts=whole.parts,
        downloadable=result.downloadable,
        file_deletable=result.file_deletable,
        can_delete=result.can_delete,
        reports=tuple(item for item in result.reports if item.type == "table"),
        summary_reports=tuple(item for item in result.reports if item.type in ("summary", "chart")),
        max_records=result.max_records,
        can_run_formula=result.can_run_formula,
    )


def _offered_reports(
    reports: Sequence[ReportInfo], wanted: Sequence[str] | None
) -> list[ReportInfo]:
    if wanted is None:
        return list(reports)
    by_id = {item.id: item for item in reports}
    missing = [ref for ref in wanted if ref not in by_id]
    if missing:
        raise UnknownReportError(
            f"This table has no report with ID {missing[0]!r}, or this client can't see it. Use "
            "report IDs, as names can repeat."
        )
    return [by_id[ref] for ref in wanted]


def writable_fields(fields: Sequence[Field], *, users: bool = True) -> list[Field]:
    """Fields a tool can write from JSON: writable, and of a type JSON can carry. Without
    `users`, user fields are left out."""
    return [
        item for item in fields if item.tool_writable and (users or item.type not in _USER_TYPES)
    ]


def offered_to_tools(
    fields: Sequence[ToolField], allowed: Collection[int], *, users: bool
) -> tuple[ToolField, ...]:
    """Those of a table's `ToolField`s a tool may set, where a policy allows these IDs, as
    `allowed_for()` works them out from the fields themselves."""
    chosen = [
        item
        for item in fields
        if item.id in allowed and item.type != "address" and (users or item.type not in _USER_TYPES)
    ]
    return _Addresses(fields)(chosen)


def user_emails(rows: Sequence[Mapping[str, Any]], fields: Sequence[Field]) -> list[str]:
    """The email addresses rows write to user fields, each once, in order."""
    labels = {item.label for item in fields if item.type in _USER_TYPES}
    found: dict[str, str] = {}
    for row in rows:
        for label, value in row.items():
            if label not in labels or value is None:
                continue
            for email in cast(list[str], value) if isinstance(value, list) else [value]:
                found.setdefault(email.casefold(), email)
    return list(found.values())


def unavailable(name: TableOperationName, allowed: Allowed, formula: str | None) -> str | None:
    """Why the operation can't run with these limits, or None if it can."""
    return _KINDS[name].available(allowed, formula)


PREVIEWED: dict[TableOperationName, ConfirmationKind] = {
    "insert": "insert",
    "update": "update",
    "upsert": "upsert",
    "delete": "delete",
}
"""The writes `require_preview` can hold to their preview, and the confirmation each needs."""


def make_spec(
    name: TableOperationName,
    allowed: Allowed,
    *,
    descriptions: Mapping[FieldRef, str] | None,
    report_descriptions: Mapping[str, str],
    max_records: int | None,
    max_rows: int,
    formula: str | None,
    scope: WhereExpression | None = None,
    scope_text: str = "",
    scope_labels: frozenset[str] = frozenset(),
    require_preview: bool = False,
    max_default_fields: int | None = None,
) -> OperationSpec:
    kind = _KINDS[name]
    if require_preview and name not in PREVIEWED:
        raise ConfigurationError("require_preview is only for insert, update, upsert and delete.")
    if max_default_fields is not None:
        if name != "query":
            raise ConfigurationError("max_default_fields is only for query.")
        if type(max_default_fields) is not int or max_default_fields < 1:
            raise ConfigurationError("max_default_fields must be a positive whole number.")
    if formula is not None and name != "run_formula":
        raise ConfigurationError("formula is only for run_formula.")
    if formula is not None and (not isinstance(formula, str) or not formula.strip()):  # pyright: ignore[reportUnnecessaryIsInstance]
        raise ConfigurationError("formula must be the formula's text.")
    default = DEFAULT_MAX_SUMMARY_RECORDS if name == "summarize" else DEFAULT_MAX_RECORDS
    limit = _whole(
        default if max_records is None else max_records, "max_records_per_call", minimum=1
    )
    if allowed.max_records is not None and name != "summarize":
        limit = min(limit, allowed.max_records)
    _whole(max_rows, "max_records_per_write", minimum=1)
    offered = {item.id: item for group in kind.fields for item in getattr(allowed, group)}
    context = Context(
        allowed=allowed,
        descriptions=resolve_descriptions(descriptions, list(offered.values())),
        report_descriptions=report_descriptions,
        limit=limit,
        max_rows=max_rows,
        formula=formula,
        scope=scope,
        scope_text=scope_text,
        scope_labels=scope_labels,
        require_preview=require_preview,
        max_default_fields=max_default_fields,
    )
    properties, required = kind.properties(context), kind.required
    if require_preview:
        properties = {**properties, "confirmation": _confirmation_schema(name)}
        required = (*required, "confirmation")
    schema = _object(properties, required)
    return OperationSpec(name, kind, context, schema)


def _confirmation_schema(name: str) -> dict[str, Any]:
    return {
        "type": "string",
        "description": (
            f"The confirmation from preview_{name}, called with exactly these arguments, after the "
            "person approved what it showed. It lasts 15 minutes."
        ),
    }


_SCOPE_WORDS = {
    "EX": "is",
    "XEX": "is not",
    "LT": "is less than",
    "LTE": "is at most",
    "GT": "is more than",
    "GTE": "is at least",
    "BF": "is before",
    "OBF": "is on or before",
    "AF": "is after",
    "OAF": "is on or after",
    "CT": "contains",
    "XCT": "doesn't contain",
    "SW": "starts with",
    "XSW": "doesn't start with",
    "HAS": "has",
    "XHAS": "doesn't have",
    "TV": "is",
    "XTV": "is not",
}


def describe_scope(scope: WhereExpression, index: FieldIndex) -> str:
    """A scope in words a model reads, such as `Billable is true and Team is "Platform"`."""
    if isinstance(scope, Group):
        joiner = " and " if scope.joiner == "AND" else " or "
        return joiner.join(
            f"({describe_scope(part, index)})"
            if isinstance(part, Group)
            else describe_scope(part, index)
            for part in scope.parts
        )
    if not isinstance(scope, Condition):
        raise InvalidQueryError("scope must be a condition built with F.")
    label = index.resolve(scope.field).label
    words = _SCOPE_WORDS.get(scope.operator, scope.operator)
    value = scope.original
    if value is NO_VALUE:
        shown = json.dumps(scope.value)
    elif value is None:
        return f"{label} {'is empty' if scope.operator in ('EX', 'TV') else 'is not empty'}"
    elif isinstance(value, bool):
        shown = "true" if value else "false"
    elif isinstance(value, int | float | Decimal):
        shown = str(value)
    else:
        shown = json.dumps(value if isinstance(value, str) else str(value), ensure_ascii=False)
    return f"{label} {words} {shown}"


CREATES = frozenset({"insert", "upsert", "preview_insert", "preview_upsert"})
"""Operations that create records, or preview creating them, which fill a scope's fields in."""
UPSERTS = frozenset({"upsert", "preview_upsert"})


def check_scope(
    name: TableOperationName, scope: WhereExpression, index: FieldIndex, allowed: Allowed
) -> frozenset[str]:
    """Check a scope when an operation is made, and return the labels of its fields."""
    if not is_scoped(name):
        raise ConfigurationError(f"{name} runs with its own filter, so it can't take a scope.")
    labels = frozenset(index.resolve(item.field).label for item in _scope_conditions(scope))
    if name in CREATES:
        if _scope_values(scope, index) is None:
            raise ConfigurationError(
                f"{name} fills the scope's fields into each new record, so its scope must be "
                "only == conditions joined with &."
            )
        upserts = name in UPSERTS
        settable = allowed.upsertable if upserts else allowed.insertable
        missing = sorted(labels - {item.label for item in settable})
        if missing:
            allows = "allow.insert() and allow.update()" if upserts else "allow.insert()"
            raise ConfigurationError(
                f"{name} fills in {', '.join(missing)} from the scope, but the client's policy "
                f"doesn't let it set them. Allow them with {allows}."
            )
        if upserts and not any(item.unique and item.label not in labels for item in settable):
            raise ConfigurationError(
                f"{name} matches rows on a unique field, and the scope fixes every one it may "
                "set, so every row would match the same record."
            )
    return labels


def is_scoped(name: TableOperationName) -> bool:
    """Whether the operation can be limited to a scope."""
    return _KINDS[name].scoped


def operation_names() -> tuple[str, ...]:
    return get_args(TableOperationName)


def copy_schema(schema: dict[str, Any]) -> dict[str, Any]:
    return json.loads(json.dumps(schema))


def refused_operation(
    name: TableOperationName, reason: str, *, limited: bool, table: NamedItem | None = None
) -> QuickbaseError:
    """The error for an operation that can't run at all: the policy's refusal when there is one."""
    if not limited or (name == "run_formula" and "policy" not in reason):
        return ConfigurationError(f"This client can't offer {name}: {reason}.")
    verb = {
        "insert": "insert",
        "update": "update",
        "upsert": "update",
        "preview_insert": "insert",
        "preview_update": "update",
        "preview_upsert": "update",
        "delete": "delete",
        "delete_file_version": "delete_file",
        "download_file": "download",
        "run_report": "report",
        "run_summary_report": "report",
        "run_formula": "run_formula",
    }.get(name, "read")
    return PolicyRefusedError(
        PolicyDecision(
            allowed=False,
            verb=verb,  # pyright: ignore[reportArgumentType]
            reason=f"This client can't offer {name}: {reason}",
            table=table,
        )
    )


def _scope_conditions(scope: WhereExpression) -> list[Condition]:
    if isinstance(scope, Condition):
        return [scope]
    if isinstance(scope, Group):
        return [item for part in scope.parts for item in _scope_conditions(part)]
    raise InvalidQueryError("scope must be a condition built with F.")


def _scope_values(scope: WhereExpression, index: FieldIndex) -> dict[int, Any] | None:
    """What a new record must hold to match the scope, or None if the scope isn't only `==`
    conditions joined with `&`, which a record can't be made to match by filling in fields."""
    if isinstance(scope, Group) and scope.joiner != "AND":
        return None
    values: dict[int, Any] = {}
    for item in _scope_conditions(scope):
        if item.operator != "EX" or item.original is NO_VALUE:
            return None
        field_id = index.resolve(item.field).id
        if field_id in values and values[field_id] != item.original:
            return None
        values[field_id] = item.original
    return values


def scope_rows(call: Call, scope: WhereExpression, index: FieldIndex) -> Call:
    """Keep a write inside its scope: refuse rows that set a field the scope uses, as that could
    move a record out of it, and fill those fields into new records from an `==` scope."""
    fixed = {index.resolve(item.field).id for item in _scope_conditions(scope)}
    rows: list[dict[str | int, Any]] = call.arguments["rows"]
    for position, row in enumerate(rows):
        for key in row:
            if key != _RECORD_ID_LABEL and index.resolve(key).id in fixed:
                raise InvalidQueryError(
                    f"records[{position}] sets {key!r}, which this tool's scope fixes, so it can't "
                    "be written. Leave it out."
                )
    if call.method not in CREATES:
        return call
    values = _scope_values(scope, index)
    if values is None:
        raise InvalidQueryError(
            "This tool is limited to a scope that a new record can't be made to match, so it "
            "can't insert records."
        )
    filled = [{**row, **values} for row in rows]
    return Call(method=call.method, arguments={**call.arguments, "rows": filled})
