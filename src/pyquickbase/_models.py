"""Typed views of Quickbase metadata and records. No network access."""

import base64
import difflib
import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from dataclasses import fields as dataclass_fields
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import TYPE_CHECKING, Any, Literal, TypeVar, cast
from urllib.parse import unquote

from ._field_settings import FIELD_SETTINGS, setting_values
from .errors import (
    InvalidResponseError,
    UnknownFieldError,
    UnknownReportError,
    UnsupportedReportError,
)

if TYPE_CHECKING:
    import pandas
    import polars

    from ._tabular import FileLike

RECORD_ID_FIELD = 3
_BUILT_IN_FIELDS = 5
# The field types a tool writes from JSON: those confirmed writable, with a file sent as text, and
# a user as an email address. Unconfirmed types are read-only.
_JSON_WRITE_TYPES = frozenset(
    {
        "user",
        "multiuser",
        "text",
        "text-multiple-choice",
        "text-multi-line",
        "rich-text",
        "numeric",
        "currency",
        "rating",
        "percent",
        "multitext",
        "email",
        "url",
        "duration",
        "date",
        "timestamp",
        "timeofday",
        "checkbox",
        "phone",
        "file",
        "predecessor",
    }
)
_DISPOSITION_NAME = re.compile(r"filename\*=utf-8''([^;]+)", re.IGNORECASE)


T = TypeVar("T")
D = TypeVar("D")


def extend(base: Any, cls: Callable[..., D], **extra: Any) -> D:
    """Make a subclass of a dataclass from one of its base class's instances, with more fields."""
    return cls(**{item.name: getattr(base, item.name) for item in dataclass_fields(base)}, **extra)


def parse(parser: Callable[[Any], T], payload: Any, what: str) -> T:
    """Run a parser, reporting a response of the wrong shape as a Quickbase-level error."""
    try:
        return parser(payload)
    except (KeyError, TypeError, AttributeError, ValueError) as exc:
        raise InvalidResponseError(f"Quickbase returned an unexpected {what} response.") from exc


