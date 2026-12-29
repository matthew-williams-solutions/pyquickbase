"""Check that a formula, lookup, or summary field only reads what a client may read. No network
access.

A derived field shows values from other fields, and anyone who can read it sees them. So on a
client with a policy, a new one may only read fields the client can already return, and its result
reveals nothing new. Without a policy there's nothing to check, as the client can read everything
its token can.
"""

from collections.abc import Collection, Iterable, Sequence
from dataclasses import dataclass

from ._bound import BoundPolicy, derived_refusal
from ._decision import NamedItem, PolicyVerb
from ._formula import (
    EMAIL_FUNCTIONS,
    SHOWS_VALUES,
    check_formula,
    exposed_users,
    field_id_reference,
    formula_parts,
    table_references,
)
from ._models import Field
from ._query import where_field_ids
from .errors import PolicyRefusedError

_USER_TYPES = frozenset({"user", "multiuser"})


@dataclass(frozen=True, slots=True)
class Source:
    """A field a formula may name, as a plan or the client sees it. A field a plan is still to
    make has no ID. A part of an address is also named after it, as `Address: City`."""

    label: str
    type: str
    id: int | None
    readable: bool
    part_name: str | None = None

    @property
    def names(self) -> list[str]:
        return [self.label] if self.part_name is None else [self.label, self.part_name]


def part_name(label: str, address: str | None) -> str | None:
    """What a formula calls a part of an address, whose own label may be another part's too."""
    return None if address is None else f"{address}: {label}"


def sources_of(fields: Sequence[Field], policy: BoundPolicy, table_id: str) -> list[Source]:
    labels = {item.id: item.label for item in fields}
    return [
        Source(
            item.label,
            item.type,
            item.id,
            policy._readable(table_id, item.id),  # pyright: ignore[reportPrivateUsage]
            part_name(item.label, labels.get(item.address_field_id or 0)),
        )
        for item in fields
    ]


def _table(policy: BoundPolicy, table_id: str) -> NamedItem:
    return policy._named_table(table_id) or NamedItem(table_id, table_id)  # pyright: ignore[reportPrivateUsage]


def kept_references(formula: str, current: str | None, labels: Iterable[str]) -> frozenset[str]:
    """What a field's new formula uses that its current one does too, in lowercase, and that isn't
    one of these fields. Only an app variable among them may stay, as one a formula starts to use
    could show a key the app keeps in it."""
    if not current:
        return frozenset()
    try:
        used, had = formula_parts(formula).fields, formula_parts(current).fields
    except PolicyRefusedError:
        return frozenset()  # refused when it's checked
    known = {label.casefold() for label in labels}
    before = {item.casefold() for item in had}
    used_now = {item.casefold() for item in used if field_id_reference(item) is None}
    return frozenset(used_now & before - known)


def check_formula_against(
    formula: str,
    sources: Sequence[Source],
    *,
    emails_shown: bool,
    addresses: bool = False,
    queries: bool = False,
    variables: Collection[str] = (),
    hidden: Collection[str] = (),
    table: NamedItem | None = None,
) -> None:
    """Refuse a formula that names a field that isn't readable, or, when the client hides users'
    email addresses, a user field, which a formula can turn into one, or a function that shows one.
    `addresses` allows the functions that give the app's address, and references to its tables' IDs.
    `queries` allows the ones that read other records, but while email addresses are hidden, not the
    ones that give those records' values.
    `variables` are the names of the app's variables it may use. Neither allows a name in `hidden`,
    the labels, in lowercase, of fields the client can't see.

    Raises:
        PolicyRefusedError: The message says which field or function.
    """
    shown = [item for item in sources if item.readable]
    others = set(variables)
    if addresses:
        others |= table_references(formula_parts(formula))
    unseen = {
        *hidden,
        *(name.casefold() for item in sources if not item.readable for name in item.names),
    }
    parts = check_formula(
        formula,
        [name for item in shown for name in item.names],
        [item.id for item in shown if item.id is not None],
        emails=True,
        addresses=addresses,
        queries=queries,
        others=[item for item in others if item.casefold() not in unseen],
    )
    if emails_shown:
        return
    shows = EMAIL_FUNCTIONS | SHOWS_VALUES  # other records may hold users too
    calls = sorted(
        {name.lower(): name for name in parts.functions if name.lower() in shows}.values(),
        key=str.lower,
    )
    if calls:
        raise derived_refusal(
            "formula",
            f"The formula calls {', '.join(name + '()' for name in calls)}, which can show a "
            "user's email address, and this client hides them",
            table=table,
            hint="allow.read(..., user_emails=True)",
        )
    users = [item for item in shown if item.type in _USER_TYPES]
    labels = {item.label.casefold() for item in users}
    ids = {item.id for item in users}
    named = {
        reference
        for reference in parts.fields
        if reference.casefold() in labels or field_id_reference(reference) in ids
    }
    if used := sorted(exposed_users(formula, named)):
        raise derived_refusal(
            "formula",
            f"The formula uses {', '.join(f'[{label}]' for label in used)}, a user field, and "
            "this client hides users' email addresses, which a formula can show. It may only use "
            "one in UserToName() or IsNull(), or compare one with User()",
            table=table,
            hint="allow.read(..., user_emails=True)",
        )


