"""What `read_formula()` finds, and what a field and a tool say about themselves."""

from typing import Any

import pytest
from hypothesis import given
from hypothesis import strategies as st

from pyquickbase import ConfigurationError, InvalidValueError, read_formula, tool_schema
from pyquickbase._bound import ToolField
from pyquickbase._field_settings import FIELD_SETTINGS
from pyquickbase._formula import SAFE_FUNCTIONS
from pyquickbase._models import field_from_api
from pyquickbase._operations import allowed_for, offered_to_tools

from .policy_helpers import TASK_FIELDS, TASKS, bind
from .policy_helpers import field as api_field

OWNER = field_from_api(api_field(10, "Owner", "user"))
TEAM = field_from_api(api_field(11, "Team", "multiuser"))
TITLE = field_from_api(api_field(6, "Title"))
TABLE = [OWNER, TEAM, TITLE]


def test_it_finds_names_ids_and_functions() -> None:
    text = 'If([Hours]>1, /* [No] */ ToText ([_FID_7]), "[Not] Now()") & [_DBID_TASKS] // [Nor]'
    use = read_formula(text)
    assert use.text == text
    assert use.fields == {"Hours", "_DBID_TASKS"}
    assert use.field_ids == {7}
    assert use.functions == {"If", "ToText"}
    assert use.reads_other_records == ()


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("Sum([A], 2) & UserToEmail(User()) & URLRoot()", ()),
        ('Size(GetRecords("{6.EX.1}"))', ("GetRecords",)),
        ("getrecord(1) & GetRecord(2)", ("getrecord",)),
        ("Mystery([A]) & SumValues(x, 6)", ("Mystery", "SumValues")),
    ],
)
def test_functions_that_can_leave_the_record(text: str, found: tuple[str, ...]) -> None:
    assert tuple(name.lower() for name in read_formula(text).reads_other_records) == tuple(
        name.lower() for name in found
    )


@pytest.mark.parametrize(
    ("text", "found"),
    [
        ("[Title]", ()),
        ("UserToName([Owner])", ()),
        ("IsNull([owner]) and [Owner] = User()", ()),
        ("[owner]", ("[owner]",)),
        ("ToText([_FID_10])", ("[_FID_10]",)),
        ("UserListToNames([Team]) & ToText([Team])", ("[Team]",)),
        ("UserToEmail([Owner])", ("UserToEmail()", "[Owner]")),
        ("GetFieldValues(x, 6)", ("GetFieldValues()",)),
    ],
)
def test_what_may_show_an_email(text: str, found: tuple[str, ...]) -> None:
    assert read_formula(text).may_show_emails(TABLE) == found


@pytest.mark.parametrize(
    ("text", "why"),
    [
        ('"open', "a string isn't closed"),
        ("[open", "a field reference isn't closed"),
        ("/* open", "a comment isn't closed"),
        ("Now\u200b()", "invisible character"),
    ],
)
def test_text_it_cant_read_is_refused(text: str, why: str) -> None:
    with pytest.raises(InvalidValueError, match=f"The formula can't be read, as .*{why}"):
        read_formula(text)


@given(st.text(alphabet='[]"/*(), \\ABab_FID7\n', max_size=30))
def test_any_text_is_read_or_refused(text: str) -> None:
    try:
        use = read_formula(text)
    except InvalidValueError:
        return
    assert set(use.reads_other_records) <= use.functions
    use.may_show_emails(TABLE)


def test_known_functions_are_compared_ignoring_case() -> None:
    for name in SAFE_FUNCTIONS:
        assert read_formula(f"{name.upper()}()").reads_other_records == ()


@pytest.mark.parametrize(
    ("kind", "extra", "writable"),
    [
        ("text", {}, True),
        ("file", {}, True),
        ("user", {}, True),
        ("address", {}, False),
        ("vcard", {}, False),
        ("text", {"mode": "formula"}, False),
        ("numeric", {"mode": "summary"}, False),
    ],
)
def test_fields_a_tool_can_set(kind: str, extra: dict[str, Any], writable: bool) -> None:
    assert field_from_api(api_field(6, "A", kind, **extra)).tool_writable is writable
    assert not field_from_api(api_field(1, "Built in", kind, **extra)).tool_writable


