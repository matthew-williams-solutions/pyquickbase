"""Finding and describing a relationship's summary fields, for a table's methods and for plans."""

from collections.abc import Sequence
from typing import Any

from ._bound import BoundPolicy
from ._models import Field, Relationship
from .errors import SchemaMismatchError


def find_summary(
    fields: Sequence[Field],
    relationship: Relationship,
    label: str,
    function: str,
    target_id: int | None,
    clause: str | None,
    policy: BoundPolicy | None,
) -> Field | None:
    """The parent's field with this label, or None. It has to be this summary."""
    found = next((item for item in fields if item.label.casefold() == label.casefold()), None)
    if found is not None and (
        found.mode != "summary"
        or (found.summary_target_field_id or 0) != (target_id or 0)
        or found.summary_reference_field_id != relationship.foreign_key_field_id
        or found.summary_function != function
        or not _same_filter(found, clause, policy)
    ):
        raise SchemaMismatchError(
            f"Field {found.label!r} on the parent isn't this summary, so it wasn't changed."
        )
    return found


def summary_body(
    label: str, function: str, target_id: int | None, clause: str | None
) -> dict[str, Any]:
    """A new summary as Quickbase takes it. A count has no target."""
    summary: dict[str, Any] = {"label": label, "accumulationType": function}
    if target_id is not None:
        summary["summaryFid"] = target_id
    if clause is not None:
        summary["where"] = clause
    return summary


def _same_filter(found: Field, clause: str | None, policy: BoundPolicy | None) -> bool:
    """Whether an existing summary has this filter. A policy hides a filter that uses a field the
    client can't read, so then it can't be compared, and only the rest of the summary is."""
    if policy is not None and found.summary_query is None and clause is not None:
        return True
    return (found.summary_query or None) == (clause or None)
