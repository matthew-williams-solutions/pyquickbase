"""A field's settings by name: the Quickbase property each one is, the field types it fits, and how
its value is read and written.

Schema plans take these by name, `Field` reads them back, and a policy passes their properties
through, all from `FIELD_SETTINGS`, so a setting added here reaches all three.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

NUMBER_TYPES = frozenset({"numeric", "currency", "percent"})
CHOICE_TYPES = frozenset({"text-multiple-choice", "multitext"})
LONG_TEXT_TYPES = frozenset({"text-multi-line", "rich-text"})

SettingKind = Literal["flag", "count", "text", "default"]
"""What a setting's value is: true or false, a whole number, text, or a default value."""


def _same(value: Any) -> Any:
    return value


@dataclass(frozen=True, slots=True, kw_only=True)
class FieldSetting:
    """A field setting by the name a plan gives it, and the Quickbase property it sets.

    Attributes:
        property: Quickbase's name for it, inside a field's `properties`.
        types: The field types it fits, or None for every type that isn't a formula.
        what: What it is, for messages, such as `Decimal places`.
        kind: What its value is.
        description: What it does, for a tool's schema.
        minimum: The lowest whole number it takes, for a `count`.
        maximum: The highest, or None for no limit.
        unset: What it reads as when Quickbase doesn't report it.
        to_api: Turns a value as a plan names it into Quickbase's.
        from_api: Turns Quickbase's value, when there is one, into a plan's.
    """

    property: str
    types: frozenset[str] | None
    what: str
    kind: SettingKind
    description: str
    minimum: int = 0
    maximum: int | None = None
    unset: Any = None
    to_api: Callable[[Any], Any] = _same
    from_api: Callable[[Any], Any] = _same


def _flag(property: str, types: frozenset[str] | None, what: str, description: str) -> FieldSetting:
    return FieldSetting(
        property=property,
        types=types,
        what=what,
        kind="flag",
        description=description,
        from_api=bool,
    )


# Each was set and read back live: the first seven on 2026-12-26, and the rest on 2026-12-27. A
# number field starts with blankIsZero on and commaStart 4, and commaStart 0 turns separators off.
# defaultValue "_curuser_" is kept but does nothing: a user field starts with the person adding a
# record through defaultKind current_user. numLines is refused on a `text` field, and allowHTML
# can't be set through the API at all, so neither is offered for it.
FIELD_SETTINGS: dict[str, FieldSetting] = {
    "default": FieldSetting(
        property="defaultValue",
        types=None,
        what="A default value",
        kind="default",
        description="The value a new record starts with. Empty text removes it.",
        unset="",
        from_api=str,
    ),
    "default_today": _flag(
        "defaultToday",
        frozenset({"date"}),
        "Today as the default",
        "Whether a new record starts with today. Date fields.",
    ),
    "default_current_user": FieldSetting(
        property="defaultKind",
        types=frozenset({"user"}),
        what="The current user as the default",
        kind="flag",
        description="Whether it starts with who adds the record. User fields.",
        unset=False,
        to_api=lambda value: "current_user" if value else "none",
        from_api=lambda value: value == "current_user",
    ),
    "allow_new_choices": _flag(
        "allowNewChoices",
        CHOICE_TYPES,
        "Allowing new choices",
        "Whether people may add choices. Choice fields.",
    ),
    "decimal_places": FieldSetting(
        property="decimalPlaces",
        types=NUMBER_TYPES,
        what="Decimal places",
        kind="count",
        description="Decimal places shown. Number fields.",
    ),
    "thousands_separators": FieldSetting(
        property="commaStart",
        types=NUMBER_TYPES,
        what="Thousands separators",
        kind="flag",
        description="Whether numbers show separators, as in 1,000. Number fields.",
        to_api=lambda value: 4 if value else 0,
        from_api=bool,
    ),
    "blank_is_zero": _flag(
        "blankIsZero",
        NUMBER_TYPES,
        "Treating blank as zero",
        "Whether calculations count an empty number as 0. Number fields.",
    ),
    "totals": _flag(
        "doesTotal",
        NUMBER_TYPES,
        "Totals",
        "Whether reports show its total. Number fields.",
    ),
    "averages": _flag(
        "doesAverage",
        NUMBER_TYPES,
        "Averages",
        "Whether reports show its average. Number fields.",
    ),
    "currency_symbol": FieldSetting(
        property="currencySymbol",
        types=frozenset({"currency"}),
        what="A currency symbol",
        kind="text",
        description="The symbol it shows, such as €. Currency fields.",
    ),
    "max_length": FieldSetting(
        property="maxLength",
        types=frozenset({"text", "text-multi-line"}),
        what="A length limit",
        kind="count",
        description="The most characters it takes, or 0 for no limit. Text fields.",
    ),
    "lines": FieldSetting(
        property="numLines",
        types=frozenset({"text-multi-line"}),
        what="Lines shown",
        kind="count",
        description="How many lines its box shows on forms. Multi-line text fields.",
        minimum=1,
    ),
    "append_only": _flag(
        "appendOnly",
        LONG_TEXT_TYPES,
        "Adding entries only",
        "Whether each change adds a dated entry instead of replacing the text. Multi-line and "
        "rich text fields.",
    ),
    "link_text": FieldSetting(
        property="appearsAs",
        types=frozenset({"url"}),
        what="Link text",
        kind="text",
        description="The text the link shows instead of its address. URL fields.",
    ),
    "max_versions": FieldSetting(
        property="maxVersions",
        types=frozenset({"file"}),
        what="A limit on file versions",
        kind="count",
        description="How many versions of a file a record keeps, 1 to 1000. Past that, each new "
        "file removes the oldest for good. It starts at 3. File fields.",
        minimum=1,
        maximum=1000,
    ),
    "keep_all_versions": FieldSetting(
        property="versionMode",
        types=frozenset({"file"}),
        what="Keeping every version",
        kind="flag",
        description="Whether every version of a file is kept, whatever max_versions says. File "
        "fields.",
        to_api=lambda value: "keepallversions" if value else "keeplastversions",
        from_api=lambda value: value == "keepallversions",
    ),
}
"""The settings `CreateField` and `UpdateField` take by name, beyond their own."""