def test_a_fields_settings_are_those_that_fit_it() -> None:
    raw = api_field(6, "Cost", "currency", properties={"decimalPlaces": 2, "defaultValue": "1"})
    cost = field_from_api(raw)
    assert cost.settings()["decimal_places"] == 2
    assert set(cost.settings()) == {
        "default",
        "decimal_places",
        "thousands_separators",
        "blank_is_zero",
        "totals",
        "averages",
        "currency_symbol",
    }
    assert "default" not in field_from_api({**raw, "mode": "formula"}).settings()
    for name, value in cost.settings().items():
        assert getattr(cost, name) == value
        assert name in FIELD_SETTINGS


@pytest.mark.parametrize("name", ["preview_schema_changes", "apply_schema_changes"])
def test_a_tools_widest_schema_names_no_table(name: Any) -> None:
    schema = tool_schema(name, max_changes=3)
    assert schema["properties"]["changes"]["maxItems"] == 3
    kinds = schema["properties"]["changes"]["items"]["oneOf"]
    assert len(kinds) == 11
    named = [
        value["description"]
        for kind in kinds
        for key, value in kind["properties"].items()
        if key in ("table", "child_table", "parent_table") and "by name" in value["description"]
    ]
    assert named
    assert all("as describe_schema lists it" in text for text in named)
    assert ("confirmation" in schema["properties"]) == (name == "apply_schema_changes")
    schema["properties"].clear()
    assert tool_schema(name)["properties"], "each call gives a new one"


def test_the_other_tools_schemas_need_no_app() -> None:
    assert "enum" not in str(tool_schema("describe_schema"))
    assert tool_schema("list_code_pages")["properties"] == {}
    assert set(tool_schema("apply_code_page_change")["required"]) == {
        "code_page",
        "text",
        "confirmation",
    }
    for name, most in (("query", 20), ("preview_schema_changes", 0)):
        with pytest.raises(ConfigurationError):
            tool_schema(name, max_changes=most)  # pyright: ignore[reportArgumentType]


ADDRESS = {
    "street": 20, "street2": 21, "city": 22, "region": 23, "postal": 24, "country": 25
}  # fmt: skip


@given(
    allowed=st.sets(st.sampled_from([6, 7, 8, 10, 13, *range(19, 27), 30, 31])),
    users=st.booleans(),
    twin=st.booleans(),
    calculated=st.booleans(),
)
def test_tool_offers_agree_with_the_operations(
    allowed: set[int], users: bool, twin: bool, calculated: bool
) -> None:
    """A policy keeps only part of each field, and must say what an operation says of them whole."""
    composite = [{"type": kind, "id": part} for kind, part in ADDRESS.items()]
    mode = {"mode": "lookup"} if calculated else {}
    items = [
        *TASK_FIELDS,
        api_field(19, "Site", "address", properties={"compositeFields": composite}, **mode),
        *(api_field(part, kind.title(), **mode) for kind, part in ADDRESS.items()),
        *([api_field(30, "City")] if twin else []),
        api_field(31, "Double", "numeric", mode="formula"),
    ]
    whole = [field_from_api(item) for item in items]
    kept = [
        ToolField(item.id, item.label, item.type, item.address_parts)
        for item in whole
        if item.tool_writable or (item.type == "address" and item.mode is None)
    ]
    from pyquickbase import allow, fields

    labels = [item.id for item in whole if item.id in allowed]
    rules = [allow.read("Tasks", fields.all(), user_emails=users)]
    if labels:
        rules.append(allow.update("Tasks", labels))
    bound = bind(*rules, tables={TASKS: ("Tasks", items)})
    expected = allowed_for(
        whole,
        [],
        table_id=TASKS,
        key_field_id=3,
        policy=bound,
        wanted=None,
        wanted_reports=None,
    ).updatable
    assert [item.id for item in bound.tool_offers("Tasks").updatable] == [
        item.id for item in expected
    ]
    assert [i.id for i in offered_to_tools(kept, set(labels), users=users)] == [
        item.id for item in expected
    ]
