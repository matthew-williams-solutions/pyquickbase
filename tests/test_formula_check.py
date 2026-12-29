"""Reading what a formula uses, and refusing one that reads more than a client may."""

import contextlib

import pytest
from hypothesis import given
from hypothesis import strategies as st

from pyquickbase import PolicyRefusedError
from pyquickbase._formula import check_formula, exposed_users, formula_parts


@pytest.mark.parametrize(
    ("formula", "fields", "functions"),
    [
        ("[Hours] * 2", {"Hours"}, set()),
        ('If([Status] = "Done", [Hours], 0)', {"Status", "Hours"}, {"If"}),
        ('"[Not a field]" & [Title]', {"Title"}, set()),
        ('"He said \\"[x]\\"" & [Title]', {"Title"}, set()),
        ("// [Hidden]\n[Title]", {"Title"}, set()),
        ("/* [Hidden] */ [Title]", {"Title"}, set()),
        ("ToText ([Hours])", {"Hours"}, {"ToText"}),
        ("var number x = [Hours]; $x", {"Hours"}, set()),
        ("[Hours] and ([Billable])", {"Hours", "Billable"}, {"and"}),
        ('GetRecords("{3.GT.0}", [_DBID_TASKS])', {"_DBID_TASKS"}, {"GetRecords"}),
        ("'[Quoted]'", {"Quoted"}, set()),
    ],
)
def test_it_finds_the_fields_and_functions_a_formula_uses(
    formula: str, fields: set[str], functions: set[str]
) -> None:
    parts = formula_parts(formula)
    assert (parts.fields, parts.functions) == (fields, functions)


@pytest.mark.parametrize("formula", ['"open', "[Hours", "/* never closed", '"\\"'])
def test_a_formula_it_cant_read_is_refused(formula: str) -> None:
    with pytest.raises(PolicyRefusedError, match="can't be checked"):
        formula_parts(formula)


def test_only_readable_fields_may_be_used_ignoring_case() -> None:
    assert check_formula("[hours] * 2", ["Hours"]).fields == {"hours"}
    with pytest.raises(PolicyRefusedError, match=r"uses \[Salary\]"):
        check_formula("[Hours] + [Salary]", ["Hours"])


@pytest.mark.parametrize(
    "function", ["GetRecords", "GetRecord", "GetFieldValues", "SumValues", "UserToEmail", "Bogus"]
)
def test_functions_that_may_read_other_records_are_refused(function: str) -> None:
    with pytest.raises(PolicyRefusedError, match=rf"calls {function}\(\)"):
        check_formula(f"{function}([Hours])", ["Hours"])


def test_known_functions_are_allowed_in_any_case() -> None:
    check_formula("IF(IsNull([Hours]), 0, Round([Hours], 0.5)) & ToText(Today())", ["Hours"])


def test_email_functions_are_allowed_only_when_asked() -> None:
    check_formula("UserToEmail([Owner]) & UserListToEmails([Team])", ["Owner", "Team"], emails=True)
    with pytest.raises(PolicyRefusedError, match=r"calls UserToEmail\(\)"):
        check_formula("UserToEmail([Owner])", ["Owner"])
    with pytest.raises(PolicyRefusedError, match=r"calls UserToID\(\)"):
        check_formula("UserToID([Owner])", ["Owner"], emails=True)


@given(st.text(max_size=60))
def test_any_text_is_read_or_refused_never_crashes(formula: str) -> None:
    with contextlib.suppress(PolicyRefusedError):
        formula_parts(formula)


def test_a_field_may_be_named_by_its_id() -> None:
    assert check_formula("[_FID_10] * 2", ["Hours"], [10]).fields == {"_FID_10"}
    with pytest.raises(PolicyRefusedError, match=r"uses \[_fid_16\]"):
        check_formula("[_fid_16] * 2", ["Hours"], [10])


def test_each_unsafe_function_is_named_once_as_written() -> None:
    with pytest.raises(PolicyRefusedError, match=r"calls GetRecords\(\), which") as caught:
        check_formula('Size(GetRecords("{3.GT.0}")) + Size(getrecords("x"))', [])
    assert "Size" not in str(caught.value)