SETTING_PROPERTIES: tuple[str, ...] = tuple(item.property for item in FIELD_SETTINGS.values())
"""The Quickbase properties of `FIELD_SETTINGS`, in its order."""


def setting_value(name: str, properties: Mapping[str, Any]) -> Any:
    """A setting as a plan names it, from a field's Quickbase properties."""
    setting = FIELD_SETTINGS[name]
    value = properties.get(setting.property)
    if value is None and name == "max_versions" and "versionMode" in properties:
        return 1  # Quickbase leaves out a file field's limit when it's 1
    return setting.unset if value is None else setting.from_api(value)


def setting_values(properties: Mapping[str, Any]) -> dict[str, Any]:
    """Every setting as a plan names it, from a field's Quickbase properties."""
    return {name: setting_value(name, properties) for name in FIELD_SETTINGS}


def setting_properties(change: Any) -> dict[str, Any]:
    """The Quickbase properties a change's settings set, leaving out those it leaves alone."""
    return {
        setting.property: setting.to_api(value)
        for name, setting in FIELD_SETTINGS.items()
        if (value := getattr(change, name)) is not None
    }


def versions_kept(properties: Mapping[str, Any]) -> float:
    """How many versions of a file a field with these properties keeps."""
    if setting_value("keep_all_versions", properties):
        return float("inf")
    return setting_value("max_versions", properties) or float("inf")


def setting_misfits(change: Any, field_type: str, *, formula: bool) -> list[str]:
    """Why a change's settings don't fit the field, one reason each."""
    found: list[str] = []
    for name, setting in FIELD_SETTINGS.items():
        if getattr(change, name) is None:
            continue
        if setting.types is None:
            if formula:
                found.append(f"{setting.what} doesn't fit a formula field, which calculates it.")
        elif field_type not in setting.types:
            kinds = ", ".join(sorted(setting.types))
            found.append(f"{setting.what} only fits a field of type {kinds}, not {field_type}.")
    return found


def setting_schema(setting: FieldSetting) -> dict[str, Any]:
    """The JSON schema a tool offers for a setting."""
    if setting.kind == "flag":
        return {"type": "boolean", "description": setting.description}
    if setting.kind == "count":
        limits = {"minimum": setting.minimum}
        if setting.maximum is not None:
            limits["maximum"] = setting.maximum
        return {"type": "integer", **limits, "description": setting.description}
    if setting.kind == "text":
        return {"type": "string", "description": setting.description}
    return {"type": ["string", "number", "boolean"], "description": setting.description}