@dataclass(frozen=True, slots=True, kw_only=True)
class AppInfo:
    """An app's metadata.

    Attributes:
        id: The app's ID.
        name: The app's name.
        description: The app's description, which may be empty.
        time_zone: The app's time zone, such as `(UTC) Coordinated Universal Time`, if reported.
        date_format: How the app writes dates, such as `MM-DD-YYYY`, if reported.
        variables: The app's variables, as `{name: value}`, or None if they weren't reported, as
            for a role that can't edit the app's structure. `repr` leaves them out, as apps often
            keep keys in them.
        raw: Everything Quickbase returned, for anything not listed here.
    """

    id: str
    name: str
    description: str
    time_zone: str | None
    date_format: str | None
    variables: Mapping[str, str] | None = field(default=None, repr=False)
    raw: Mapping[str, Any] = field(repr=False, compare=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class Role:
    """A role in an app.

    Attributes:
        id: The role's ID.
        name: The role's name.
        access: Quickbase's name for its level, such as `Basic Access`.
        raw: Everything Quickbase returned, for anything not listed here.
    """

    id: int
    name: str
    access: str
    raw: Mapping[str, Any] = field(repr=False, compare=False)


def role_from_api(data: Mapping[str, Any]) -> Role:
    access: Mapping[str, Any] = data.get("access") or {}
    return Role(
        id=data["id"],
        name=data["name"],
        access=access.get("type") or "",
        raw=data,
    )


def app_info_from_api(data: Mapping[str, Any]) -> AppInfo:
    variables: list[Mapping[str, Any]] | None = data.get("variables")
    return AppInfo(
        id=data["id"],
        name=data["name"],
        description=data.get("description") or "",
        time_zone=data.get("timeZone"),
        date_format=data.get("dateFormat"),
        variables=None
        if variables is None
        else {item["name"]: item.get("value") or "" for item in variables},
        raw=data,
    )


@dataclass(frozen=True, slots=True)
class ValueChange:
    """A value before and after a change, with something that isn't there as None.

    `repr` hides both values, because they may be sensitive and reprs end up in logs.

    Attributes:
        before: The value now. A file field shows the file's name, never its contents.
        after: What the change would set. A file field shows the file's name here too.
    """

    before: Any = field(repr=False)
    after: Any = field(repr=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class AppListing:
    """An app the token can reach, from `client.apps()`.

    Attributes:
        id: The app's ID.
        name: The app's name.
        ancestor_id: The app it was copied from, if any.
        oldest_ancestor_id: The first app in the chain of copies, if any.
        url: A link to the app in Quickbase.
    """

    id: str
    name: str
    ancestor_id: str | None
    oldest_ancestor_id: str | None
    url: str


@dataclass(frozen=True, slots=True, kw_only=True)
class UserAccount:
    """A Quickbase user, from `client.current_user()` or `client.find_user()`.

    Attributes:
        id: The user's ID, which role changes use.
        email: The user's email address.
        first_name: The user's first name.
        last_name: The user's last name.
        screen_name: The user's screen name, if they set one.
    """

    id: str
    email: str | None
    first_name: str | None
    last_name: str | None
    screen_name: str | None


@dataclass(frozen=True, slots=True, kw_only=True)
class AppMember:
    """A user or group with a role in an app, from `app.members()`.

    Attributes:
        id: Their ID, the same one role changes use.
        kind: `user` or `group`.
        name: Their name.
        first_name: A user's first name.
        last_name: A user's last name.
        last_accessed_at: When they last used the app, or None if Quickbase doesn't say.
        roles: The roles they hold in the app.
    """

    id: str
    kind: Literal["user", "group"]
    name: str
    first_name: str | None
    last_name: str | None
    last_accessed_at: datetime | None
    roles: tuple[Role, ...]


@dataclass(frozen=True, slots=True, kw_only=True)
class MemberRole:
    """One role a user holds in an app, from `app.member_roles()`.

    Attributes:
        role: The role.
        assigned_through: How they got it: `user` directly, or through a `group` or
            `domainGroup`. None when groups weren't asked about.
    """

    role: Role
    assigned_through: str | None


@dataclass(frozen=True, slots=True, kw_only=True)
class CodePageInfo:
    """A page in an app, from `app.code_pages()`.

    Attributes:
        id: The page's ID.
        name: The page's name.
        type: What Quickbase calls it: `Text` for a code page, and `Home Page` for a home page,
            which can't be read or written this way.
    """

    id: int
    name: str
    type: str


@dataclass(frozen=True, slots=True, kw_only=True, repr=False)
class CodePageContent:
    """A code page's text. Its `repr` shows only the name, length, and hash.

    Attributes:
        id: The page's ID, if it was given by ID or just written.
        name: The page's name, if it was given by name.
        text: The page's text. Quickbase returns line endings as LF, however they were written.
        sha256: The hash of `text`, for comparing versions.
    """

    id: int | None
    name: str | None
    text: str
    sha256: str

    def __repr__(self) -> str:
        return (
            f"CodePageContent(name={self.name!r}, length={len(self.text)}, sha256={self.sha256!r})"
        )


@dataclass(frozen=True, slots=True, kw_only=True)
class CodePagePreview:
    """What writing a code page would do, without doing it. Its `repr` leaves out the diff.

    Attributes:
        code_page: The page, as it was named.
        current: The page as it is now, or None for a page that doesn't exist yet.
        proposed_sha256: The hash of the proposed text, with line endings as LF.
        diff: A unified diff, from the current text to the proposed text.
        unchanged: Whether the page already has exactly this text.
        confirmation: From a `preview_code_page_change` operation, what its
            `apply_code_page_change` operation needs. Empty otherwise.
    """

    code_page: str | int
    current: CodePageContent | None
    proposed_sha256: str
    diff: str = field(repr=False)
    unchanged: bool
    confirmation: str = field(default="", repr=False)


@dataclass(frozen=True, slots=True, kw_only=True)
class CodePageWriteResult:
    """What writing a code page did.

    Attributes:
        content: The page as it now is. Its `id` is always set.
        previous: What was there before, or None if the page is new. Quickbase keeps no history
            of a page, so this is the only copy if you want to put it back.
        created: Whether the write made a new page.
    """

    content: CodePageContent
    previous: CodePageContent | None
    created: bool


@dataclass(frozen=True, slots=True)
class RoleAssignment:
    """A user or group holding a role, for `app.create_role_assignments()` and
    `app.delete_role_assignments()`.

    Args:
        member_id: The user's or group's ID, from `app.members()` or `client.find_user()`.
        role_id: The role's ID, from `app.roles()`.
        kind: `user` or `group`.
    """

    member_id: str
    role_id: int
    kind: Literal["user", "group"] = "user"


@dataclass(frozen=True, slots=True)
class RoleAssignmentUpdate:
    """Moving a user or group from one role to another, for `app.update_role_assignments()`.

    Args:
        member_id: The user's or group's ID.
        from_role_id: The role they have now.
        to_role_id: The role they should have.
        kind: `user` or `group`.
    """

    member_id: str
    from_role_id: int
    to_role_id: int
    kind: Literal["user", "group"] = "user"


@dataclass(frozen=True, slots=True, kw_only=True)
class RoleAssignmentFailure:
    """A role change Quickbase refused.

    Attributes:
        change: The change that was refused.
        error: Quickbase's reason, such as `Trustee already has this role`.
    """

    change: RoleAssignment | RoleAssignmentUpdate
    error: str


@dataclass(frozen=True, slots=True, kw_only=True)
class RoleAssignmentResult:
    """What a batch of role changes did.

    Attributes:
        changed: The changes Quickbase made.
        failed: The ones it refused. If there are any, `WriteError` raises with this as `result`.
    """

    changed: tuple[RoleAssignment | RoleAssignmentUpdate, ...] = ()
    failed: tuple[RoleAssignmentFailure, ...] = ()


def _trustee(item: Mapping[str, Any]) -> RoleAssignment | RoleAssignmentUpdate:
    if "oldRoleId" in item:
        return RoleAssignmentUpdate(
            item["id"], item["oldRoleId"], item["roleId"], item.get("type", "user")
        )
    return RoleAssignment(item["id"], item["roleId"], item.get("type", "user"))


def role_change_result_from_api(data: Mapping[str, Any]) -> RoleAssignmentResult:
    return RoleAssignmentResult(
        changed=tuple(_trustee(item) for item in data.get("success") or ()),
        failed=tuple(
            RoleAssignmentFailure(change=_trustee(item["trustee"]), error=item["error"])
            for item in data.get("failure") or ()
        ),
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class TableInfo:
    """A table's metadata.

    Attributes:
        id: The table's ID.
        name: The table's name.
        description: The table's description, which may be empty.
        key_field_id: The ID of the table's key field, which is 3, `Record ID#`, unless someone
            changed it in the Quickbase interface. None if Quickbase left it out.
        raw: Everything Quickbase returned, for anything not listed here.
    """

    id: str
    name: str
    description: str
    key_field_id: int | None
    raw: Mapping[str, Any] = field(repr=False, compare=False)


def table_info_from_api(data: Mapping[str, Any]) -> TableInfo:
    return TableInfo(
        id=data["id"],
        name=data["name"],
        description=data.get("description") or "",
        key_field_id=data.get("keyFieldId"),
        raw=data,
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class Field:
    """A field's metadata.

    Attributes:
        id: The field's ID.
        label: The field's label.
        type: Quickbase's name for the field's type, such as `text` or `numeric`.
        mode: `formula`, `lookup`, `summary`, or None for a plain field.
        required: Whether the field must have a value.
        unique: Whether values must be different on every record.
        appears_by_default: Whether a query returns the field when `select` is left out.
        choices: The options of a multiple-choice field, or empty for other fields.
        allow_new_choices: Quickbase's `allowNewChoices` setting, or False if it isn't reported.
        formula: The formula's text, or None if the field doesn't have one.
        help_text: The help Quickbase shows beside the field on forms, which may be empty.
        decimal_places: Only how a number is displayed: Quickbase still stores `1.5` in a field set
            to 0 places.
        is_foreign_key: Whether the field links to a parent table's record.
        lookup_reference_field_id: For a lookup, the foreign key field on this table.
        lookup_target_field_id: For a lookup, the field it reads on the parent.
        summary_reference_field_id: For a summary, the foreign key field on the child table.
        summary_target_field_id: For a summary, the field it reads on the child.
        summary_function: For a summary, Quickbase's name for its calculation, such as `SUM`.
        summary_query: For a summary, the filter on which child records it combines, such as
            `{7.EX.true}`, or None for all of them. On a client with a policy it's None unless the
            client can read every field the filter uses on the child table.
        default: The value a new record starts with, as text, or empty for none. On a client with
            a policy, it's empty for a user field, as it would name a person.
        default_today: Whether a new record starts with today's date, for a date field.
        default_current_user: Whether a new record starts with the person who adds it, for a
            user field.
        thousands_separators: Whether a number shows separators, such as 1,000.
        blank_is_zero: Whether calculations treat an empty number as 0.
        totals: Whether reports show the field's total, for a number.
        averages: Whether reports show the field's average, for a number.
        currency_symbol: The symbol a currency shows, such as `$`.
        max_length: The most characters a text field takes, where 0 is no limit.
        lines: How many lines a multi-line text field's box shows on forms.
        append_only: Whether each change adds a dated entry instead of replacing the text.
        link_text: The text a URL field shows instead of its address.
        max_versions: How many versions of a file a file field keeps.
        keep_all_versions: Whether a file field keeps every version, whatever `max_versions` says.
        find_enabled: Whether Quickbase's search looks in the field.
        bold: Whether reports show it in bold.
        no_wrap: Whether reports keep its text on one line.
        address_parts: For an `address` field, the field ID of each part, by `street_1`,
            `street_2`, `city`, `region`, `postal_code`, and `country`. Write an address as a
            mapping of these, and each part goes to its own field.
        address_field_id: For a part of an address, such as its `City`, the address field it
            belongs to.
        raw: Everything Quickbase returned, for anything not listed here.

    A setting is None when Quickbase doesn't report it, which it doesn't for a type it doesn't fit.
    """

    id: int
    label: str
    type: str
    mode: str | None
    required: bool
    unique: bool
    appears_by_default: bool
    choices: tuple[str, ...]
    allow_new_choices: bool
    formula: str | None = None
    help_text: str = ""
    decimal_places: int | None = None
    is_foreign_key: bool = False
    lookup_reference_field_id: int | None = None
    lookup_target_field_id: int | None = None
    summary_reference_field_id: int | None = None
    summary_target_field_id: int | None = None
    summary_function: str | None = None
    summary_query: str | None = None
    default: str = ""
    default_today: bool | None = None
    default_current_user: bool = False
    thousands_separators: bool | None = None
    blank_is_zero: bool | None = None
    totals: bool | None = None
    averages: bool | None = None
    currency_symbol: str | None = None
    max_length: int | None = None
    lines: int | None = None
    append_only: bool | None = None
    link_text: str | None = None
    max_versions: int | None = None
    keep_all_versions: bool | None = None
    find_enabled: bool = False
    bold: bool = False
    no_wrap: bool = False
    address_parts: Mapping[str, int] = field(default_factory=dict[str, int], compare=False)
    address_field_id: int | None = None
    raw: Mapping[str, Any] = field(repr=False, compare=False)

    @property
    def tool_writable(self) -> bool:
        """Whether a tool can set the field from JSON: it isn't built in or calculated, and its type
        is one JSON can carry. A client's policy may still refuse it. An address isn't, as it's
        set through its parts."""
        return self.mode is None and self.id > _BUILT_IN_FIELDS and self.type in _JSON_WRITE_TYPES

    def settings(self) -> dict[str, Any]:
        """The settings that fit the field, by the names `CreateField` and `UpdateField` take.

        Returns:
            Each setting's value, as the attribute of the same name has it, such as
            `{"default": "", "decimal_places": 2}`. One Quickbase doesn't report is None. A formula,
            lookup, or summary has no `default`, as it's calculated.
        """
        return {
            name: getattr(self, name)
            for name, setting in FIELD_SETTINGS.items()
            if (self.mode is None if setting.types is None else self.type in setting.types)
        }


def field_from_api(data: Mapping[str, Any]) -> Field:
    properties: Mapping[str, Any] = data.get("properties") or {}
    return Field(
        id=data["id"],
        label=data["label"],
        type=data["fieldType"],
        mode=data.get("mode") or None,
        required=bool(data.get("required")),
        unique=bool(data.get("unique")),
        appears_by_default=bool(data.get("appearsByDefault")),
        choices=tuple(properties.get("choices") or ()),
        allow_new_choices=bool(properties.get("allowNewChoices")),
        formula=properties.get("formula") or None,
        help_text=data.get("fieldHelp") or "",
        decimal_places=properties.get("decimalPlaces"),
        is_foreign_key=bool(properties.get("foreignKey")),
        lookup_reference_field_id=properties.get("lookupReferenceFieldId"),
        lookup_target_field_id=properties.get("lookupTargetFieldId"),
        summary_reference_field_id=properties.get("summaryReferenceFieldId"),
        summary_target_field_id=properties.get("summaryTargetFieldId"),
        summary_function=properties.get("summaryFunction"),
        summary_query=properties.get("summaryQuery") or None,
        **{
            name: value
            for name, value in setting_values(properties).items()
            if name not in _READ_ABOVE
        },
        find_enabled=bool(data.get("findEnabled")),
        bold=bool(data.get("bold")),
        no_wrap=bool(data.get("noWrap")),
        address_parts=_address_parts(properties.get("compositeFields")),
        address_field_id=properties.get("parentFieldId"),
        raw=data,
    )


# Settings `Field` reads itself, as it did before `FIELD_SETTINGS` had them.
_READ_ABOVE = frozenset({"allow_new_choices", "decimal_places"})

ADDRESS_PARTS: Mapping[str, str] = {
    "street": "street_1",
    "street2": "street_2",
    "city": "city",
    "region": "region",
    "postal": "postal_code",
    "country": "country",
}
"""The name `Field.address_parts` gives each part of an address, by Quickbase's own."""


def _address_parts(composite: Any) -> dict[str, int]:
    if not isinstance(composite, list):
        return {}
    found: dict[str, int] = {}
    for entry in cast(list[Any], composite):
        if isinstance(entry, Mapping):
            part = cast(Mapping[str, Any], entry)
            key, field_id = part.get("key"), part.get("id")
            if isinstance(key, str) and isinstance(field_id, int):
                found[ADDRESS_PARTS.get(key, key)] = field_id
    return found


_USAGE_NOUNS: Mapping[str, str] = {
    "actions": "Quickbase action",
    "app_home_pages": "app home page",
    "custom_emails": "custom email",
    "dashboards": "dashboard",
    "default_reports": "default report",
    "document_templates": "document template",
    "exact_forms": "exact form",
    "fields": "field",
    "forms": "form",
    "notifications": "notification",
    "personal_reports": "personal report",
    "pipelines": "pipeline",
    "relationships": "relationship",
    "reminders": "reminder",
    "reports": "report",
    "roles": "role",
    "table_imports": "saved import",
    "table_rules": "table rule",
    "webhooks": "webhook",
}
_CAMEL_HUMP = re.compile(r"(?<!^)(?=[A-Z])")


def _usage_noun(kind: str, count: int) -> str:
    """A kind of use in words, such as `report` or `reports`, including a kind added later."""
    noun = _USAGE_NOUNS.get(kind) or kind.replace("_", " ").removesuffix("s")
    return noun if count == 1 else f"{noun}s"


@dataclass(frozen=True, slots=True, kw_only=True)
class FieldAccess:
    """What one role may do with one field, from `Table.field_access()`.

    It's the field's own setting. A role that can't open the table can't use the field either,
    whatever this says, and Quickbase has no API for a role's access to tables.

    Attributes:
        field_id: The field's ID.
        label: The field's label.
        role_id: The role's ID.
        role: The role's name.
        access: Quickbase's word for it: `Modify`, `View`, or `None` for no access.
    """

    field_id: int
    label: str
    role_id: int
    role: str
    access: str


def field_access_from_api(rows: Sequence[Mapping[str, Any]]) -> list[FieldAccess] | None:
    """Each role's access to each field, or None if Quickbase left it out, as it does without an
    error for someone who can't edit the app's structure."""
    found: list[FieldAccess] = []
    for row in rows:
        permissions = row.get("permissions")
        if not permissions:
            return None
        found.extend(
            FieldAccess(
                field_id=row["id"],
                label=row["label"],
                role_id=item["roleId"],
                role=item["role"],
                access=item["permissionType"],
            )
            for item in permissions
        )
    return found


@dataclass(frozen=True, slots=True, kw_only=True)
class FieldUsage:
    """Where a field is used in its app, as counted on the field's Usage page in Quickbase.

    Quickbase counts a field in the reports it makes for every table, so most fields have a few
    uses. Counts can take a few seconds to include a change.

    Attributes:
        field_id: The field's ID.
        label: The field's label.
        counts: How many of each kind of thing use it, such as `{"reports": 2, "forms": 1}`,
            leaving out the kinds that don't. A kind Quickbase adds later is included too.
        raw: Everything Quickbase returned, for anything not listed here.
    """

    field_id: int
    label: str
    counts: Mapping[str, int]
    raw: Mapping[str, Any] = field(repr=False, compare=False)

    @property
    def total(self) -> int:
        """How many things use the field in all."""
        return sum(self.counts.values())

    def describe(self) -> str:
        """The uses in words, most first, such as `2 reports and 1 form`, or `nothing`."""
        uses = sorted(self.counts.items(), key=lambda item: -item[1])
        parts = [f"{count} {_usage_noun(kind, count)}" for kind, count in uses]
        if len(parts) < 2:
            return parts[0] if parts else "nothing"
        return f"{', '.join(parts[:-1])} and {parts[-1]}"


def field_usage_from_api(data: Mapping[str, Any]) -> FieldUsage:
    info: Mapping[str, Any] = data["field"]
    usage: Mapping[str, Any] = data["usage"]
    counts = {
        _CAMEL_HUMP.sub("_", key).lower(): int(cast(Mapping[str, Any], value)["count"])
        for key, value in usage.items()
        if isinstance(value, Mapping) and cast(Mapping[str, Any], value).get("count")
    }
    return FieldUsage(field_id=int(info["id"]), label=info["name"], counts=counts, raw=data)


@dataclass(frozen=True, slots=True, kw_only=True)
class Relationship:
    """A parent-child link between two tables.

    `create_relationship()` and `ensure_lookup_field()` take the parent's field to look up, which
    isn't what `lookup_field_ids` holds.

    Attributes:
        id: The relationship's ID.
        parent_table_id: The parent table's ID.
        child_table_id: The child table's ID.
        foreign_key_field_id: The child's field that holds the parent's Record ID#, if reported.
        lookup_field_ids: The lookup fields, which are on the child.
        summary_field_ids: The summary fields, which are on the parent.
        cross_app: Whether Quickbase reports the parent as being in another app.
        raw: Everything Quickbase returned, for anything not listed here.
    """

    id: int
    parent_table_id: str
    child_table_id: str
    foreign_key_field_id: int | None
    lookup_field_ids: tuple[int, ...]
    summary_field_ids: tuple[int, ...] = ()
    cross_app: bool
    raw: Mapping[str, Any] = field(repr=False, compare=False)


def relationship_from_api(data: Mapping[str, Any]) -> Relationship:
    foreign_key: Mapping[str, Any] = data.get("foreignKeyField") or {}
    return Relationship(
        id=data["id"],
        parent_table_id=data["parentTableId"],
        child_table_id=data["childTableId"],
        foreign_key_field_id=foreign_key.get("id"),
        lookup_field_ids=tuple(item["id"] for item in data.get("lookupFields") or ()),
        summary_field_ids=tuple(item["id"] for item in data.get("summaryFields") or ()),
        cross_app=bool(data.get("isCrossApp")),
        raw=data,
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class TableSchema:
    """A table's fields and the relationships in which it's the child, as the client can see them.

    Attributes:
        info: The table's details.
        fields: Its fields.
        relationships: The relationships in which it's the child.
    """

    info: TableInfo
    fields: tuple[Field, ...]
    relationships: tuple[Relationship, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class ReportInfo:
    """A report's metadata.

    Attributes:
        id: The report's ID.
        name: The report's name.
        type: `table`, `summary`, `chart`, or another Quickbase type.
        description: The report's description, which may be empty.
        incomplete: Whether Quickbase can't run the report through the API, as with one that asks
            the user for a value.
        raw: Everything Quickbase returned, for anything not listed here.
    """

    id: str
    name: str
    type: str
    description: str
    incomplete: bool
    raw: Mapping[str, Any] = field(repr=False, compare=False)


def report_info_from_api(data: Mapping[str, Any]) -> ReportInfo:
    return ReportInfo(
        id=data["id"],
        name=data["name"],
        type=data["type"],
        description=data.get("description") or "",
        incomplete=bool(data.get("incomplete")),
        raw=data,
    )


def find_report(reports: Sequence[ReportInfo], ref: str) -> ReportInfo | None:
    """Find a report by ID, then by name. Names can repeat, and guessing could run the wrong one."""
    found = next((item for item in reports if item.id == ref), None)
    if found is not None:
        return found
    matches = [item for item in reports if item.name == ref]
    if len(matches) > 1:
        ids = [item.id for item in matches]
        raise UnknownReportError(f"Several reports are named {ref!r}. Use an ID: {ids}.")
    return matches[0] if matches else None


def unknown_report_message(reports: Sequence[ReportInfo], ref: str) -> str:
    close = difflib.get_close_matches(ref, dict.fromkeys(item.name for item in reports), n=3)
    hint = f" Did you mean {' or '.join(repr(name) for name in close)}?" if close else ""
    return (
        f"This table has no report {ref!r}, or this client can't see it.{hint} Quickbase hides a "
        "report from a role whose access doesn't include a field the report filters or sorts on."
    )


def require_table_report(report: ReportInfo) -> None:
    """Refuse reports whose rows aren't records.

    Other types return the same response shape, but with field IDs that are column positions, so
    a total in the second column would read as Record ID#. Only `type` tells them apart.
    """
    if report.type != "table":
        raise UnsupportedReportError(
            f"Report {report.name!r} is a {report.type} report, and only table reports can be read "
            "as records. Use run_summary() for a summary or chart report."
        )
    if report.incomplete:
        raise UnsupportedReportError(
            f"Quickbase can't run report {report.name!r} through the API because it's incomplete, "
            "as happens when a report asks the user for a value."
        )


class FieldIndex:
    """Find a table's fields by label or ID."""

    def __init__(self, fields: Iterable[Field]) -> None:
        self._by_id = {item.id: item for item in fields}
        self._by_label: dict[str, list[Field]] = {}
        for item in self._by_id.values():
            self._by_label.setdefault(item.label, []).append(item)

    def has_label(self, label: str) -> bool:
        return label in self._by_label

    def resolve(self, ref: str | int) -> Field:
        """Return the field for a label (`str`) or ID (`int`)."""
        if isinstance(ref, str):
            return self._resolve_label(ref)
        found = None if isinstance(ref, bool) else self._by_id.get(ref)
        if found is None:
            raise UnknownFieldError(
                f"This table has no field with ID {ref!r}, or this client can't see it."
            )
        return found

    def _resolve_label(self, label: str) -> Field:
        matches = self._by_label.get(label, [])
        if len(matches) == 1:
            return matches[0]
        if matches:
            ids = sorted(item.id for item in matches)
            raise UnknownFieldError(f"Several fields are labeled {label!r}. Use an ID: {ids}.")
        close = difflib.get_close_matches(label, self._by_label, n=3)
        hint = f" Did you mean {' or '.join(repr(name) for name in close)}?" if close else ""
        raise UnknownFieldError(
            f"This table has no field labeled {label!r}, or this client can't see it.{hint}"
        )


@dataclass(frozen=True, slots=True, kw_only=True, repr=False)
class User:
    """A Quickbase user, as a `user` or `multiuser` field holds one.

    `repr` leaves out the email address, because reprs end up in logs. Pass a `User` as a value to
    write it to a user field, or to compare with one in `F`.

    Attributes:
        id: The user's ID.
        name: The user's name, as Quickbase shows it.
        email: The user's email address, or None if the client's policy leaves it out.
        user_name: The user's Quickbase user name, if Quickbase sent one.
    """

    id: str
    name: str
    email: str | None = None
    user_name: str | None = None

    def __repr__(self) -> str:
        return f"User(id={self.id!r}, name={self.name!r})"


@dataclass(frozen=True, slots=True, kw_only=True)
class FileVersion:
    """One version of a file in a file attachment field.

    Attributes:
        number: The version's number, starting at 1. Numbers aren't reused after a delete.
        file_name: The file's name. Quickbase stores names as sent, such as `../../x`, so don't use
            this as a path without cleaning it.
        uploaded_at: When it was uploaded, or None if Quickbase didn't say.
        creator: Who uploaded it, or None if the client's policy leaves it out.
    """

    number: int
    file_name: str
    uploaded_at: datetime | None
    creator: User | None


@dataclass(frozen=True, slots=True, kw_only=True)
class FileAttachment:
    """A file attachment field's value, which holds each version Quickbase keeps.

    An empty field reads as None, so a `FileAttachment` always has at least one version. Download
    the contents with `table.download_file()`.

    Attributes:
        url: The file's path in Quickbase, relative to the realm.
        versions: Each version Quickbase keeps, oldest first.
    """

    url: str
    versions: tuple[FileVersion, ...]

    @property
    def latest(self) -> FileVersion:
        """The newest version."""
        return max(self.versions, key=lambda version: version.number)


def user_from_api(data: Mapping[str, Any]) -> User:
    return User(
        id=str(data["id"]),
        name=data.get("name") or "",
        email=data.get("email") or None,
        user_name=data.get("userName") or None,
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class AppTrigger:
    """Something in an app that runs when records change or on a schedule, such as a webhook.

    Quickbase lists webhooks, Quickbase actions, email notifications, subscriptions, reminders,
    and automations that records trigger. It leaves out scheduled automations, and doesn't say
    which changes set each one off.

    Attributes:
        type: `webhook`, `qb-action`, `email-notification`, `subscription`, `reminder`, or
            `automation`.
        name: Its name. Quickbase doesn't name automations, so it's None for those.
        active: Whether it's switched on.
        table_id: The table it watches, if Quickbase said.
        url: For an automation, a link to it in Quickbase.
        owner: Who owns it, or None if the client's policy leaves it out.
        raw: Everything Quickbase returned, for anything not listed here.
    """

    type: str
    name: str | None
    active: bool
    table_id: str | None
    url: str | None
    owner: User | None
    raw: Mapping[str, Any] = field(repr=False, compare=False)

    @property
    def runs_on_changes(self) -> bool:
        """Whether a change to records can set it off. Subscriptions and reminders run on a
        schedule instead."""
        return self.type not in _SCHEDULED_EVENTS


_SCHEDULED_EVENTS = frozenset({"subscription", "reminder"})


def app_trigger_from_api(data: Mapping[str, Any]) -> AppTrigger:
    owner = data.get("owner")
    if not isinstance(owner, Mapping) or "id" not in owner:
        owner = None
    return AppTrigger(
        type=data["type"],
        name=data.get("name") or None,
        active=bool(data.get("isActive")),
        table_id=data.get("tableId") or None,
        url=data.get("url") or None,
        owner=None if owner is None else user_from_api(cast(Mapping[str, Any], owner)),
        raw=data,
    )


def _uploaded(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if isinstance(value, str) and value else None
    except ValueError:
        return None


def _creator(value: Any) -> User | None:
    """Who uploaded a version. A version is still readable without one."""
    if isinstance(value, Mapping) and "id" in value:
        return user_from_api(cast(Mapping[str, Any], value))
    return None


def file_from_api(data: Mapping[str, Any]) -> FileAttachment | None:
    versions = tuple(
        FileVersion(
            number=int(item["versionNumber"]),
            file_name=item.get("fileName") or "",
            uploaded_at=_uploaded(item.get("uploaded")),
            creator=_creator(item.get("creator")),
        )
        for item in data.get("versions") or ()
    )
    return FileAttachment(url=data.get("url") or "", versions=versions) if versions else None


def _convert_users(value: Any, field_type: str) -> Any:
    if field_type == "user" and isinstance(value, Mapping):
        return user_from_api(cast(Mapping[str, Any], value))
    if field_type == "multiuser" and isinstance(value, list):
        items = cast(list[Any], value)
        if all(isinstance(item, Mapping) for item in items):
            return [user_from_api(item) for item in items]
    return cast(Any, value)


def _convert(value: Any, field_type: str) -> Any:
    """Turn dates, timestamps, users, and files into Python objects, leaving anything unexpected
    unchanged."""
    if value == "" and field_type in ("date", "timestamp"):
        return None  # how Quickbase returns an empty date
    try:
        if field_type in ("user", "multiuser"):
            return _convert_users(value, field_type)
        if field_type == "file" and isinstance(value, Mapping):
            return file_from_api(cast(Mapping[str, Any], value))
    except (KeyError, TypeError, ValueError):
        return cast(Any, value)
    if isinstance(value, str):
        try:
            if field_type == "date":
                return date.fromisoformat(value)
            if field_type == "timestamp":
                return datetime.fromisoformat(value)
        except ValueError:
            return value
    return value


class Record(Mapping[str | int, Any]):
    """One record. Read values by field label or ID: `record["Status"]` or `record[7]`.

    Iterating yields labels, so `dict(record)` gives `{label: value}`. Date fields are `date`
    objects and timestamp fields are timezone-aware `datetime` objects, or None when empty. A user
    field holds a `User`, a `multiuser` field a list of them, and a file field a `FileAttachment`,
    or None when empty.
    """

    __slots__ = ("_labels", "_values")

    def __init__(self, values: Mapping[int, Any], labels: Mapping[str, int]) -> None:
        self._values = values
        self._labels = labels

    @property
    def id(self) -> int:
        """The Record ID#. Queries always select it, but a report may not include it.

        Raises:
            KeyError: The record came from a report without a Record ID# column.
        """
        try:
            return self._values[RECORD_ID_FIELD]
        except KeyError:
            raise KeyError("This record has no Record ID#, so its report left it out.") from None

    def __getitem__(self, key: str | int) -> Any:
        field_id = self._labels[key] if isinstance(key, str) else key
        return self._values[field_id]

    def __iter__(self) -> Iterator[str | int]:
        return iter(label for label, field_id in self._labels.items() if field_id in self._values)

    def __len__(self) -> int:
        return sum(1 for _ in self)

    def __repr__(self) -> str:
        # Values may be sensitive and reprs end up in logs, so show only the shape.
        return f"Record(id={self._values.get(RECORD_ID_FIELD)!r}, fields={len(self)})"


@dataclass(frozen=True, slots=True, kw_only=True)
class FileDownload:
    """A file downloaded from a file attachment field.

    `repr` leaves out the contents, because they may be sensitive and reprs end up in logs.

    Attributes:
        file_name: The file's name. Quickbase stores names as sent, such as `../../x`, so don't use
            this as a path without cleaning it.
        data: The file's contents.
        content_type: The media type, if reported. It's based on the name rather than the contents,
            so it doesn't tell you what's in the file.
    """

    file_name: str
    data: bytes = field(repr=False)
    content_type: str | None

    def __repr__(self) -> str:
        # File contents may be sensitive and reprs end up in logs, so show only the shape.
        return f"FileDownload({self.file_name!r}, {len(self.data)} bytes)"


def file_download_from_response(response: Any) -> FileDownload:
    """Quickbase sends the contents as base64, whatever `Content-Type` says."""
    found = _DISPOSITION_NAME.search(response.headers["content-disposition"])
    if found is None:
        raise ValueError("No file name in the response.")
    return FileDownload(
        file_name=unquote(found[1]),
        data=base64.b64decode(response.content, validate=True),
        content_type=response.headers.get("content-type"),
    )


@dataclass(frozen=True, slots=True, kw_only=True)
class FormulaResult:
    """The result of `table.run_formula()`.

    Attributes:
        text: Exactly what Quickbase sent, which is always a string.
        type: Quickbase's name for its type, such as `number`, `bool`, or `date`.
    """

    text: str = field(repr=False)
    type: str

    @property
    def value(self) -> Any:
        """The result as a Python value, converted only where that's safe.

        A `bool` becomes `True` or `False`, and a `number` becomes a `Decimal`, or None if either
        is empty. A `null` becomes None. Anything else stays as text, including dates and
        timestamps, because they use the app's display format and have no time zone.
        """
        if self.type == "null":
            return None
        if self.type == "bool" and self.text in ("", "0", "1"):
            return None if not self.text else self.text == "1"
        if self.type == "number":
            try:
                return Decimal(self.text) if self.text else None
            except InvalidOperation:
                return self.text
        return self.text


def formula_result_from_api(data: Mapping[str, Any]) -> FormulaResult:
    return FormulaResult(text=data["result"], type=data["resultType"])


@dataclass(frozen=True, slots=True, kw_only=True)
class RecordPage:
    """One page of query results.

    Attributes:
        records: The `Record` objects on this page.
        total: How many records match, not just the ones on this page.
        skip: How many matching records came before this page.
        columns: The labels of the fields it returned, in order, even when it has no records.
    """

    records: tuple[Record, ...]
    total: int
    skip: int
    columns: tuple[str, ...] = ()

    @property
    def has_more(self) -> bool:
        """Whether more matching records come after this page."""
        return self.next_skip < self.total

    @property
    def next_skip(self) -> int:
        """The `skip` that fetches the following page."""
        return self.skip + len(self.records)

    def to_csv(
        self,
        destination: "FileLike",
        *,
        spreadsheet_safe: bool = True,
        encoding: str = "utf-8-sig",
    ) -> int:
        """Write this page's records to a CSV file, with a header row. See
        `RecordIterator.to_csv()`.

        Args:
            destination: A path, or a file open for writing text.
            spreadsheet_safe: Write text that a spreadsheet would run as a formula with a
                leading `'`.
            encoding: The text encoding for a path.

        Returns:
            How many records were written.
        """
        from ._tabular import write_records

        return write_records(
            self.records,
            self.columns,
            destination,
            "csv",
            spreadsheet_safe=spreadsheet_safe,
            sheet="Records",
            encoding=encoding,
        )

    def to_excel(self, destination: "FileLike", *, sheet: str = "Records") -> int:
        """Write this page's records to an Excel file, with a header row. See
        `RecordIterator.to_excel()`. Needs `pyquickbase[excel]`.

        Args:
            destination: A path, or a file open for writing bytes.
            sheet: The worksheet's name.

        Returns:
            How many records were written.
        """
        from ._tabular import write_records

        return write_records(
            self.records, self.columns, destination, "xlsx", spreadsheet_safe=False, sheet=sheet
        )

    def to_pandas(self) -> "pandas.DataFrame":
        """This page's records as a pandas DataFrame, with a column for each field returned.

        A user field holds the user's email, or their ID if the client's policy hides emails, and
        a file field holds the latest version's file name. Needs `pyquickbase[pandas]`.

        Returns:
            A DataFrame, which has the columns even when the page has no records.
        """
        from ._frames import to_pandas

        return to_pandas(self.records, self.columns)

    def to_polars(self) -> "polars.DataFrame":
        """This page's records as a polars DataFrame. See `to_pandas()`. Needs
        `pyquickbase[polars]`.

        Returns:
            A DataFrame, which has the columns even when the page has no records.
        """
        from ._frames import to_polars

        return to_polars(self.records, self.columns)


@dataclass(frozen=True, slots=True, kw_only=True)
class DeletePreview(RecordPage):
    """What `delete()` would delete: a page of the matching records, and what may run.

    Attributes:
        records: The first records that would be deleted.
        total: How many records would be deleted.
        skip: How many matching records came before this page.
        columns: The labels of the fields it returned, in order.
        triggers: The active webhooks, Quickbase actions, email notifications, and automations on
            the table, which deleting records may set off. Quickbase doesn't say which changes set
            each one off, so some may not run. None if they couldn't be read.
    """

    triggers: tuple[AppTrigger, ...] | None = None


@dataclass(frozen=True, slots=True, kw_only=True)
class DeletePreviewPage(DeletePreview):
    """What a `preview_delete` operation found, with the most its delete may match, so
    `tool_result()` can say when a delete with the same filter would be refused. Private."""

    max_deletable: int
    confirmation: str | None = None
    """For `require_preview`: what the delete needs to run, or None if it would be refused."""


@dataclass(frozen=True, slots=True, kw_only=True)
class FieldsLeftOutPage(RecordPage):
    """What a `query` operation found when it returned only some of the default fields, because
    the table has more than its `max_default_fields`, so `tool_result()` can say so. Private."""

    fields_left_out: int


def require_summary_report(report: ReportInfo) -> None:
    """Refuse reports whose rows are records, or that Quickbase can't run through the API."""
    if report.type not in ("summary", "chart"):
        raise UnsupportedReportError(
            f"Report {report.name!r} is a {report.type} report. Use run() for a table report's "
            "records."
        )
    if report.incomplete:
        raise UnsupportedReportError(
            f"Quickbase can't run report {report.name!r} through the API because it's incomplete, "
            "as happens when a report asks the user for a value."
        )


def summary_rows_from_api(data: Mapping[str, Any]) -> tuple[list[dict[str, Any]], int]:
    """Read a summary or chart report's rows, and how many there are in all.

    Field IDs here are column positions, not fields, so they're only used to match each value to its
    label. Two columns with the same label would lose a value, so that raises an error.
    """
    labels: dict[int, str] = {item["id"]: item["label"] for item in data["fields"]}
    if len(set(labels.values())) != len(labels):
        raise UnsupportedReportError(
            "This report has several columns with the same label, so rows keyed by label would "
            "lose values. Rename them, or use qb.request() for the raw response."
        )
    rows = [{labels[int(key)]: cell["value"] for key, cell in row.items()} for row in data["data"]]
    return rows, data["metadata"]["totalRecords"]


def page_from_api(data: Mapping[str, Any]) -> RecordPage:
    fields = data["fields"]
    labels: dict[str, int] = {item["label"]: item["id"] for item in fields}
    types: dict[int, str] = {item["id"]: item["type"] for item in fields}
    records = tuple(
        Record(
            {
                int(field_id): _convert(cell["value"], types.get(int(field_id), ""))
                for field_id, cell in row.items()
            },
            labels,
        )
        for row in data["data"]
    )
    metadata = data["metadata"]
    return RecordPage(
        records=records,
        total=metadata["totalRecords"],
        skip=metadata["skip"],
        columns=tuple(labels),
    )