@pytest.mark.parametrize(
    "formula",
    [
        "Sum([Hours], 2)",
        "Median([Hours], 1, 2)",
        'ToBoolean("true")',
        "ToUnixTime(Now())",
        "ToWorkDate(Now())",
    ],
)
def test_functions_checked_against_quickbases_help_are_allowed(formula: str) -> None:
    check_formula(formula, ["Hours"])


@pytest.mark.parametrize(
    "formula",
    [
        'PadLeft(ToText([Hours]), 5, "0")',
        'NameOfMonth(Today(), "short")',
        "WeekOfYear(ToWeekdayN(Today()))",
        "ToMSeconds(MSeconds([Hours]))",
        'Join(Split("a;b", ";"), "-")',
        'RegexExtract(ToText([Hours]), "\\\\d+")',
        "Distance(1, 2, 3, 4) + PV(0.05, 1, [Hours])",
    ],
)
def test_functions_from_quickbases_reference_are_allowed(formula: str) -> None:
    check_formula(formula, ["Hours"])


@pytest.mark.parametrize(
    "function",
    [
        "IsUserEmail",
        "UserToEmail",
        "UserListToEmails",
        "UserToID",
        "GetFieldProperty",
        "GetAccessKey",
        "URLRoot",
        "AppID",
        "Dbid",
        "GetRecordByUniqueField",
        "StDev",
        "MSecs",
        "Truncate",
    ],
)
def test_functions_that_reach_beyond_the_record_or_dont_exist_are_refused(function: str) -> None:
    with pytest.raises(PolicyRefusedError, match=function):
        check_formula(f"{function}(1)", [])


@pytest.mark.parametrize("gap", [" ", "\n", " // x\n", "/* x */", " /* ( */ // y (\n "])
def test_a_comment_doesnt_hide_a_function(gap: str) -> None:
    """Quickbase runs `GetRecords // x`, with its parenthesis on the next line (2026-12-29)."""
    formula = f'Size(GetRecords{gap}("{{3.GT.0}}"))'
    assert formula_parts(formula).functions == {"Size", "GetRecords"}
    with pytest.raises(PolicyRefusedError, match=r"GetRecords\(\)"):
        check_formula(formula, [])


@pytest.mark.parametrize(
    "formula",
    [
        "UserToName([Owner])",
        'usertoname ( [Owner] , "FF")',
        "UserListToNames([Owner])",
        "If(IsNull([Owner]), 1, 2)",
        "[Owner] = User()",
        "If(User() <> [Owner], 1)",
        "[Owner] != User ( )",
    ],
)
def test_uses_of_a_user_that_cant_show_an_email_address(formula: str) -> None:
    assert exposed_users(formula, {"Owner"}) == set()


@pytest.mark.parametrize(
    "formula",
    [
        "[Owner]",
        "ToText([Owner])",
        "UserToName(ToUser(ToText([Owner])))",
        "ToText(Nz([Owner]))",
        "var user u = [Owner]; ToText($u)",
        '[Owner] = ToUser("a@example.com")',
        "UserToName([Owner]) & ToText([Owner])",
        "UserToName([Owner] & [Owner])",
        '"UserToName(" & [Owner] & ")"',
        '"User()=" & ToText([Owner])',
        "NotUserToName([Owner])",
    ],
)
def test_uses_of_a_user_that_may_show_an_email_address(formula: str) -> None:
    assert exposed_users(formula, {"Owner"}) == {"Owner"}
    assert exposed_users(formula, {"Other"}) == set()


@pytest.mark.parametrize("gap", ["\u200b", "\x00", "\ufeff", "\u00ad"])
def test_an_invisible_character_cant_hide_a_function(gap: str) -> None:
    with pytest.raises(PolicyRefusedError, match="invisible character"):
        formula_parts(f'GetRecords{gap}("x")')
    assert formula_parts(f'"a{gap}b" & [Title]').fields == {"Title"}  # inside a string it's text


@pytest.mark.parametrize("gap", ["\u00a0", "\u2028", "\x0b", "\u3000"])
def test_no_kind_of_space_hides_a_function(gap: str) -> None:
    assert formula_parts(f'GetRecords{gap}("x")').functions == {"GetRecords"}


@pytest.mark.parametrize("end", ["\r", "\n", "\r\n"])
def test_a_comment_ends_with_its_line(end: str) -> None:
    assert formula_parts(f"// [Status]{end}[Salary]").fields == {"Salary"}
