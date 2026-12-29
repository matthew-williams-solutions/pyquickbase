"""Read what a Quickbase formula uses, and check it against what a client may read. No network
access.

This is a tokenizer, not a parser. It finds field references (`[Label]`) and function calls
(`Name(`), skipping strings and comments. Anything it can't read is refused, and so is any function
that isn't known to only work on the record's own values, such as `GetRecords()`, which reads other
tables. A function missing from the list is refused with its name, so add it once it's checked.
"""

import re
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from itertools import pairwise
from typing import Literal

from ._decision import PolicyDecision
from .errors import PolicyRefusedError

# Functions that only work on the values they're given, the current user, or the date, checked
# against Quickbase's Formula Functions Reference app on 2026-11-12, when the ones added were each
# run live and seven names it doesn't have were removed, as Quickbase calls them unknown. Compared
# in lowercase, as Quickbase doesn't mind case. `and`, `or`, and `not` are operators that can be
# written like calls. Size() only counts a list it's given, and the aggregates read a record list
# only from a query function, which is left out. Left out on purpose: the query functions,
# GetRecord(), GetRecordByUniqueField(), GetRecords(), GetFieldValues(), SumValues(), and StDev(),
# which read other records; the EMAIL_FUNCTIONS below, allowed only where users' email addresses
# are shown; UserToID() and UserListToIDs(); GetFieldProperty(),
# which reads field settings; GetAccessKey(), which reads the page's address; and the
# ADDRESS_FUNCTIONS below, which describe the app, realm and page rather than the record.
SAFE_FUNCTIONS = frozenset(
    name.lower()
    for name in [
        "Abs",
        "AdjustMonth",
        "AdjustYear",
        "And",
        "Average",
        "Base64Decode",
        "Base64Encode",
        "Begins",
        "Case",
        "Ceil",
        "Contains",
        "Count",
        "Date",
        "Day",
        "DayOfWeek",
        "DayOfYear",
        "Days",
        "Distance",
        "Ends",
        "Exp",
        "Find",
        "FirstDayOfMonth",
        "FirstDayOfPeriod",
        "FirstDayOfWeek",
        "FirstDayOfYear",
        "Floor",
        "Frac",
        "Hour",
        "Hours",
        "HTMLToText",
        "If",
        "Includes",
        "Int",
        "IsLeapDay",
        "IsLeapYear",
        "IsNull",
        "IsWeekday",
        "Join",
        "LastDayOfMonth",
        "LastDayOfPeriod",
        "LastDayOfWeek",
        "LastDayOfYear",
        "Left",
        "Length",
        "List",
        "Ln",
        "Log",
        "Lower",
        "Max",
        "Median",
        "Mid",
        "Min",
        "Minute",
        "Minutes",
        "Mod",
        "Month",
        "MSecond",
        "MSeconds",
        "NameOfMonth",
        "NextDayOfWeek",
        "Not",
        "NotLeft",
        "NotRight",
        "Now",
        "Nz",
        "Or",
        "PadLeft",
        "PadRight",
        "Part",
        "PrevDayOfWeek",
        "PV",
        "QB32Decode",
        "QB32Encode",
        "RegexExtract",
        "RegexMatch",
        "RegexReplace",
        "Rem",
        "RemoveNewlineCharacters",
        "Right",
        "Round",
        "SearchAndReplace",
        "Second",
        "Seconds",
        "SHA256",
        "Size",
        "Split",
        "Sqrt",
        "Sum",
        "ToBoolean",
        "ToDate",
        "Today",
        "ToDays",
        "ToFormattedText",
        "ToHours",
        "ToMinutes",
        "ToMSeconds",
        "ToNumber",
        "ToSeconds",
        "ToText",
        "ToTimeOfDay",
        "ToTimestamp",
        "ToUnixTime",
        "ToUser",
        "ToUserList",
        "ToWeekdayN",
        "ToWeekdayP",
        "ToWeeks",
        "ToWorkDate",
        "Trim",
        "Upper",
        "URLDecode",
        "URLEncode",
        "User",
        "UserListToNames",
        "UserRoles",
        "UserToName",
        "WeekdayAdd",
        "WeekdaySub",
        "WeekOfYear",
        "Weeks",
        "WorkdayAdd",
        "Year",
    ]
)

