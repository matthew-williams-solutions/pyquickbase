"""The arguments of a schema or code page tool, for any app. No network access."""

from typing import Any, get_args

from ._code_pages import CODE_PAGE_OPERATIONS, operation_schema
from ._schema_operations import (
    DEFAULT_MAX_CHANGES,
    AppOperationName,
    SchemaAllowed,
    schema_operation_schema,
)
from ._schema_plan import CHANGE_TYPES, FIELD_TYPES
from .errors import ConfigurationError


def tool_schema(
    name: AppOperationName, *, max_changes: int = DEFAULT_MAX_CHANGES
) -> dict[str, Any]:
    """The widest JSON Schema `App.operation()` can give a tool, without an app or a policy.

    Use it to list one tool for several apps, or before one is chosen. It offers every kind of
    change and field type, and names no tables. It allows nothing by itself: make each call with
    the chosen app's own `App.operation()`, which checks it against that client's policy.

    Args:
        name: What the tool does, as `App.operation()` takes it.
        max_changes: The most changes one plan may hold.

    Returns:
        The schema, self-contained, and a new dictionary each time, so you can add to it.

    Raises:
        ConfigurationError: `name` isn't an operation, or `max_changes` isn't a positive whole
            number.
    """
    if name not in get_args(AppOperationName):
        raise ConfigurationError(f"name must be one of: {', '.join(get_args(AppOperationName))}.")
    if name in CODE_PAGE_OPERATIONS:
        return operation_schema(name, None)
    if type(max_changes) is not int or max_changes < 1:
        raise ConfigurationError("max_changes must be a positive whole number.")
    allowed = SchemaAllowed(
        actions=frozenset(CHANGE_TYPES),
        tables=(),
        create_tables=True,
        field_types=FIELD_TYPES,
        formulas=True,
        rich_formulas=True,
        any_app=True,
    )
    schema = schema_operation_schema(name, allowed, max_changes=max_changes, tables=())
    if name == "describe_schema":
        del schema["properties"]["tables"]["items"]["enum"]
    return schema