def check_formula_sources(
    formula: str,
    fields: Sequence[Field],
    policy: BoundPolicy,
    table_id: str,
    variables: Collection[str] = (),
) -> None:
    """Refuse a formula that reads a field the client can't return, or a user's details it hides.
    `variables` are app variables it may use.

    Raises:
        PolicyRefusedError: The message says which field or function.
    """
    check_formula_against(
        formula,
        sources_of(fields, policy, table_id),
        emails_shown=policy._emails_shown(table_id),  # pyright: ignore[reportPrivateUsage]
        addresses=policy._schema_ok("address_formula", table_id),  # pyright: ignore[reportPrivateUsage]
        queries=policy._schema_ok("query_formula", table_id),  # pyright: ignore[reportPrivateUsage]
        variables=variables,
        hidden=policy._hidden_labels(table_id),  # pyright: ignore[reportPrivateUsage]
        table=_table(policy, table_id),
    )


def check_readable(
    field: Field, policy: BoundPolicy | None, table_id: str, what: str, verb: PolicyVerb = "lookup"
) -> None:
    """Refuse unless the client can return this field.

    Raises:
        PolicyRefusedError: It can't, so a field showing it would reveal it.
    """
    if policy is None or policy._readable(table_id, field.id):  # pyright: ignore[reportPrivateUsage]
        return
    table = _table(policy, table_id)
    raise derived_refusal(
        verb,
        f"{what} would show {field.label} ({field.id}) of {table}, which this client can't read",
        table=table,
        hint=f"allow reading {field.label!r} in {table.name!r}",
    )


def check_lookup_parent(policy: BoundPolicy | None, parent_id: str, what: str) -> None:
    """Refuse a lookup from a parent with a row limit, which would show its records anywhere.

    Raises:
        PolicyRefusedError: The parent has a row limit.
    """
    if policy is None or policy.row_limit(parent_id) is None:
        return
    table = _table(policy, parent_id)
    raise derived_refusal(
        "lookup",
        f"{what} would show {table}'s records, which has a row limit, on records outside it",
        table=table,
        rule=policy._row_limit_rule(parent_id),  # pyright: ignore[reportPrivateUsage]
        layer="rows",
    )


def check_filterable(where: str, policy: BoundPolicy | None, table_id: str, what: str) -> None:
    """Refuse a summary's filter unless the client may filter on every field it uses, as the
    summary's value shows which records match, as a query's filter would.

    Raises:
        PolicyRefusedError: It uses a field the client can't filter on, or compares with a field
            reference such as `_FID_7`, so the fields it uses can't be told.
    """
    if policy is None:
        return
    table = _table(policy, table_id)
    used = where_field_ids(where)
    if used is None:
        raise derived_refusal(
            "summary",
            f"{what}'s filter compares with a field reference, such as _FID_7, so the fields it "
            "uses can't be checked. Compare with values instead",
            table=table,
        )
    hidden = sorted(item for item in used if not policy._filterable(table_id, item))  # pyright: ignore[reportPrivateUsage]
    if hidden:
        listed = ", ".join(str(item) for item in hidden)
        raise derived_refusal(
            "summary",
            f"{what}'s filter uses field {listed} of {table}, which this client can't filter "
            "on, so its value would show which records match",
            table=table,
        )


def limited_where(policy: BoundPolicy | None, child_id: str, where: str | None) -> str | None:
    """A summary's filter with the child's row limit ANDed in, so it only counts what the client
    may reach."""
    limit = None if policy is None else policy.row_limit(child_id)
    if limit is None:
        return where
    return limit if not where or not where.strip() else f"({limit})AND({where})"
