"""Tests for field settings, read back on `Field` and written by name, and for writing addresses."""

import inspect
import re
from dataclasses import fields as dataclass_fields
from typing import Any

import pytest

from pyquickbase import CreateField, InvalidValueError, UpdateField, allow, fields
from pyquickbase._field_settings import FIELD_SETTINGS, setting_schema, setting_values
from pyquickbase._models import Field, FieldIndex, field_from_api
from pyquickbase._read_request import FIELD_KEYS, FIELD_PROPERTIES, describe_read
from pyquickbase._writes import build_rows

from .policy_helpers import bind


@pytest.mark.parametrize("change", [CreateField, UpdateField])
def test_every_setting_is_taken_and_documented_by_both_changes(change: type[Any]) -> None:
    names = {item.name for item in dataclass_fields(change)}
    for name in FIELD_SETTINGS:
        assert name in names
        # Python 3.13 strips a docstring's indentation, so match the argument at any indent.
        assert re.search(rf"^\s+{name}:", inspect.getdoc(change) or "", re.MULTILINE), name


def test_every_setting_is_read_back_and_passed_by_a_policy() -> None:
    attributes = {item.name for item in dataclass_fields(Field)}
    for name, setting in FIELD_SETTINGS.items():
        assert name in attributes
        assert setting.property in FIELD_PROPERTIES
    assert {"findEnabled", "bold", "noWrap"} <= set(FIELD_KEYS)
    assert {"parentFieldId", "compositeFields"} <= set(FIELD_PROPERTIES)


def test_each_kind_of_setting_has_a_schema() -> None:
    kinds = {setting.kind: setting_schema(setting) for setting in FIELD_SETTINGS.values()}
    assert kinds["flag"]["type"] == "boolean"
    assert kinds["count"]["type"] == "integer"
    assert kinds["text"]["type"] == "string"
    assert kinds["default"]["type"] == ["string", "number", "boolean"]
    assert setting_schema(FIELD_SETTINGS["lines"])["minimum"] == 1
    versions = setting_schema(FIELD_SETTINGS["max_versions"])
    assert (versions["minimum"], versions["maximum"]) == (1, 1000)


def test_settings_read_as_a_plan_names_them() -> None:
    found = setting_values(
        {"defaultValue": 5, "defaultKind": "current_user", "commaStart": 0, "numLines": 4,
         "appearsAs": "Open", "doesTotal": True}
    )  # fmt: skip
    assert found["default"] == "5"
    assert found["default_current_user"] is True
    assert found["thousands_separators"] is False
    assert (found["lines"], found["link_text"], found["totals"]) == (4, "Open", True)
    assert (found["default_today"], found["max_length"]) == (None, None)
    unset = setting_values({})
    assert (unset["default"], unset["default_current_user"]) == ("", False)


def test_a_field_shows_its_settings_and_address_parts() -> None:
    address = field_from_api(
        {"id": 11, "label": "Address", "fieldType": "address", "findEnabled": True,
         "properties": {"compositeFields": [
             {"id": 12, "key": "street", "isHidden": False}, {"id": 15, "key": "region"},
             {"id": 16, "key": "postal"}, {"id": 99, "key": "planet"}, {"key": "broken"}]}}
    )  # fmt: skip
    assert address.address_parts == {
        "street_1": 12, "region": 15, "postal_code": 16, "planet": 99
    }  # fmt: skip
    assert address.find_enabled is True
    part = field_from_api(
        {"id": 12, "label": "Street 1", "fieldType": "text", "bold": True, "noWrap": True,
         "properties": {"parentFieldId": 11, "maxLength": 0, "appendOnly": False}}
    )  # fmt: skip
    assert (part.address_field_id, part.bold, part.no_wrap) == (11, True, True)
    assert (part.max_length, part.append_only, part.lines) == (0, False, None)
    assert field_from_api({"id": 6, "label": "A", "fieldType": "address"}).address_parts == {}


def test_a_policy_keeps_settings_but_not_a_user_fields_default() -> None:
    raw = [
        {"id": 6, "label": "Owner", "fieldType": "user",
         "properties": {"defaultValue": "someone@example.com", "defaultKind": "value"}},
        {"id": 7, "label": "Hours", "fieldType": "numeric", "findEnabled": True,
         "properties": {"defaultValue": "1", "commaStart": 0, "doesTotal": True,
                        "unknownSetting": 1}},
        {"id": 8, "label": "Photo", "fieldType": "file",
         "properties": {"maxVersions": 3, "versionMode": "keeplastversions"}},
    ]  # fmt: skip
    policy = bind(allow.read("bqtasks", fields.all()), tables={"bqtasks": ("Tasks", raw)})
    request = describe_read("GET", "/fields", {"tableId": "bqtasks"}, None)
    assert request is not None
    found = policy._trim_response(request, "GET", "/fields", raw)  # pyright: ignore[reportPrivateUsage]
    assert found[0]["properties"] == {"defaultKind": "value"}
    assert found[1]["properties"] == {"defaultValue": "1", "commaStart": 0, "doesTotal": True}
    assert found[1]["findEnabled"] is True
    assert found[2]["properties"] == raw[2]["properties"]


ADDRESS = [
    {"id": 11, "label": "Address", "fieldType": "address",
     "properties": {"compositeFields": [{"id": 12, "key": "street"}, {"id": 14, "key": "city"},
                                        {"id": 15, "key": "region"}]}},
    {"id": 12, "label": "Street 1", "fieldType": "text", "properties": {"parentFieldId": 11}},
    {"id": 14, "label": "City", "fieldType": "text", "properties": {"parentFieldId": 11}},
    {"id": 15, "label": "State/Region", "fieldType": "text-multiple-choice",
     "properties": {"parentFieldId": 11}},
]  # fmt: skip


def index() -> FieldIndex:
    return FieldIndex(field_from_api(item) for item in ADDRESS)


def test_an_address_is_written_to_its_parts() -> None:
    rows = build_rows(
        [{"Address": {"street_1": "1 Main St", "City": "Hartford", "state": "Connecticut"}},
         {"Address": {"city": None}}],
        index(),
    )  # fmt: skip
    assert rows == [
        {"12": {"value": "1 Main St"}, "14": {"value": "Hartford"}, "15": {"value": "Connecticut"}},
        {"14": {"value": ""}},
    ]


@pytest.mark.parametrize(
    ("row", "match"),
    [
        ({"Address": "1 Main St"}, "something other than a mapping of its parts"),
        ({"Address": {"county": "x"}}, "isn't one of its parts: street_1, city, region"),
        ({"Address": {"city": "a"}, "City": "b"}, "sets field 14 more than once"),
    ],
)
def test_an_address_that_cant_be_written_is_refused(row: dict[str, Any], match: str) -> None:
    with pytest.raises(InvalidValueError, match=match):
        build_rows([row], index())