# Functions that reveal or confirm a user's email address, allowed only where the client already
# shows them.
EMAIL_FUNCTIONS = frozenset({"usertoemail", "userlisttoemails", "isuseremail"})
ADDRESS_FUNCTIONS = frozenset({"appid", "dbid", "rurl", "urlroot"})
"""The functions that give the realm's address, the app's and table's IDs, and the address of the
page the formula is shown on, for building links. They read no records, and a client that makes a
formula knows the first three."""
QUERY_FUNCTIONS = frozenset(
    {
        "getfieldvalues",
        "getrecord",
        "getrecordbyuniquefield",
        "getrecords",
        "stdev",
        "sumvalues",
    }
)
"""The functions that read other records, in any of the app's tables."""
SHOWS_VALUES = frozenset({"getfieldvalues"})
"""The query functions that give other records' values, which may be users. The rest only find
records, or work on numbers."""
_GRANTS = {"address_formula": ADDRESS_FUNCTIONS, "query_formula": QUERY_FUNCTIONS}

_SAFE_WITH_USERS = frozenset({"usertoname", "userlisttonames", "isnull"})
_CURRENT_USER = ("user", "(", ")")
_EQUAL_OR_NOT = (("=",), ("<", ">"), ("!", "="))
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_LINE_END = re.compile(r"[\r\n]")
_TABLE_REFERENCE = re.compile(r"_DBID_\w+", re.IGNORECASE)
_FIELD_ID_REFERENCE = re.compile(r"_FID_([1-9][0-9]*)", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class FormulaParts:
    """What a formula uses.

    Attributes:
        fields: The labels it references, as written. `[_FID_7]` names field 7 by its ID.
        functions: The functions it calls, as written.
    """

    fields: frozenset[str]
    functions: frozenset[str]


@dataclass(frozen=True, slots=True)
class _Token:
    kind: Literal["string", "field", "name", "symbol"]
    text: str


def _tokens(formula: str) -> list[_Token]:
    """A formula's strings, field references, names and symbols, without its spaces and comments,
    which Quickbase allows between a function's name and its parenthesis.

    Raises:
        PolicyRefusedError: A string, comment, or field reference isn't closed, or there's an
            invisible character outside one, so it can't be read.
    """
    found: list[_Token] = []
    position, end = 0, len(formula)
    while position < end:
        start, char = position, formula[position]
        if char == '"':
            position = _string_end(formula, position)
            found.append(_Token("string", formula[start:position]))
        elif formula.startswith("//", position):
            # A lone carriage return may end a line for Quickbase, so what follows one is checked.
            newline = _LINE_END.search(formula, position)
            position = newline.end() if newline else end
        elif formula.startswith("/*", position):
            close = formula.find("*/", position + 2)
            if close < 0:
                raise _unreadable("a comment isn't closed")
            position = close + 2
        elif char == "[":
            close = formula.find("]", position + 1)
            if close < 0:
                raise _unreadable("a field reference isn't closed")
            position = close + 1
            found.append(_Token("field", formula[start + 1 : close]))
        elif match := _IDENTIFIER.match(formula, position):
            position = match.end()
            found.append(_Token("name", match[0]))
        else:
            position += 1
            if not char.isspace():  # any kind of space may be between a name and its parenthesis
                if not char.isprintable():
                    raise _unreadable("it has an invisible character outside a string")
                found.append(_Token("symbol", char))
    return found


def formula_parts(formula: str) -> FormulaParts:
    """Find the fields and functions a formula uses.

    Raises:
        PolicyRefusedError: A string, comment, or field reference isn't closed, so it can't be read.
    """
    tokens = _tokens(formula)
    fields = frozenset(item.text for item in tokens if item.kind == "field")
    functions = frozenset(
        item.text
        for item, after in pairwise(tokens)
        if item.kind == "name" and after == _Token("symbol", "(")
    )
    return FormulaParts(fields, functions)


def exposed_users(formula: str, references: Collection[str]) -> frozenset[str]:
    """Those of these references to user fields that a formula may turn into an email address, as
    `ToText([Owner])` does. Showing a user's name, checking whether there is one, and comparing one
    with the current user can't: `UserToName([Owner])`, `IsNull([Owner])` and `[Owner] = User()`."""
    tokens = _tokens(formula)
    text = [item.text.lower() for item in tokens]
    exposed: set[str] = set()
    for at, item in enumerate(tokens):
        if item.kind != "field" or item.text not in references:
            continue
        before, after = text[max(0, at - 5) : at], text[at + 1 : at + 6]
        named = (
            len(before) > 1
            and before[-2] in _SAFE_WITH_USERS
            and before[-1] == "("
            and after[:1] in ([")"], [","])
        )
        compared = any(
            after[: len(sign) + 3] == [*sign, *_CURRENT_USER]
            or before[-len(sign) - 3 :] == [*_CURRENT_USER, *sign]
            for sign in _EQUAL_OR_NOT
        )
        if not named and not compared:
            exposed.add(item.text)
    return frozenset(exposed)


def _string_end(formula: str, start: int) -> int:
    position = start + 1
    while position < len(formula):
        if formula[position] == "\\":
            position += 2
            continue
        if formula[position] == '"':
            return position + 1
        position += 1
    raise _unreadable("a string isn't closed")


def refused_formula(reason: str, hint: str | None = None) -> PolicyRefusedError:
    """A formula that can't be allowed, because of what it reads."""
    return PolicyRefusedError(
        PolicyDecision(allowed=False, verb="formula", layer="derived", reason=reason, hint=hint)
    )


def _unreadable(reason: str) -> PolicyRefusedError:
    return refused_formula(f"The formula can't be checked, as {reason}")


def unsafe_functions(
    parts: FormulaParts, *, emails: bool = False, addresses: bool = False, queries: bool = False
) -> list[str]:
    """The functions a formula calls that aren't known to stay on the record's own values, each
    once, as first written. With `emails`, the ones that show users' email addresses are safe, and
    with `addresses`, `ADDRESS_FUNCTIONS` are, and with `queries`, `QUERY_FUNCTIONS` are."""
    allowed = SAFE_FUNCTIONS | EMAIL_FUNCTIONS if emails else SAFE_FUNCTIONS
    if addresses:
        allowed |= ADDRESS_FUNCTIONS
    if queries:
        allowed |= QUERY_FUNCTIONS
    found: dict[str, str] = {}
    for name in sorted(parts.functions):
        if name.lower() not in allowed:
            found.setdefault(name.lower(), name)
    return sorted(found.values(), key=str.lower)


def field_id_reference(reference: str) -> int | None:
    """The field ID a reference such as `_FID_7` names, or None for a label."""
    found = _FIELD_ID_REFERENCE.fullmatch(reference)
    return None if found is None else int(found[1])


def table_references(parts: FormulaParts) -> frozenset[str]:
    """The references that give a table's ID, such as `_DBID_TASKS`, as links use."""
    return frozenset(item for item in parts.fields if _TABLE_REFERENCE.fullmatch(item))


def unreadable_fields(
    parts: FormulaParts, readable_labels: Iterable[str], readable_ids: Iterable[int] = ()
) -> list[str]:
    """The references a formula has that aren't readable, by label, which is unique ignoring
    case, or by `_FID_n`."""
    allowed = {label.casefold() for label in readable_labels}
    ids = set(readable_ids)

    def readable(reference: str) -> bool:
        field_id = field_id_reference(reference)
        return field_id in ids if field_id is not None else reference.casefold() in allowed

    return sorted(reference for reference in parts.fields if not readable(reference))


def check_formula(
    formula: str,
    readable_labels: Iterable[str],
    readable_ids: Iterable[int] = (),
    *,
    emails: bool = False,
    addresses: bool = False,
    queries: bool = False,
    others: Iterable[str] = (),
) -> FormulaParts:
    """Refuse a formula unless it only reads these fields, with functions known to be safe. With
    `emails`, the functions that show users' email addresses are safe too, and with `addresses`,
    the ones that give the app's address. With `queries`, it may read other records. `others` are
    references that aren't fields, and are known to be safe.

    Raises:
        PolicyRefusedError: It references another field, calls a function that isn't on the list,
            or can't be read. The message says which.
    """
    parts = formula_parts(formula)
    hidden = unreadable_fields(parts, [*readable_labels, *others], readable_ids)
    if hidden:
        names = ", ".join(f"[{label}]" for label in hidden)
        raise refused_formula(
            f"The formula uses {names}, which this client can't read, or which doesn't exist, so "
            "a field showing its result would reveal it"
        )
    unknown = unsafe_functions(parts, emails=emails, addresses=addresses, queries=queries)
    grants = [
        verb for verb, group in _GRANTS.items() if any(name.lower() in group for name in unknown)
    ]
    granted = {name for verb in grants for name in _GRANTS[verb]}
    if unknown and all(name.lower() in granted for name in unknown):
        raise refused_formula(
            f"The formula calls {', '.join(name + '()' for name in unknown)}, which this client "
            "can't use in a formula",
            hint=f"add {' and '.join(map(repr, grants))} to allow.schema(...)",
        )
    if unknown:
        raise refused_formula(
            f"The formula calls {', '.join(name + '()' for name in unknown)}, which this client "
            "can't use in a formula, as it isn't known to only read the record's own values"
        )
    return parts
