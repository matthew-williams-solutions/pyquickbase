"""Apps and tables: labels instead of IDs, cached schema, and automatic paging."""

import difflib
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, tzinfo
from functools import partial
from typing import TYPE_CHECKING, Any, Self, TypeVar, cast, get_args

from .._bound import AppSnapshot, BoundPolicy, bind_snapshot
from .._code_pages import (
    CODE_PAGE_OPERATIONS,
    build_preview,
    check_ref,
    check_text,
    content,
    normalize_page_arguments,
    operation_schema,
    text_sha256,
)
from .._confirm import ConfirmationKind, code_page_binding, schema_binding
from .._confirm import binding as confirmation_binding
from .._confirm import check as check_confirmation
from .._confirm import issue as issue_confirmation
from .._decision import PolicyDecision
from .._derived import (
    check_filterable,
    check_formula_sources,
    check_lookup_parent,
    check_readable,
    kept_references,
    limited_where,
)
from .._frames import DataFrame, to_pandas, to_polars
from .._links import (
    app_url,
    code_page_url,
    field_url,
    form_url,
    record_url,
    record_url_template,
    report_url,
    table_page,
)
from .._models import (
    RECORD_ID_FIELD,
    AppInfo,
    AppMember,
    AppTrigger,
    CodePageContent,
    CodePageInfo,
    CodePagePreview,
    CodePageWriteResult,
    DeletePreview,
    DeletePreviewPage,
    Field,
    FieldAccess,
    FieldIndex,
    FieldsLeftOutPage,
    FieldUsage,
    FileDownload,
    FormulaResult,
    MemberRole,
    Record,
    RecordPage,
    Relationship,
    ReportInfo,
    Role,
    RoleAssignment,
    RoleAssignmentResult,
    RoleAssignmentUpdate,
    TableInfo,
    TableSchema,
    app_info_from_api,
    app_trigger_from_api,
    extend,
    field_access_from_api,
    field_from_api,
    field_usage_from_api,
    file_download_from_response,
    find_report,
    formula_result_from_api,
    page_from_api,
    parse,
    relationship_from_api,
    report_info_from_api,
    require_summary_report,
    require_table_report,
    role_change_result_from_api,
    role_from_api,
    summary_rows_from_api,
    table_info_from_api,
    unknown_report_message,
)
from .._operations import (
    DEFAULT_MAX_ROWS,
    PREVIEWED,
    Call,
    OperationSpec,
    TableOperationName,
    allowed_for,
    check_scope,
    copy_schema,
    describe_scope,
    make_spec,
    operation_names,
    refused_operation,
    scope_rows,
    unavailable,
    user_emails,
)
from .._optional import require_library
from .._output import Count, DeletedCount, GroupPage
from .._policy import Policy, PolicyRule
from .._preview import (
    ConfirmedInsertPreview,
    ConfirmedUpdatePreview,
    ConfirmedUpsertPreview,
    InsertPreview,
    UpdatePreview,
    UpsertPreview,
    build_insert_preview,
    build_update_preview,
    build_upsert_preview,
    id_batches,
    merge_by_key,
    merge_rows,
)
from .._query import F, FieldRef, FieldRefs, WhereExpression, build_query_body, compile_where
from .._relationships import find_summary, summary_body
from .._schema import SchemaCache
from .._schema_operations import (
    DEFAULT_MAX_CHANGES,
    AppOperationName,
    schema_allowed,
    schema_operation_schema,
)
from .._schema_plan import (
    SUMMARY_FUNCTIONS,
    SchemaChange,
    SchemaChangeResult,
    SchemaPlan,
    canonical_changes,
    change_to_json,
    changes_from_json,
    quickbase_function,
    summary_function,
)
from .._summary import StatisticName, Summary, SummaryGroups, SummaryRow, sort_rows
from .._tabular import (
    DEFAULT_MAX_UNZIPPED_BYTES,
    WRITE_BATCH,
    ColumnMap,
    FileFormat,
    FileLike,
    FileRows,
    ParentKeys,
    ParentMatch,
    RecordWriter,
    can_match_parents,
    check_read_limits,
    file_cells,
    file_format,
    given_rows,
    link_parents,
    read_rows,
)
from .._together import in_parallel
from .._write_request import RICH_FORMULA_TYPES
from .._writes import (
    FIELD_SETTINGS,
    WriteResult,
    build_rows,
    custom_key_refusal,
    field_properties,
    field_settings,
    merge_write_result,
    refuse_blank_rows,
    refuse_field,
    refused_write,
    require_field,
    require_file_field,
    require_formula,
    require_id,
    split_batches,
    write_failure,
)
from .._xml import (
    APP_SCHEMA,
    FIND_USER,
    LIST_PAGES,
    READ_PAGE,
    ROLE_INFO,
    SET_KEY_FIELD,
    USER_ROLE,
    USER_ROLES,
    WRITE_PAGE,
    app_info_dict,
    member_roles_from_xml,
    members_from_xml,
    page_id_from_xml,
    page_text_from_xml,
    pages_from_xml,
    roles_from_xml,
)
from ..errors import (
    APIError,
    CodePageChangedError,
    ConfigurationError,
    InvalidQueryError,
    InvalidResponseError,
    InvalidValueError,
    NoLongerAvailableError,
    NotFoundError,
    PermissionDeniedError,
    PolicyRefusedError,
    QuickbaseError,
    SchemaMismatchError,
    SummaryTooLargeError,
    UnknownFieldError,
    UnknownReportError,
    UnknownTableError,
    WriteError,
)
from ._planner import AsyncPlanner, apply_checked, apply_plan
from ._transport import AsyncTransport, run_blocking

if TYPE_CHECKING:
    import pandas
    import polars

T = TypeVar("T")
DEFAULT_BATCH_SIZE = 1000


def _require_positive(name: str, value: int) -> None:
    if value < 1:
        raise InvalidQueryError(f"{name} must be at least 1.")


def _require_timeout(timeout: float | None) -> None:
    if timeout is not None and (
        isinstance(timeout, bool) or not isinstance(timeout, int | float) or not timeout > 0  # pyright: ignore[reportUnnecessaryIsInstance]
    ):
        raise InvalidValueError("timeout must be a positive number of seconds.")


def _batch(items: Any, kind: type) -> list[Any]:
    if not isinstance(items, list | tuple):
        raise InvalidValueError(f"This takes a non-empty list of {kind.__name__}.")
    found: list[Any] = list(cast(Sequence[Any], items))
    if not found or not all(isinstance(item, kind) for item in found):
        raise InvalidValueError(f"This takes a non-empty list of {kind.__name__}.")
    return found


def _member(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise InvalidValueError("A member's ID is text, from members() or find_user().")
    return value


def _role(value: Any) -> int:
    if type(value) is not int or value < 1:
        raise InvalidValueError("A role's ID is a positive whole number.")
    return value


def _kind(value: Any) -> str:
    if value not in ("user", "group"):
        raise InvalidValueError("kind is 'user' or 'group'.")
    return value


def _assignment_row(item: RoleAssignment) -> dict[str, Any]:
    return {"id": _member(item.member_id), "roleId": _role(item.role_id), "type": _kind(item.kind)}


def _app_key(app_id: str) -> str:
    """Where the client's cache keeps an app's details."""
    return f"app:{app_id}"


def require_app_name(name: str, action: str) -> str:
    """Refuse an empty app name before anything is sent."""
    if not isinstance(name, str) or not name.strip():  # pyright: ignore[reportUnnecessaryIsInstance]
        raise InvalidValueError(f"An app needs a name to {action} it.")
    return name


def app_variables(variables: Mapping[str, str]) -> list[dict[str, str]]:
    """An app's variables as Quickbase takes them, refusing any that aren't text."""
    for name, value in variables.items():
        if not isinstance(name, str) or not name.strip():  # pyright: ignore[reportUnnecessaryIsInstance]
            raise InvalidValueError("An app variable needs a name.")
        if not isinstance(value, str):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise InvalidValueError(f"The app variable {name!r} must be text.")
    return [{"name": name, "value": value} for name, value in variables.items()]


def app_from_payload(transport: AsyncTransport, cache: SchemaCache, payload: Any) -> "AsyncApp":
    """The `App` for one Quickbase just made, with its details cached."""
    info = parse(app_info_from_api, payload, "app")
    cache.set(_app_key(info.id), info)
    return AsyncApp(transport, cache, info.id)


class AsyncApp:
    """A Quickbase app. Create one with `qb.app(app_id)`. This makes no network calls."""

    def __init__(self, transport: AsyncTransport, cache: SchemaCache, app_id: str) -> None:
        self._transport = transport
        self._cache = cache
        self._id = app_id

    @property
    def id(self) -> str:
        """The app's ID, as passed to `qb.app()`."""
        return self._id

    def url(self) -> str:
        """Link to the app's home page in Quickbase. This makes no network calls.

        Returns:
            The URL, on the client's realm.
        """
        return app_url(self._transport.realm, self._id)

    def settings_url(self) -> str:
        """Link to the app's settings in Quickbase. This makes no network calls.

        Returns:
            The URL, on the client's realm.
        """
        return app_url(self._transport.realm, self._id, settings=True)

    async def info(self) -> AppInfo:
        """Get the app's metadata, from the client's cache if it's there.

        A role that can't edit the app's structure can still read these, through Quickbase's older
        API, which costs one more request when nothing is cached.

        Returns:
            An `AppInfo`, with the app's `id`, `name`, `description`, `time_zone`,
            `date_format`, and `variables`.

        Raises:
            AuthenticationError: Quickbase doesn't recognize the app ID, or the token can't reach
                it.
        """
        cached = self._cache.get(_app_key(self._id))
        if cached is not None:
            return cached
        try:
            payload = await self._transport.request("GET", f"/apps/{self._id}")
        except PermissionDeniedError as denied:
            try:
                root = await self._transport.xml.call(APP_SCHEMA, self._id)
            except NoLongerAvailableError:
                raise denied from None
            payload = parse(lambda found: app_info_dict(found, self._id), root, "app")
        info = parse(app_info_from_api, payload, "app")
        self._cache.set(_app_key(self._id), info)
        return info

    async def update_info(
        self,
        *,
        name: str | None = None,
        description: str | None = None,
        variables: Mapping[str, str] | None = None,
    ) -> AppInfo:
        """Change the app's name, description, or variables, and return its new details. Anything
        left as None stays as it is.

        Quickbase's API can't change an app's time zone or date format, or delete a variable, so
        those take the app's settings in Quickbase.

        Args:
            name: A new name. Quickbase allows several apps with the same name.
            description: A new description. Empty text clears it.
            variables: Variables to add or change, as `{name: value}`. The app's others stay as
                they are.

        Returns:
            The app's `AppInfo`, with its new settings.

        Raises:
            InvalidValueError: There's nothing to change, `name` is empty, or a variable isn't
                text. Nothing was sent.
            PermissionDeniedError: The token's user can't change this app.
            PolicyRefusedError: The client has a policy, which covers the app's tables. Nothing
                was sent.
        """
        body: dict[str, Any] = {
            **({} if name is None else {"name": require_app_name(name, "change")}),
            **({} if description is None else {"description": description}),
            **({} if not variables else {"variables": app_variables(variables)}),
        }
        if not body:
            raise InvalidValueError("update_info() needs at least one setting to change.")
        payload = await self._transport.request("POST", f"/apps/{self._id}", json=body)
        info = parse(app_info_from_api, payload, "app")
        self._cache.set(_app_key(self._id), info)
        return info

    async def tables(self, *, refresh: bool = False) -> list[TableInfo]:
        """List the app's tables, from the cache unless `refresh` is set.

        Args:
            refresh: Ask Quickbase instead of using the client's cache, which keeps metadata for
                five minutes by default. A change made through this client updates the cache, so
                this is for changes made elsewhere, such as in the Quickbase interface.

        Returns:
            A `TableInfo` for each table the token can see.

        Raises:
            AuthenticationError: Quickbase doesn't recognize the app ID. It answers with a 401
                here, rather than a 404.
        """
        key = f"tables:{self._id}"
        cached = None if refresh else self._cache.get(key)
        if cached is not None:
            return list(cached)
        payload = await self._transport.request("GET", "/tables", params={"appId": self._id})
        tables = parse(
            lambda rows: tuple(table_info_from_api(row) for row in rows), payload, "tables"
        )
        self._cache.set(key, tables)
        return list(tables)

    async def roles(self, *, refresh: bool = False) -> list[Role]:
        """List the app's roles, from the cache unless `refresh` is set.

        A role that isn't an administrator can list these too, through Quickbase's older API,
        which costs one more request when nothing is cached. Quickbase has no API for reading or
        changing what a role can do.

        Args:
            refresh: Ask Quickbase instead of using the client's cache, which keeps metadata for
                five minutes by default. A change made through this client updates the cache, so
                this is for changes made elsewhere, such as in the Quickbase interface.

        Returns:
            A `Role` for each role in the app.
        """
        key = f"roles:{self._id}"
        cached = None if refresh else self._cache.get(key)
        if cached is not None:
            return list(cached)
        try:
            payload = await self._transport.request("GET", f"/apps/{self._id}/roles")
        except PermissionDeniedError as denied:
            try:
                root = await self._transport.xml.call(ROLE_INFO, self._id)
            except NoLongerAvailableError:
                raise denied from None
            roles = parse(roles_from_xml, root, "roles")
        else:
            roles = parse(lambda rows: tuple(role_from_api(row) for row in rows), payload, "roles")
        self._cache.set(key, roles)
        return list(roles)

    async def members(self) -> list[AppMember]:
        """List the users and groups who hold a role in the app, with their last access.

        Returns:
            An `AppMember` for each user or group.

        Raises:
            PermissionDeniedError: The token isn't an administrator's.
            ConfigurationError: The realm isn't on `quickbase.com` or `quickbase.eu`, or the client
                has a custom `base_url`. Nothing was sent.
            PolicyRefusedError: The client has a policy. Nothing was sent.
        """
        root = await self._transport.xml.call(USER_ROLES, self._id)
        return parse(members_from_xml, root, "members")

    async def member_roles(
        self, member_id: str | None = None, *, include_groups: bool = True
    ) -> list[MemberRole]:
        """List one user's roles in the app, for the token's own user by default.

        Args:
            member_id: The user's ID, from `members()` or `find_user()`. Only an administrator can
                ask about someone else.
            include_groups: Include roles the user has through a group, and say how each was
                assigned.

        Returns:
            A `MemberRole` for each role.

        Raises:
            PermissionDeniedError: The token isn't an administrator's, and `member_id` is someone
                else's.
            ConfigurationError: The realm isn't on `quickbase.com` or `quickbase.eu`, or the client
                has a custom `base_url`. Nothing was sent.
            PolicyRefusedError: The client has a policy. Nothing was sent.
        """
        fields: dict[str, str | int] = {"inclgrps": 1} if include_groups else {}
        if member_id is not None:
            fields["userid"] = member_id
        root = await self._transport.xml.call(USER_ROLE, self._id, fields)
        return parse(member_roles_from_xml, root, "member roles")

    async def _change_roles(
        self, method: str, rows: list[dict[str, Any]], what: str
    ) -> RoleAssignmentResult:
        payload = await self._transport.request(method, f"/app/{self._id}/trustees", json=rows)
        result = parse(role_change_result_from_api, payload, "role change")
        if result.failed:
            error = WriteError(
                f"{len(result.failed)} of {len(rows)} role {what} failed, and "
                f"{len(result.changed)} succeeded: {result.failed[0].error}",
                result=result,
            )
            error._changed = bool(result.changed)  # pyright: ignore[reportPrivateUsage]
            raise error
        return result

    async def create_role_assignments(
        self, assignments: Sequence[RoleAssignment]
    ) -> RoleAssignmentResult:
        """Give users or groups a role, on top of any they hold.

        Don't retry this automatically, as Quickbase reports a role someone already has as a
        failure.

        Args:
            assignments: The `RoleAssignment`s to add.

        Returns:
            A `RoleAssignmentResult`.

        Raises:
            InvalidValueError: `assignments` is empty or isn't made of `RoleAssignment`s. Nothing
                was sent.
            WriteError: Some failed, and the rest may have been made. Its `result` says which.
            PermissionDeniedError: The token isn't an administrator's.
            PolicyRefusedError: The client has a policy, which can't allow this. Nothing was sent.
        """
        rows = [_assignment_row(item) for item in _batch(assignments, RoleAssignment)]
        return await self._change_roles("POST", rows, "additions")

    async def delete_role_assignments(
        self, assignments: Sequence[RoleAssignment]
    ) -> RoleAssignmentResult:
        """Take roles away from users or groups.

        Args:
            assignments: The `RoleAssignment`s to remove.

        Returns:
            A `RoleAssignmentResult`.

        Raises:
            InvalidValueError: `assignments` is empty or isn't made of `RoleAssignment`s. Nothing
                was sent.
            WriteError: Some failed, and the rest may have been made. Its `result` says which.
            PermissionDeniedError: The token isn't an administrator's.
            PolicyRefusedError: The client has a policy, which can't allow this. Nothing was sent.
        """
        rows = [_assignment_row(item) for item in _batch(assignments, RoleAssignment)]
        return await self._change_roles("DELETE", rows, "removals")

    async def update_role_assignments(
        self, changes: Sequence[RoleAssignmentUpdate]
    ) -> RoleAssignmentResult:
        """Move users or groups from one role to another.

        Args:
            changes: The `RoleAssignmentUpdate`s to make.

        Returns:
            A `RoleAssignmentResult`.

        Raises:
            InvalidValueError: `changes` is empty or isn't made of `RoleAssignmentUpdate`s. Nothing
                was sent.
            WriteError: Some failed, and the rest may have been made. Its `result` says which.
            PermissionDeniedError: The token isn't an administrator's.
            PolicyRefusedError: The client has a policy, which can't allow this. Nothing was sent.
        """
        rows = [
            {
                "id": _member(item.member_id),
                "roleId": _role(item.to_role_id),
                "oldRoleId": _role(item.from_role_id),
                "type": _kind(item.kind),
            }
            for item in _batch(changes, RoleAssignmentUpdate)
        ]
        return await self._change_roles("PATCH", rows, "changes")

    async def code_pages(self) -> list[CodePageInfo]:
        """List the app's pages: its code pages and its home pages.

        Quickbase doesn't document the call behind this, so it's the method most likely to stop
        working. `code_page()` reads and writes by name without it.

        Returns:
            A `CodePageInfo` for each page.

        Raises:
            PolicyRefusedError: The client's policy doesn't allow code pages. Nothing was sent.
            ConfigurationError: The realm isn't on `quickbase.com` or `quickbase.eu`, or the client
                has a custom `base_url`. Nothing was sent.
        """
        root = await self._transport.xml.call(LIST_PAGES, self._id)
        return parse(pages_from_xml, root, "code pages")

    def code_page(self, name_or_id: str | int) -> "AsyncCodePage":
        """Get a code page by name or ID. This makes no network calls.

        A name is text and an ID is a whole number, so `"12"` is a page named `12`.

        Args:
            name_or_id: The page's name, such as `report.html`, or its ID.

        Returns:
            A `CodePage`.

        Raises:
            InvalidValueError: `name_or_id` is neither a name nor an ID.
        """
        return AsyncCodePage(self._transport, self._id, check_ref(name_or_id))

    async def triggers(self) -> list[AppTrigger]:
        """List the app's webhooks, Quickbase actions, notifications, subscriptions, reminders,
        and the automations that records trigger.

        Quickbase leaves out scheduled automations, and doesn't say which changes set each one
        off. With a policy, only events on tables it shows are listed, without their owners.

        Returns:
            An `AppTrigger` for each, active or not.

        Raises:
            PermissionDeniedError: The token isn't an administrator's.
        """
        payload = await self._transport.request("GET", f"/apps/{self._id}/events")
        return parse(lambda rows: [app_trigger_from_api(row) for row in rows], payload, "triggers")

    async def ensure_table(
        self,
        name: str,
        *,
        description: str | None = None,
        single_record_name: str | None = None,
        plural_record_name: str | None = None,
    ) -> "AsyncTable":
        """Return the table with this name, creating it if it doesn't exist.

        This makes a setup script safe to run again. An existing table isn't changed.

        Args:
            name: The table's name, ignoring case when looking for an existing table.
            description: The new table's description.
            single_record_name: What the new table calls one record, such as `Project`.
            plural_record_name: What the new table calls several records, such as `Projects`.

        Returns:
            A `Table` for the existing or new table.

        Raises:
            AuthenticationError: Quickbase doesn't recognize the app ID, or the token can't reach
                it.
            BadRequestError: Quickbase refused to create the table.
            PolicyRefusedError: The client's policy doesn't allow creating a table. Nothing was
                created.
        """
        tables = await self.tables(refresh=True)
        for item in tables:
            if item.name.casefold() == name.casefold():
                return self.table(item.id)
        return await self.create_table(
            name,
            description=description,
            single_record_name=single_record_name,
            plural_record_name=plural_record_name,
        )

    async def create_table(
        self,
        name: str,
        *,
        description: str | None = None,
        single_record_name: str | None = None,
        plural_record_name: str | None = None,
    ) -> "AsyncTable":
        """Create a table and return it.

        Args:
            name: The table's name.
            description: The table's description.
            single_record_name: What the table calls one record, such as `Project`.
            plural_record_name: What the table calls several records, such as `Projects`.

        Returns:
            A `Table` for the new table.

        Raises:
            BadRequestError: The app already has a table with this name.
        """
        optional = {
            "description": description,
            "singleRecordName": single_record_name,
            "pluralRecordName": plural_record_name,
        }
        body = {"name": name, **{k: v for k, v in optional.items() if v is not None}}
        payload = await self._transport.request(
            "POST", "/tables", params={"appId": self._id}, json=body
        )
        self._cache.delete(f"tables:{self._id}")
        table_id = parse(lambda data: table_info_from_api(data).id, payload, "table")
        self._transport.table_created(table_id, name)
        return self.table(table_id)

    async def copy(
        self,
        name: str,
        *,
        description: str | None = None,
        keep_data: bool = False,
        keep_files: bool = False,
        keep_users: bool = False,
        assign_token: bool = True,
    ) -> "AsyncApp":
        """Copy this app, with the same tables, fields, reports, and forms, and return the copy.

        Args:
            name: The copy's name. Quickbase allows several apps with the same name.
            description: The copy's description.
            keep_data: Copy the records too.
            keep_files: With `keep_data`, copy file attachments too.
            keep_users: Give the copy's users the roles they have here. Otherwise the roles are
                copied without anyone in them.
            assign_token: Let this client's token reach the copy, which a token limited to some
                apps can't otherwise do.

        Returns:
            An `App` for the copy.

        Raises:
            InvalidValueError: `name` is empty. Nothing was sent.
            PermissionDeniedError: The token's user can't copy this app.
            PolicyRefusedError: The client has a policy, which covers one app. Nothing was sent.
        """
        body = {
            "name": require_app_name(name, "copy"),
            **({} if description is None else {"description": description}),
            "properties": {
                "keepData": keep_data,
                "excludeFiles": not keep_files,
                "usersAndRoles": keep_users,
                "assignUserToken": assign_token,
            },
        }
        payload = await self._transport.request("POST", f"/apps/{self._id}/copy", json=body)
        return app_from_payload(self._transport, self._cache, payload)

    async def drop(self, *, confirm: str) -> None:
        """Delete this app, with all its tables and records. Quickbase can't undo this.

        Args:
            confirm: The app's exact name, so a wrong variable can't delete the wrong app.

        Raises:
            InvalidValueError: `confirm` isn't the app's exact name. Nothing was sent.
            PermissionDeniedError: The token's user can't delete this app.
            PolicyRefusedError: The client has a policy, which covers one app. Nothing was sent.
        """
        path = f"/apps/{self._id}"
        self._transport.check_write("DELETE", path, json={"name": confirm})
        info = await self.info()
        if confirm != info.name:
            raise InvalidValueError(
                f"Not deleting app {info.name!r}: confirm must be its exact name."
            )
        await self._transport.request("DELETE", path, json={"name": info.name})
        # Everything cached could belong to this app, and none of it is worth sorting out.
        self._cache.clear()

    async def preview_schema_changes(self, changes: Sequence[SchemaChange]) -> SchemaPlan:
        """Work out what schema changes would do, without making them.

        Each change is compared with the app as it is now, in order, so a later one can use a
        table or field an earlier one makes. The plan says what each would set, what else it
        would do or affect, such as records that lose a deleted field's values, and anything that
        stops it, including the client's own limits. A change the app already has counts as
        done, so planning again after a failed apply shows only what's left.

        This only reads. It may count records, and look for duplicates before making a field
        unique, reading up to 10,000 records.

        Args:
            changes: The changes, such as `CreateField(table="Tasks", label="Due", type="date")`.

        Returns:
            A `SchemaPlan`, for `apply_schema_changes()`.

        Raises:
            InvalidValueError: `changes` is empty. Nothing was read.
        """
        if not changes:
            raise InvalidValueError("preview_schema_changes() needs at least one change.")
        return await AsyncPlanner(self).plan(changes)

    async def apply_schema_changes(self, plan: SchemaPlan) -> SchemaChangeResult:
        """Make the changes in a plan, in order, if they'd still do what the plan says.

        The changes are planned again first, and nothing is sent if that comes out differently or
        finds something stopping them. A plan that only adds things holds while the rest of the app
        changes. One that changes or deletes anything needs the tables it touches to be as they
        were. Quickbase has no way to undo a change, so if one fails,
        the ones before it stay made, and the ones after it aren't attempted.

        Args:
            plan: From `preview_schema_changes()`.

        Returns:
            A `SchemaChangeResult`, with what was made and what was already there.

        Raises:
            SchemaMismatchError: The schema has changed since the plan was made. Nothing was sent.
            InvalidValueError: The plan has blockers, or is for another app. Nothing was sent.
            SchemaChangeError: A change failed. Its `result` says which were made.
        """
        return await apply_plan(self, plan)

    async def operation(
        self, name: AppOperationName, *, max_changes: int = DEFAULT_MAX_CHANGES
    ) -> "AsyncAppOperation":
        """Make a schema or code page operation into a tool for a model, with its JSON Schema.

        `describe_schema` lists the tables and fields the client can read.
        `preview_schema_changes` says what a list of changes would do, without making them, and
        `apply_schema_changes` makes them, but only with the `confirmation` that
        `preview_schema_changes` returned for exactly those changes, within 15 minutes, while the
        schema is as it was then. Show the person each plan before they approve
        it.

        The schema offers only the kinds of change, tables, and field types the client's policy
        allows, and a plan reports anything it would refuse. Give the model a client with a
        policy, so that what it can change and see is limited, and a formula, lookup, or summary
        it adds can only show what it could already read.

        ```python
        plan = await app.operation(
            "preview_schema_changes"
        )
        tool = {
            "name": "plan_changes",
            "input_schema": plan.input_schema,
        }
        result = await plan.run(arguments)
        ```

        `list_code_pages` and `read_code_page` read the app's code pages, and
        `preview_code_page_change` says what writing one would do. `apply_code_page_change` writes
        it, but only with the `confirmation` the preview returned for exactly that page and text,
        while the page is as it was then. A code page runs with the permissions of whoever opens
        it, which no policy limits, so show the person each preview.

        Args:
            name: What the tool does: `describe_schema`, `preview_schema_changes`,
                `apply_schema_changes`, `list_code_pages`, `read_code_page`,
                `preview_code_page_change`, or `apply_code_page_change`.
            max_changes: The most changes one plan may hold.

        Returns:
            An `AppOperation`, with its `input_schema` and `run()`.

        Raises:
            ConfigurationError: `name` isn't an operation, `max_changes` isn't a positive whole
                number, or the client's policy doesn't allow what the operation does.
        """
        if name not in get_args(AppOperationName):
            raise ConfigurationError(
                f"name must be one of: {', '.join(get_args(AppOperationName))}."
            )
        if name in CODE_PAGE_OPERATIONS:
            return AsyncAppOperation(self, name, operation_schema(name, self._transport.policy))
        if type(max_changes) is not int or max_changes < 1:
            raise ConfigurationError("max_changes must be a positive whole number.")
        transport = self._transport
        tables = await self.tables(refresh=True)
        allowed = schema_allowed(tables, transport.policy, app_id=self._id)
        schema = schema_operation_schema(
            name, allowed, max_changes=max_changes, tables=[item.name for item in tables]
        )
        return AsyncAppOperation(self, name, schema, max_changes)

    async def snapshot(self, *, reports_of: Sequence[str] = ()) -> AppSnapshot:
        """Read the app's whole schema once: its tables, their fields, and their relationships.

        `Policy.bind()` takes it in place of the app, so several policies can share one read. It
        asks Quickbase rather than the client's cache, twice for each table, and the async client
        reads a few tables at a time.

        Args:
            reports_of: Tables to read the reports of too, by name or ID. A policy needs those of
                each table whose reports `allow.report()` lists by name.

        Returns:
            An `AppSnapshot`, which stays as it is when the app changes.

        Raises:
            UnknownTableError: `reports_of` names a table the app doesn't have.
            InvalidValueError: `reports_of` is a single string.
        """
        if isinstance(reports_of, str):
            raise InvalidValueError("reports_of takes a list of tables, not a single string.")
        tables = await self.tables(refresh=True)
        wanted = {_known_table(self._id, tables, ref).id for ref in reports_of}
        return await self._read_snapshot(tables, wanted)

    async def _read_snapshot(self, tables: list[TableInfo], reports_of: set[str]) -> AppSnapshot:
        async def read(
            info: TableInfo,
        ) -> tuple[list[Field], list[Relationship] | None, list[ReportInfo]]:
            table = self.table(info.id)
            fields = await table.fields(refresh=True)
            try:
                relationships = await table.relationships(refresh=True)
            except PermissionDeniedError:
                # Only a role that can edit the app's structure may read these.
                relationships = None
            reports = await table.reports(refresh=True) if info.id in reports_of else []
            return fields, relationships, reports

        found = await in_parallel(read, tables)
        by_id = {info.id: item for info, item in zip(tables, found, strict=True)}
        relationships = {
            (item.parent_table_id, item.child_table_id, item.id): item
            for _, listed, _ in found
            for item in listed or ()
        }
        return AppSnapshot(
            app_id=self._id,
            tables=tuple(tables),
            fields={table_id: tuple(fields) for table_id, (fields, _, _) in by_id.items()},
            relationships=tuple(relationships.values()),
            reports={
                table_id: tuple(reports)
                for table_id, (_, _, reports) in by_id.items()
                if table_id in reports_of
            },
            relationships_complete=all(listed is not None for _, listed, _ in found),
        )

    async def _bind_policy(self, policy: Policy) -> BoundPolicy:
        """Read this app's schema, and bind a policy to it. See `Policy.bind()`."""
        tables = await self.tables(refresh=True)
        wanted: set[str] = set()
        for rule in policy.rules:
            if isinstance(rule, PolicyRule) and rule.options.get("reports"):
                for selector in rule.tables or ():
                    found = _find_table(tables, str(selector.values[0]))
                    if found is not None:
                        wanted.add(found.id)
        return bind_snapshot(policy, await self._read_snapshot(tables, wanted))

    def table(self, name_or_id: str) -> "AsyncTable":
        """Get a table in this app by name or ID. It's checked when first used.

        This doesn't contact Quickbase, so a table that doesn't exist raises `UnknownTableError`
        on first use.

        Args:
            name_or_id: The table's name, or its ID.

        Returns:
            A `Table`.
        """
        return AsyncTable(self._transport, self._cache, self, name_or_id)

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self._id!r})"


_LOOKUPS_AT_ONCE = 9
"""The most lookups one request may add. Quickbase's error says 10, but it refuses 10."""


def _same_property(key: str, current: Any, wanted: Any) -> bool:
    """Compare a field's property with what's wanted. Quickbase can reorder a field's choices."""
    if key == "choices":
        return set(current or ()) == set(wanted)
    return current == wanted


def _find_table(tables: Sequence[TableInfo], ref: str) -> TableInfo | None:
    return next((item for item in tables if item.id == ref), None) or next(
        (item for item in tables if item.name == ref), None
    )


def _known_table(app_id: str, tables: Sequence[TableInfo], ref: str) -> TableInfo:
    found = _find_table(tables, ref)
    if found is None:
        close = difflib.get_close_matches(ref, [item.name for item in tables], n=3)
        hint = f" Did you mean {' or '.join(repr(name) for name in close)}?" if close else ""
        raise UnknownTableError(f"App {app_id} has no table {ref!r}.{hint}")
    return found


class AsyncRecordIterator:
    """Yields records from a query, fetching further pages as needed.

    A class rather than an async generator, so stopping early with `break` needs no cleanup.
    """

    def __init__(
        self,
        load_body: Callable[[], Any],
        fetch_page: Callable[[dict[str, Any], int, int], Any],
        page_size: int,
        limit: int | None,
    ) -> None:
        self._load_body = load_body
        self._fetch_page = fetch_page
        self._page_size = page_size
        self._limit = limit
        self._body: dict[str, Any] | None = None
        self._buffer: Iterator[Record] = iter(())
        self._skip: int = 0
        self._yielded: int = 0
        self._done = False
        self._columns: tuple[str, ...] = ()

    def __aiter__(self) -> Self:
        return self

    async def _rest(self) -> list[Record]:
        """Fetch every remaining record."""
        records: list[Record] = []
        async for record in self:
            records.append(record)
        return records

    async def to_csv(
        self, destination: FileLike, *, spreadsheet_safe: bool = True, encoding: str = "utf-8-sig"
    ) -> int:
        """Write the remaining records to a CSV file as they're fetched, with a header row.

        Dates and timestamps are ISO 8601, with a timestamp's offset. A user is their email, or
        their ID if the client's policy hides emails, a file is its latest version's name, and a
        list's values are separated by `;`. `rows_from_file()` reads the file back.

        Args:
            destination: A path, or a file open for writing text.
            spreadsheet_safe: Write text that a spreadsheet would run as a formula, which starts
                with `=`, `+`, `-`, or `@`, with a leading `'`, so opening the file can't run it.
                `rows_from_file()` removes it again.
            encoding: The text encoding for a path. The default writes a byte order mark, which
                Excel needs to read UTF-8.

        Returns:
            How many records were written.
        """
        return await self._write(
            destination, "csv", spreadsheet_safe=spreadsheet_safe, encoding=encoding
        )

    async def to_excel(self, destination: FileLike, *, sheet: str = "Records") -> int:
        """Write the remaining records to an Excel file, with a header row. Needs
        `pyquickbase[excel]`.

        Dates and numbers are Excel's own, and a timestamp is written in UTC, as Excel has no time
        zones. Text is always text, so a value starting with `=` is never a formula. Values are
        written as for `to_csv()`.

        Args:
            destination: A path, or a file open for writing bytes.
            sheet: The worksheet's name.

        Returns:
            How many records were written.
        """
        require_library("openpyxl", "to_excel()")
        return await self._write(destination, "xlsx", sheet=sheet)

    async def _write(
        self,
        destination: FileLike,
        file_kind: FileFormat,
        *,
        spreadsheet_safe: bool = True,
        sheet: str = "Records",
        encoding: str = "utf-8-sig",
    ) -> int:
        writer = RecordWriter(destination, file_kind, spreadsheet_safe=spreadsheet_safe)
        await run_blocking(partial(writer.begin, sheet=sheet, encoding=encoding))
        try:
            batch: list[Record] = []
            async for record in self:
                batch.append(record)
                if len(batch) == WRITE_BATCH:
                    await run_blocking(writer.add_all, batch, self._columns)
                    batch = []
            await run_blocking(writer.add_all, batch, self._columns)
            await run_blocking(writer.header, self._columns)
            await run_blocking(writer.finish)
        except BaseException:
            writer.close()
            raise
        return writer.written

    async def to_pandas(self) -> "pandas.DataFrame":
        """Fetch the remaining records into a pandas DataFrame, with a column for each field.

        A user field holds the user's email, or their ID if the client's policy hides emails, and
        a file field holds the latest version's file name. Needs `pyquickbase[pandas]`.

        Returns:
            A DataFrame, which has the columns even when nothing matched.
        """
        require_library("pandas", "to_pandas()")
        return to_pandas(await self._rest(), self._columns)

    async def to_polars(self) -> "polars.DataFrame":
        """Fetch the remaining records into a polars DataFrame. See `to_pandas()`. Needs
        `pyquickbase[polars]`.

        Returns:
            A DataFrame, which has the columns even when nothing matched.
        """
        require_library("polars", "to_polars()")
        return to_polars(await self._rest(), self._columns)

    async def __anext__(self) -> Record:
        while True:
            record = next(self._buffer, None)
            if record is not None:
                self._yielded += 1
                return record
            if self._done or self._yielded == self._limit:
                raise StopAsyncIteration
            await self._load_next_page()

    async def _load_next_page(self) -> None:
        body = self._body
        if body is None:
            body = self._body = await self._load_body()
        remaining = None if self._limit is None else self._limit - self._yielded
        top = self._page_size if remaining is None else min(self._page_size, remaining)
        page: RecordPage = await self._fetch_page(body, top, self._skip)
        if page.has_more and not page.records:
            raise InvalidResponseError(
                f"Quickbase returned an empty page at {self._skip} of {page.total} records."
            )
        if page.skip != self._skip:
            # Carrying on would return the same records forever.
            raise InvalidResponseError(
                f"Quickbase returned records from {page.skip} when asked to skip {self._skip}."
            )
        self._buffer = iter(page.records)
        self._columns = self._columns or page.columns
        self._skip = page.next_skip
        self._done = not page.has_more


@dataclass(frozen=True, slots=True)
class _FoundParent:
    """The parent table one of a file's columns names records of."""

    column: str
    child: Field
    table: "AsyncTable"
    table_name: str
    parent_field: Field
    key_field_id: int


class AsyncTable:
    """A table in an app. Create one with `app.table("Tasks")`."""

    def __init__(
        self, transport: AsyncTransport, cache: SchemaCache, app: AsyncApp, ref: str
    ) -> None:
        self._transport = transport
        self._cache = cache
        self._app = app
        self._ref = ref

    async def info(self) -> TableInfo:
        """Get the table's metadata, from the client's cache of the app's tables.

        Returns:
            A `TableInfo`, with the table's `id` and `name`.

        Raises:
            UnknownTableError: This app has no such table, even after checking again.
        """
        tables = await self._app.tables()
        found = _find_table(tables, self._ref)
        if found is None:
            # The table may be newer than the cache, so look once more before giving up.
            tables = await self._app.tables(refresh=True)
            found = _find_table(tables, self._ref)
        return found or _known_table(self._app.id, tables, self._ref)

    async def fields(self, *, refresh: bool = False) -> list[Field]:
        """List the table's fields, from the cache unless `refresh` is set.

        Args:
            refresh: Ask Quickbase instead of using the client's cache, which keeps metadata for
                five minutes by default. A change made through this client updates the cache, so
                this is for changes made elsewhere, such as in the Quickbase interface.

        Returns:
            A `Field` for each of the table's fields, including built-in ones like `Record ID#`.

        Raises:
            UnknownTableError: This app has no such table.
        """
        table_id = (await self.info()).id
        key = f"fields:{table_id}"
        cached = None if refresh else self._cache.get(key)
        if cached is not None:
            return list(cached)
        payload = await self._transport.request("GET", "/fields", params={"tableId": table_id})
        fields = parse(lambda rows: tuple(field_from_api(row) for row in rows), payload, "fields")
        self._cache.set(key, fields)
        return list(fields)

    async def field_access(self) -> list[FieldAccess]:
        """List what each of the app's roles may do with each of the table's fields.

        This is each field's own setting, on its Permissions tab in Quickbase. Quickbase has no
        API for the rest of a role: which tables it opens, whether it adds or deletes records, and
        which records it sees. A role with no access to the table still shows `Modify` here.

        Returns:
            A `FieldAccess` for each field and role.

        Raises:
            PermissionDeniedError: The token's role can't edit the app's structure, so Quickbase
                leaves this out.
            PolicyRefusedError: The client's policy allows no schema change on this table. Nothing
                was sent.
            UnknownTableError: This app has no such table.
        """
        table_id = (await self.info()).id
        policy = self._transport.policy
        if policy is not None and not policy._shows_role_access(table_id):  # pyright: ignore[reportPrivateUsage]
            raise PolicyRefusedError(
                PolicyDecision(
                    allowed=False,
                    verb="update_field",
                    reason="Each role's access to fields is only shown to a client that may change "
                    "how the table is built",
                    hint="allow.schema(...)",
                    table=policy._named_table(table_id),  # pyright: ignore[reportPrivateUsage]
                )
            )
        params = {"tableId": table_id, "includeFieldPerms": "true"}
        payload = await self._transport.request("GET", "/fields", params=params)
        found = parse(field_access_from_api, payload, "field access")
        if found is None:
            raise PermissionDeniedError(
                "Quickbase only shows each role's access to fields to someone who can edit the "
                "app's structure."
            )
        return found

    async def relationships(self, *, refresh: bool = False) -> list[Relationship]:
        """List the relationships in which this table is the child. A parent table lists none.

        Args:
            refresh: Ask Quickbase instead of using the client's cache, which keeps metadata for
                five minutes by default. A change made through this client updates the cache, so
                this is for changes made elsewhere, such as in the Quickbase interface.

        Returns:
            A `Relationship` for each parent this table links to, or an empty list.

        Raises:
            UnknownTableError: This app has no such table.
            PermissionDeniedError: The token's role can't edit the app's structure.
        """
        table_id = (await self.info()).id
        key = f"relationships:{table_id}"
        cached = None if refresh else self._cache.get(key)
        if cached is not None:
            return list(cached)
        found: list[Relationship] = []
        while True:
            payload = await self._transport.request(
                "GET", f"/tables/{table_id}/relationships", params={"skip": len(found)}
            )
            page, total = parse(self._parse_relationships, payload, "relationships")
            found.extend(page)
            if not page or len(found) >= total:
                break
        self._cache.set(key, tuple(found))
        return found

    @staticmethod
    def _parse_relationships(payload: Any) -> tuple[list[Relationship], int]:
        rows = [relationship_from_api(row) for row in payload["relationships"]]
        return rows, payload["metadata"]["totalRelationships"]

    async def reports(self, *, refresh: bool = False) -> list[ReportInfo]:
        """List the table's reports, from the cache unless `refresh` is set.

        Args:
            refresh: Ask Quickbase instead of using the client's cache, which keeps metadata for
                five minutes by default. A change made through this client updates the cache, so
                this is for changes made elsewhere, such as in the Quickbase interface.

        Returns:
            A `ReportInfo` for each report, including ones Quickbase can't run through the API,
            whose `incomplete` is true.

        Raises:
            UnknownTableError: This app has no such table.
        """
        table_id = (await self.info()).id
        key = f"reports:{table_id}"
        cached = None if refresh else self._cache.get(key)
        if cached is not None:
            return list(cached)
        payload = await self._transport.request("GET", "/reports", params={"tableId": table_id})
        reports = parse(
            lambda rows: tuple(report_info_from_api(row) for row in rows), payload, "reports"
        )
        self._cache.set(key, reports)
        return list(reports)

    def report(self, name_or_id: str) -> "AsyncReport":
        """Get a report on this table by name or ID. It's checked when first used.

        This doesn't contact Quickbase, so a report that doesn't exist raises
        `UnknownReportError` on first use.

        Args:
            name_or_id: The report's exact name, or its ID, which takes priority over a name.

        Returns:
            A `Report`, for running it or getting its details.
        """
        return AsyncReport(self._transport, self, name_or_id)

    async def url(self) -> str:
        """Link to the table's home page in Quickbase.

        This only contacts Quickbase to look up the table's ID, as any method does, and the
        client's cache usually has it.

        Returns:
            The URL, on the client's realm.

        Raises:
            UnknownTableError: This app has no such table, or the client's policy hides it.
        """
        return await self._page("td")

    async def _page(self, action: str, query: dict[str, int | str] | None = None) -> str:
        table_id = (await self.info()).id
        return table_page(self._transport.realm, self._app.id, table_id, action, query)

    async def new_record_url(self) -> str:
        """Link to the page in Quickbase that adds a record to the table.

        It only contacts Quickbase to look up the table's ID, as `url()` does.

        Returns:
            The URL, on the client's realm.

        Raises:
            UnknownTableError: This app has no such table, or the client's policy hides it.
        """
        return await self._page("nwr")

    async def fields_url(self) -> str:
        """Link to the table's list of fields in Quickbase.

        It only contacts Quickbase to look up the table's ID, as `url()` does.

        Returns:
            The URL, on the client's realm.

        Raises:
            UnknownTableError: This app has no such table, or the client's policy hides it.
        """
        return await self._page("listfields")

    async def relationships_url(self) -> str:
        """Link to the table's relationships in Quickbase.

        It only contacts Quickbase to look up the table's ID, as `url()` does.

        Returns:
            The URL, on the client's realm.

        Raises:
            UnknownTableError: This app has no such table, or the client's policy hides it.
        """
        return await self._page("Relationships")

    async def settings_url(self) -> str:
        """Link to the table's settings in Quickbase, such as its name and key field.

        It only contacts Quickbase to look up the table's ID, as `url()` does.

        Returns:
            The URL, on the client's realm.

        Raises:
            UnknownTableError: This app has no such table, or the client's policy hides it.
        """
        return await self._page("KeyProps")

    async def form_url(self, form_id: int) -> str:
        """Link to the page in Quickbase that edits one of the table's forms.

        The API can't list forms, so this takes the form's ID, the `dfid` in its address in
        Quickbase, and doesn't check that the form exists. It only contacts Quickbase to look up
        the table's ID, as `url()` does.

        Args:
            form_id: The form's ID.

        Returns:
            The URL, on the client's realm.

        Raises:
            InvalidValueError: `form_id` isn't a positive integer.
            UnknownTableError: This app has no such table, or the client's policy hides it.
        """
        require_id("form_id", form_id)
        table_id = (await self.info()).id
        return form_url(self._transport.realm, self._app.id, table_id, form_id)

    async def record_url(self, record_id: int, *, edit: bool = False) -> str:
        """Link to a record's page in Quickbase, for viewing it or editing it.

        This doesn't check that the record exists, so a link to one that doesn't opens an error
        page. It only contacts Quickbase to look up the table's ID, as `url()` does.

        Args:
            record_id: The record's Record ID#.
            edit: Link to the page that edits the record, rather than the one that shows it.

        Returns:
            The URL, on the client's realm.

        Raises:
            InvalidValueError: `record_id` isn't a positive integer.
            UnknownTableError: This app has no such table, or the client's policy hides it.
        """
        require_id("record_id", record_id)
        table_id = (await self.info()).id
        return record_url(self._transport.realm, self._app.id, table_id, record_id, edit=edit)

    async def record_url_template(self, *, edit: bool = False) -> str:
        """Link to any record's page in Quickbase, with `{record_id}` where its ID goes.

        A tool can send this once, rather than a link for each record, and each record's
        `Record ID#` fills it in. The placeholder is text, not part of a working URL, so replace
        it with `template.replace("{record_id}", str(record_id))`. It only contacts Quickbase to
        look up the table's ID, as `url()` does.

        Args:
            edit: Link to the page that edits a record, rather than the one that shows it.

        Returns:
            The URL, on the client's realm, with `{record_id}` for the record's ID.

        Raises:
            UnknownTableError: This app has no such table, or the client's policy hides it.
        """
        table_id = (await self.info()).id
        return record_url_template(self._transport.realm, self._app.id, table_id, edit=edit)

    async def field_url(self, field: FieldRef) -> str:
        """Link to the page in Quickbase that edits a field's settings.

        It only contacts Quickbase to look up the table's and field's IDs, as any method does, and
        the client's cache usually has them.

        Args:
            field: The field, by label or ID.

        Returns:
            The URL, on the client's realm.

        Raises:
            UnknownFieldError: The table has no such field, or the client's policy hides it.
            UnknownTableError: This app has no such table, or the client's policy hides it.
        """
        table_id = (await self.info()).id
        field_id = (await self.resolve_field_ids([field]))[0]
        return field_url(self._transport.realm, self._app.id, table_id, field_id)

    async def compile_where(self, where: WhereExpression | str) -> str:
        """Return a condition as the query text that a query of this table would send.

        Use it to show a person what a query asked for, as Quickbase's own `{6.EX.'Open'}` form.
        This only contacts Quickbase to look up the table's fields, which the client's cache
        usually has.

        Args:
            where: A condition built with `F` or `where_from_dict()`, or a hand-written string,
                which gets checked and returned without outer whitespace.

        Returns:
            The query text.

        Raises:
            UnknownFieldError: The table has no such field, or the client's policy hides it.
            InvalidQueryError: `where` can't be sent as written.
        """
        return await self._with_fields(lambda fields: compile_where(where, FieldIndex(fields)))

    async def _with_fields(self, build: Callable[[list[Field]], T]) -> T:
        try:
            return build(await self.fields())
        except UnknownFieldError:
            # The field may be newer than the cache, so look once more before giving up.
            return build(await self.fields(refresh=True))

    async def _query_body(
        self,
        where: WhereExpression | str | None,
        select: FieldRefs | None,
        order_by: FieldRefs | None,
    ) -> dict[str, Any]:
        table_id = (await self.info()).id
        return await self._with_fields(
            lambda fields: build_query_body(
                table_id, fields, where=where, select=select, order_by=order_by
            )
        )

    async def _fetch_page(
        self, body: dict[str, Any], top: int, skip: int, *, summarizing: bool = False
    ) -> RecordPage:
        payload = await self._transport.request(
            "POST",
            "/records/query",
            json={**body, "options": {"top": top, "skip": skip}},
            summarizing=summarizing,
        )
        return parse(page_from_api, payload, "records query")

    async def _fetch_summary_page(self, body: dict[str, Any], top: int, skip: int) -> RecordPage:
        return await self._fetch_page(body, top, skip, summarizing=True)

    async def query_page(
        self,
        *,
        where: WhereExpression | str | None = None,
        select: FieldRefs | None = None,
        order_by: FieldRefs | None = None,
        limit: int = 100,
        skip: int = 0,
    ) -> RecordPage:
        """Fetch one page of records, for controlling paging yourself.

        Args:
            where: A condition built with `F`, or a hand-written string, which gets checked.
            select: The fields to return, by label, ID, or field object. Defaults to the table's
                default fields. Record ID# is always included.
            order_by: The fields to sort by, by label, ID, or field object. Prefix a label with `-`,
                or negate an ID, to sort descending. Without this, records come back in Record ID#
                order.
            limit: The most records to return.
            skip: How many matching records to pass over first. Use the previous page's `next_skip`.

        Returns:
            A `RecordPage` with `records`, `total`, `skip`, `has_more`, and `next_skip`. Skipping
            past the end returns no records rather than raising an error.

        Raises:
            UnknownFieldError: The table has no such field. Nothing was queried.
            InvalidQueryError: An argument can't be sent as written. Nothing was queried.
        """
        _require_positive("limit", limit)
        if skip < 0:
            raise InvalidQueryError("skip can't be negative.")
        body = await self._query_body(where, select, order_by)
        return await self._fetch_page(body, limit, skip)

    def query(
        self,
        *,
        where: WhereExpression | str | None = None,
        select: FieldRefs | None = None,
        order_by: FieldRefs | None = None,
        page_size: int = 1000,
        max_total: int | None = None,
    ) -> AsyncRecordIterator:
        """Iterate over matching records, fetching further pages as needed.

        Args:
            where: A condition built with `F`, or a hand-written string, which gets checked.
            select: The fields to return, by label, ID, or field object. Defaults to the table's
                default fields. Record ID# is always included.
            order_by: The fields to sort by, by label, ID, or field object. Prefix a label with `-`,
                or negate an ID, to sort descending. Without this, records come back in Record ID#
                order.
            page_size: Records to request per call to Quickbase.
            max_total: Stop after this many records in all, across pages.

        Returns:
            An iterator of `Record`, which only contacts Quickbase once you start iterating.

        Raises:
            UnknownFieldError: The table has no such field. Nothing was queried.
            InvalidQueryError: An argument can't be sent as written. Nothing was queried.
                `page_size` and `max_total` raise this right away, and the others on first use.
        """
        _require_positive("page_size", page_size)
        if max_total is not None:
            _require_positive("max_total", max_total)
        return AsyncRecordIterator(
            lambda: self._query_body(where, select, order_by),
            self._fetch_page,
            page_size,
            max_total,
        )

    async def first(
        self,
        *,
        where: WhereExpression | str | None = None,
        select: FieldRefs | None = None,
        order_by: FieldRefs | None = None,
    ) -> Record | None:
        """Get the first matching record, or None if there isn't one.

        Args:
            where: A condition built with `F`, or a hand-written string, which gets checked.
            select: The fields to return, by label, ID, or field object. Defaults to the table's
                default fields.
            order_by: The fields to sort by, which decide which record is first. See `query`.

        Returns:
            The first matching `Record`, or None if nothing matches.

        Raises:
            UnknownFieldError: The table has no such field. Nothing was queried.
            InvalidQueryError: An argument can't be sent as written. Nothing was queried.
        """
        page = await self.query_page(where=where, select=select, order_by=order_by, limit=1)
        return page.records[0] if page.records else None

    async def get(self, record_id: int, *, select: FieldRefs | None = None) -> Record | None:
        """Get a record by its Record ID#, or None if it doesn't exist.

        Args:
            record_id: The record's Record ID#.
            select: The fields to return, by label, ID, or field object. Defaults to the table's
                default fields.

        Returns:
            The `Record`, or None if no record has this ID.

        Raises:
            InvalidValueError: `record_id` isn't a positive integer. Nothing was sent.
            UnknownFieldError: The table has no such field. Nothing was queried.
        """
        require_id("record_id", record_id)
        return await self.first(where=F(RECORD_ID_FIELD) == record_id, select=select)

    async def count(self, where: WhereExpression | str | None = None) -> int:
        """Count the matching records without fetching them.

        Args:
            where: A condition built with `F`, or a hand-written string, which gets checked.
                Defaults to every record.

        Returns:
            The number of matching records.

        Raises:
            UnknownFieldError: The table has no such field. Nothing was queried.
            InvalidQueryError: `where` can't be sent as written. Nothing was queried.
        """
        body = await self._query_body(where, None, None)
        return (await self._fetch_page({**body, "select": [RECORD_ID_FIELD]}, 1, 0)).total

    async def _current_user_defaults(self) -> frozenset[str]:
        """The IDs of the user fields that start with the person who adds the record."""
        return frozenset(str(item.id) for item in await self.fields() if item.default_current_user)

    async def _write(
        self,
        rows: list[dict[str, Any]],
        merge_field_id: int | None,
        batch_size: int,
        timeout: float | None = None,
        *,
        creates: bool = True,
    ) -> WriteResult:
        info = await self.info()
        table_id = info.id
        result = WriteResult()
        # Only a new record can get the broken user, so an update needs no extra requests.
        apart = await self._current_user_defaults() if creates else ()
        for start, end in split_batches(rows, batch_size, apart):
            body: dict[str, Any] = {"to": table_id, "data": rows[start:end]}
            if merge_field_id is not None:
                body["mergeFieldId"] = merge_field_id
            try:
                payload = await self._transport.request(
                    "POST", "/records", json=body, key_field_id=info.key_field_id, timeout=timeout
                )
                rows_sent = end - start if merge_field_id is None else None
                result = parse(
                    partial(merge_write_result, result, offset=start, rows=rows_sent),
                    payload,
                    "write",
                )
            except PermissionDeniedError as exc:
                raise refused_write(exc, result, start) from exc
            except QuickbaseError as exc:
                if start == 0:
                    raise
                raise WriteError(
                    f"Writing stopped at row {start}, after earlier rows were written: {exc}",
                    result=result,
                ) from exc
        if result.failed_rows:
            raise write_failure(result)
        return result

    async def insert(
        self,
        records: "Iterable[Mapping[str | int, Any]] | DataFrame | FileRows",
        *,
        batch_size: int = DEFAULT_BATCH_SIZE,
        timeout: float | None = None,
    ) -> WriteResult:
        """Create records from `{label or ID: value}` dictionaries. It never changes existing ones.

        So it refuses a table whose key field isn't `Record ID#`, where Quickbase would change the
        record when a row has an existing value in that field. Use `upsert()` on those tables.

        Args:
            records: The records to create, as `{label or ID: value}` dictionaries. A value of
                `None` leaves the field empty, but a row needs at least one real value, because
                Quickbase can silently skip a row without one. A pandas or polars DataFrame works
                too, with a column for each field, where a missing value leaves the field empty,
                and so does a file's rows from `rows_from_file()`.
            batch_size: The most records to send in one request.
            timeout: Seconds to allow for each step of each request, instead of the client's
                `timeout`, such as for a large file. It applies with your own `http_client` too.

        Returns:
            A `WriteResult`, whose `row_ids` give each row's new Record ID#.

        Raises:
            InvalidValueError: A row can't be sent, such as one that sets `Record ID#` or has no
                real values, or the table's key field isn't `Record ID#`. Nothing was written.
            UnknownFieldError: A row names a field the table doesn't have. Nothing was written.
            WriteError: A row failed. Other records are still written, and are listed in the error's
                `result`.
        """
        _require_positive("batch_size", batch_size)
        _require_timeout(timeout)
        given = given_rows(records)
        built = await self._with_fields(lambda fields: build_rows(given, FieldIndex(fields)))
        key_field_id = (await self.info()).key_field_id
        if key_field_id not in (None, RECORD_ID_FIELD):
            raise custom_key_refusal(await self._with_fields(FieldIndex), key_field_id)
        refuse_field(built, RECORD_ID_FIELD, "which insert() can't do. Use update() instead")
        refuse_blank_rows(built)
        return await self._write(built, None, batch_size, timeout)

    async def update(
        self,
        records: "Iterable[Mapping[str | int, Any]] | DataFrame | FileRows",
        *,
        batch_size: int = DEFAULT_BATCH_SIZE,
        timeout: float | None = None,
    ) -> WriteResult:
        """Change existing records. Each row must set `Record ID#`.

        A record that doesn't exist is an error rather than being created.

        Args:
            records: The changes, as `{label or ID: value}` dictionaries that each set `Record ID#`.
                Fields left out of a row keep their values, and a value of `None` clears the field.
                A pandas or polars DataFrame works too, with a column for each field, where a
                missing value clears the field, and so does a file's rows from `rows_from_file()`.
            batch_size: The most records to send in one request.
            timeout: Seconds to allow for each step of each request, instead of the client's
                `timeout`, such as for a large file. It applies with your own `http_client` too.

        Returns:
            A `WriteResult`. A record whose values didn't change is in `unchanged_ids`, not
            `updated_ids`.

        Raises:
            InvalidValueError: A row can't be sent, such as one without `Record ID#`. Nothing was
                written.
            UnknownFieldError: A row names a field the table doesn't have. Nothing was written.
            WriteError: A row failed. Other records are still written, and are listed in the error's
                `result`.
        """
        _require_positive("batch_size", batch_size)
        _require_timeout(timeout)
        given = given_rows(records)
        built = await self._with_fields(lambda fields: build_rows(given, FieldIndex(fields)))
        require_field(built, RECORD_ID_FIELD, "so update() can't tell which record to change")
        return await self._write(built, RECORD_ID_FIELD, batch_size, timeout, creates=False)

    async def upsert(
        self,
        records: "Iterable[Mapping[str | int, Any]] | DataFrame | FileRows",
        *,
        merge_on: FieldRef,
        batch_size: int = DEFAULT_BATCH_SIZE,
        timeout: float | None = None,
    ) -> WriteResult:
        """Update the record whose unique `merge_on` field matches, or create one if none does.

        Args:
            records: The records, as `{label or ID: value}` dictionaries that each set `merge_on`.
                Fields left out of a row keep their values on a record that already exists. A
                pandas or polars DataFrame works too, with a column for each field, where a
                missing value leaves the field empty, and so does a file's rows from
                `rows_from_file()`.
            merge_on: The field that identifies a record, by label or ID. Quickbase requires it to
                be marked as unique.
            batch_size: The most records to send in one request.
            timeout: Seconds to allow for each step of each request, instead of the client's
                `timeout`, such as for a large file. It applies with your own `http_client` too.

        Returns:
            A `WriteResult`, with new records in `created_ids`, changed ones in `updated_ids`, and
            ones that already matched in `unchanged_ids`.

        Raises:
            InvalidValueError: A row can't be sent, such as one without `merge_on`. Nothing was
                written.
            UnknownFieldError: `merge_on` or a row names a field the table doesn't have. Nothing was
                written.
            BadRequestError: `merge_on` isn't a unique field. Nothing was written.
            WriteError: A row failed. Other records are still written, and are listed in the error's
                `result`.
        """
        _require_positive("batch_size", batch_size)
        _require_timeout(timeout)
        given = given_rows(records)

        def build(fields: list[Field]) -> tuple[list[dict[str, Any]], int]:
            index = FieldIndex(fields)
            return build_rows(given, index), index.resolve(merge_on).id

        built, merge_field_id = await self._with_fields(build)
        require_field(built, merge_field_id, "the merge_on field")
        refuse_blank_rows(built)
        return await self._write(built, merge_field_id, batch_size, timeout)

    async def delete(self, where: WhereExpression | str) -> int:
        """Delete the matching records and return how many were deleted.

        Args:
            where: A condition built with `F`, or a hand-written string. It's required and is
                checked first, because Quickbase would otherwise treat a lowercase operator as
                "contains" and delete far more than you meant.

        Returns:
            The number of records deleted, which is 0 if none matched.

        Raises:
            InvalidQueryError: `where` can't be sent as written. Nothing was deleted.
            UnknownFieldError: `where` names a field the table doesn't have. Nothing was deleted.
            PolicyRefusedError: The client's policy doesn't allow deleting here, or more records
                match than its `max_records_per_delete`. Nothing was deleted.
        """
        table_id = (await self.info()).id
        clause = await self._with_fields(lambda fields: compile_where(where, FieldIndex(fields)))
        most = self._transport.delete_limit(table_id)
        if most is not None:
            found = await self.count(clause)
            if found > most:
                raise PolicyRefusedError(
                    PolicyDecision(
                        allowed=False,
                        verb="delete",
                        reason=f"{found} records match, and the policy allows deleting at most "
                        f"{most} at once. Narrow the filter",
                        hint="raise allow.delete(..., max_records_per_delete=...)",
                        table=self._transport.policy._named_table(table_id),  # pyright: ignore[reportOptionalMemberAccess, reportPrivateUsage]
                    )
                )
        payload = await self._transport.request(
            "DELETE", "/records", json={"from": table_id, "where": clause}, counted=True
        )
        return parse(lambda data: int(data["numberDeleted"]), payload, "delete")

    async def summarize(
        self,
        group_by: SummaryGroups | None = None,
        *,
        where: WhereExpression | str | None = None,
        sum: FieldRefs | None = None,
        avg: FieldRefs | None = None,
        median: FieldRefs | None = None,
        std_dev: FieldRefs | None = None,
        min: FieldRefs | None = None,
        max: FieldRefs | None = None,
        distinct_count: FieldRefs | None = None,
        compare_periods: bool = False,
        max_records_scanned: int | None = None,
        page_size: int | None = None,
    ) -> list[SummaryRow]:
        """Count, total, and compare records, overall or per group, without a saved report.

        A summary that only counts, with no `group_by` or statistics, asks Quickbase how many
        records match, in one request, and reads none. Any other summary reads every matching
        record, in pages of up to 25,000. Records can change between pages, so on a table in use,
        the result may not match any one moment. A field's values are added exactly, and returned
        as `float`.

        A median keeps every value of its field in memory until the summary ends, so give it
        `max_records_scanned` on a large table.

        Args:
            group_by: The fields to group by, and `Period` for dates. Without this, the result is
                one row for all the matching records.
            where: A condition built with `F` or `where_from_dict()`, or a hand-written string.
            sum: Numeric fields to add up. Empty values are skipped.
            avg: Numeric fields to average. Empty values are skipped.
            median: Numeric fields to find the middle value of. Empty values are skipped.
            std_dev: Numeric fields to find the sample standard deviation of. Empty values are
                skipped.
            min: Numeric, date, timestamp, or time of day fields to find the lowest of.
            max: Numeric, date, timestamp, or time of day fields to find the highest of.
            distinct_count: Fields to count the different values of, such as how many clients
                have records. Empty values are skipped.
            compare_periods: Say how each group changed since the period before, in its
                `change`. `group_by` must have exactly one `Period`, and the other fields in it
                stay the same, so `[Period("Due", "month"), "Owner"]` compares each owner's months.
                A filter that cuts a period short makes that period look smaller.
            max_records_scanned: Raise `SummaryTooLargeError` if more records match than this,
                without reading them. A summary that only counts reads no records, so this doesn't
                limit it. It never returns a partial result. An agent's tool should always set
                this. A client's policy can set a limit of its own, `max_records_scanned`.
            page_size: Records to request per call to Quickbase. By default it's set by the fields
                the summary reads, from 25,000 for one field down to 1,000, so that a page takes
                about 25 MB of memory however wide it is.

        Returns:
            A `SummaryRow` for each group, sorted by the group's values with empty ones last. If
            nothing matches, that's an empty list, or without `group_by`, one row with a `count` of
            0.

        Raises:
            SummaryTooLargeError: More records match than `max_records_scanned`. No records were
                read. It's a `InvalidQueryError`.
            InvalidQueryError: An argument can't be used, such as a text field in `sum`. No
                records were read.
            UnknownFieldError: The table has no such field. No records were read.
            PolicyRefusedError: More records match than the client's policy allows summarizing,
                or it doesn't allow a field. No records were read.
            InvalidResponseError: A value isn't what its field's type says it should be.
        """
        if page_size is not None:
            _require_positive("page_size", page_size)
        if max_records_scanned is not None:
            _require_positive("max_records_scanned", max_records_scanned)
        statistics: dict[StatisticName, FieldRefs | None] = {
            "sum": sum,
            "avg": avg,
            "median": median,
            "std_dev": std_dev,
            "min": min,
            "max": max,
            "distinct_count": distinct_count,
        }
        summary = await self._with_fields(
            lambda fields: Summary(
                fields,
                group_by=group_by,
                statistics=statistics,
                compare_periods=compare_periods,
            )
        )
        if summary.counts_only:
            # Quickbase says how many records match, so counting needs none of them.
            return [SummaryRow(count=await self.count(where))]
        allowed = self._transport.summary_limit((await self.info()).id)
        if max_records_scanned is not None or allowed is not None:
            found = await self.count(where)
            if max_records_scanned is not None and found > max_records_scanned:
                raise SummaryTooLargeError(found, max_records_scanned)
            if allowed is not None and found > allowed:
                raise self._summary_refusal(
                    f"{found} records match, and this client's policy allows summarizing at most "
                    f"{allowed}. Narrow the filter"
                )
        records = AsyncRecordIterator(
            lambda: self._query_body(where, summary.select, None),
            self._fetch_summary_page,
            summary.page_size() if page_size is None else page_size,
            allowed,
        )
        async for record in records:
            summary.add(record)
        if not records._done:  # pyright: ignore[reportPrivateUsage]
            raise self._summary_refusal(
                f"More records matched while summarizing than this client's policy allows, "
                f"{allowed}, so no partial result was returned. Narrow the filter"
            )
        return summary.rows()

    def _summary_refusal(self, reason: str) -> PolicyRefusedError:
        return PolicyRefusedError(
            PolicyDecision(
                allowed=False,
                verb="read",
                reason=reason,
                hint="raise allow.read(..., max_records_scanned=...)",
            )
        )

    async def preview_delete(
        self,
        where: WhereExpression | str,
        *,
        select: FieldRefs | None = None,
        order_by: FieldRefs | None = None,
        limit: int = 100,
    ) -> DeletePreview:
        """Show what `delete()` would delete with the same `where`, without deleting anything.

        This only reads, so it works on a read-only client. Records can change before a delete, so
        it can't promise what the delete will do, and it can't tell whether the token may delete.

        Args:
            where: A condition built with `F`, or a hand-written string, checked as `delete()`
                checks it. It's required, so that leaving it out can't look like a safe preview.
            select: The fields to return. Defaults to the table's default fields.
            order_by: Which matching records come first. See `query`.
            limit: The most records to return. `total` still counts every match.

        Returns:
            A `DeletePreview`: a page whose `total` is how many records would be deleted, and
            whose `triggers` are what deleting them may set off.

        Raises:
            InvalidQueryError: `where` can't be sent as written, or is None. Nothing was queried.
            UnknownFieldError: The table has no such field. Nothing was queried.
        """
        if where is None:  # pyright: ignore[reportUnnecessaryComparison]
            raise InvalidQueryError("preview_delete() needs where, as delete() does.")
        page = await self.query_page(where=where, select=select, order_by=order_by, limit=limit)
        return extend(page, DeletePreview, triggers=await self._change_events())

    async def preview_update(
        self, records: "Iterable[Mapping[str | int, Any]] | DataFrame | FileRows"
    ) -> UpdatePreview:
        """Show what `update()` would change with the same records, without changing anything.

        This only reads, so it works on a read-only client. Records can change before an update, so
        it can't promise what the update will do. It also can't tell whether Quickbase will accept
        a value, such as a role that can't edit a field, or one of the table's data rules.

        Args:
            records: The records you'd pass to `update()`. If a record is in several of them, a
                later one wins. `Record ID#` must be a positive integer here, even as a string
                works in `update()`. A DataFrame or a file's rows work too, as for `update()`.

        Returns:
            An `UpdatePreview`, with `changes`, `unchanged_ids`, `missing_ids`, and the `triggers`
            the update may set off. A value counts as a change whenever the comparison isn't
            certain, so `update()` may report a listed record as unchanged. A file upload is
            always a change.

        Raises:
            InvalidValueError: A row can't be sent, such as one without `Record ID#`. Nothing was
                read.
            UnknownFieldError: A row names a field the table doesn't have. Nothing was read.
        """
        given = given_rows(records)
        built = await self._with_fields(lambda fields: build_rows(given, FieldIndex(fields)))
        require_field(built, RECORD_ID_FIELD, "so preview_update() can't tell which record")
        merged = merge_rows(built)
        current: dict[int, Record] = {}
        limit = self._transport.record_limit((await self.info()).id)
        for ids in id_batches(list(merged), limit):
            select = sorted({field_id for record_id in ids for field_id in merged[record_id]})
            page = await self.query_page(
                where=F(RECORD_ID_FIELD).is_in(ids), select=select, limit=len(ids)
            )
            current.update({record.id: record for record in page.records})
        preview = build_update_preview(merged, current, FieldIndex(await self.fields()))
        return replace(preview, triggers=await self._change_events())

    async def preview_insert(
        self, records: "Iterable[Mapping[str | int, Any]] | DataFrame | FileRows"
    ) -> InsertPreview:
        """Show what `insert()` would create with the same records, without creating anything.

        It reads only the table's fields and the triggers the insert may set off, so it works on a
        read-only client. It refuses what `insert()` refuses, so a preview never shows records an
        insert couldn't create. It can't tell whether Quickbase will accept a value, such as a
        duplicate in a unique field, or one of the table's data rules.

        Args:
            records: The records you'd pass to `insert()`. A DataFrame or a file's rows work too.

        Returns:
            An `InsertPreview`, with each new record's `fields` and the `triggers` the insert may
            set off.

        Raises:
            InvalidValueError: A row can't be sent, such as one that sets `Record ID#` or has no
                real values, or the table's key field isn't `Record ID#`. Nothing was read.
            UnknownFieldError: A row names a field the table doesn't have. Nothing was read.
        """
        given = given_rows(records)
        index = await self._with_fields(FieldIndex)
        built = build_rows(given, index)
        key_field_id = (await self.info()).key_field_id
        if key_field_id not in (None, RECORD_ID_FIELD):
            raise custom_key_refusal(index, key_field_id)
        refuse_field(built, RECORD_ID_FIELD, "which insert() can't do. Use update() instead")
        refuse_blank_rows(built)
        preview = build_insert_preview(built, index)
        return replace(preview, triggers=await self._change_events())

    async def preview_upsert(
        self,
        records: "Iterable[Mapping[str | int, Any]] | DataFrame | FileRows",
        *,
        merge_on: FieldRef,
    ) -> UpsertPreview:
        """Show what `upsert()` would do with the same records, without changing anything.

        It finds the record each row's `merge_on` value matches, as Quickbase would, and compares
        the row with it as `preview_update()` does, or shows it as a new record when none matches.
        Rows with the same `merge_on` value are combined, a later row winning for a field. It only
        reads, so it works on a read-only client. Records can change before an upsert, so it can't
        promise what the upsert will do.

        Args:
            records: The records you'd pass to `upsert()`. A DataFrame or a file's rows work too.
            merge_on: The field you'd pass to `upsert()`, by label or ID. It must be unique.

        Returns:
            An `UpsertPreview`, with the records it would create in `created`, the ones it would
            change in `changes`, ones that already hold the values in `unchanged_ids`, and the
            `triggers` the upsert may set off. A value counts as a change whenever the comparison
            isn't certain.

        Raises:
            InvalidValueError: A row can't be sent, such as one without `merge_on`, or `merge_on`
                isn't a unique field. Nothing was read.
            UnknownFieldError: `merge_on` or a row names a field the table doesn't have. Nothing
                was read.
        """
        given = given_rows(records)
        index = await self._with_fields(FieldIndex)
        built = build_rows(given, index)
        key_field = index.resolve(merge_on)
        if not key_field.unique:
            raise InvalidValueError(
                f"merge_on must be a unique field, and {key_field.label!r} isn't, so Quickbase "
                "would refuse the upsert."
            )
        require_field(built, key_field.id, "the merge_on field")
        refuse_blank_rows(built)
        merged = merge_by_key(built, key_field.id)
        keys = [row[key_field.id] for row in merged]
        current: list[Record] = []
        limit = self._transport.record_limit((await self.info()).id)
        select = sorted({field_id for row in merged for field_id in row} | {RECORD_ID_FIELD})
        for batch in id_batches(keys, limit):
            page = await self.query_page(
                where=F(key_field.id).is_in(batch), select=select, limit=len(batch)
            )
            current.extend(page.records)
        preview = build_upsert_preview(merged, current, key_field.id, index)
        return replace(preview, triggers=await self._change_events())

    async def rows_from_file(
        self,
        source: FileLike,
        *,
        columns: ColumnMap | None = None,
        skip_read_only: bool = False,
        format: FileFormat | None = None,
        sheet: str | None = None,
        time_zone: tzinfo = UTC,
        date_format: str | None = None,
        datetime_format: str | None = None,
        encoding: str = "utf-8-sig",
        delimiter: str | None = None,
        max_rows: int | None = None,
        max_unzipped_bytes: int | None = DEFAULT_MAX_UNZIPPED_BYTES,
    ) -> FileRows:
        """Read a CSV or Excel file's rows, converting each value for its field, to write them.

        The first row names each column's field, by label. Each value is converted by its field's
        type, from text such as `1,234.5`, `45%` for a percent, `yes`, `2027-01-15`, or a user's
        email, or from Excel's own dates and numbers. A value that can't be converted is an error
        with its row and column, and nothing is written while there are any. Quickbase would
        otherwise empty a number field given text it can't read, without an error.

        It reads the whole file into memory, and contacts Quickbase only for the table's fields, and
        to find parents for a `ParentMatch`. A value that finds no parent is an error too.
        The async client reads it on a worker thread, so a large file doesn't stop the event loop.

        ```python
        rows = await tasks.rows_from_file("tasks.csv")
        for error in rows.failed_rows:
            print(error)
        await tasks.insert(rows)
        ```

        Args:
            source: A path, or an open file: text for CSV, and binary for Excel.
            columns: Which field each column goes in, by label or ID, or None to skip a column,
                such as `{"Task": "Title", "Notes": None}`. Other columns go in the field with
                their exact name. A `ParentMatch` links each row to the parent whose unique field
                holds the column's value, such as an ID from another system.
            skip_read_only: Skip columns for fields that can't be written, such as formulas and
                Date Created, instead of raising an error, as a file from `to_csv()` has them.
            format: `csv` or `xlsx`. By default it's `xlsx` for an `.xlsx` or `.xlsm` path or a
                binary file, and `csv` otherwise.
            sheet: For Excel, the worksheet's name. Defaults to the first.
            time_zone: The time zone of a timestamp without one, such as one from Excel.
            date_format: How dates are written, for `datetime.strptime()`, such as `%m/%d/%Y`.
                Defaults to ISO 8601, `2027-01-15`.
            datetime_format: How timestamps are written, as for `date_format`. Defaults to ISO
                8601.
            encoding: A CSV path's text encoding. The default also reads UTF-8 that starts with a
                byte order mark, as Excel writes it.
            delimiter: What separates a CSV's values. Defaults to a tab for a `.tsv` or `.tab`
                path, and a comma otherwise.
            max_rows: The most rows with values to read, or None for no limit. Set this for a
                file you didn't make, as reading stops at the limit. Blank rows don't count.
            max_unzipped_bytes: The most an Excel file may unpack to, or None for no limit. It's
                a zip, so a small file can unpack to something huge.

        Returns:
            A `FileRows`, with the `rows` to write, each one's row number, and every error.

        Raises:
            FileTooLargeError: The file is over `max_rows` or `max_unzipped_bytes`.
            InvalidValueError: The file can't be read as a table: it has no header row, names a
                column twice, has a column that isn't a field, or writes a field that can't be
                written. Fix these before anything else. Or a `ParentMatch` names a field that
                doesn't link to a parent table in this app, or a parent's field that isn't unique.
            UnknownFieldError: A `ParentMatch` names a field its table doesn't have.
        """
        check_read_limits(max_rows, max_unzipped_bytes)
        file_kind = file_format(source, format)
        matches = [
            await self._parent_of(column, wanted)
            for column, wanted in (columns or {}).items()
            if isinstance(wanted, ParentMatch)
        ]
        fields = await self.fields()

        def parse() -> FileRows:
            cells = file_cells(
                source,
                file_kind,
                sheet=sheet,
                encoding=encoding,
                delimiter=delimiter,
                max_unzipped_bytes=max_unzipped_bytes,
            )
            return read_rows(
                cells,
                fields,
                columns=columns,
                skip_read_only=skip_read_only,
                time_zone=time_zone,
                date_format=date_format,
                datetime_format=datetime_format,
                max_rows=max_rows,
                parent_fields={match.column: match.parent_field for match in matches},
            )

        rows = await run_blocking(parse)
        if not matches:
            return rows
        return link_parents(rows, [await self._parent_keys(match, rows) for match in matches])

    async def _parent_of(self, column: str, wanted: ParentMatch) -> "_FoundParent":
        """The parent table a file's column names records of, checked before the file is read."""
        child = await self._with_fields(lambda fields: FieldIndex(fields).resolve(wanted.field))
        link = next(
            (
                item
                for item in await self.relationships()
                if item.foreign_key_field_id == child.id and not item.cross_app
            ),
            None,
        )
        if link is None:
            raise InvalidValueError(
                f"{child.label!r} doesn't link to a parent table in this app, so column "
                f"{column!r} can't be matched to one."
            )
        table = self._app.table(link.parent_table_id)
        info = await table.info()
        item = await table._with_fields(
            lambda fields: FieldIndex(fields).resolve(wanted.parent_field)
        )
        key_field_id = info.key_field_id or RECORD_ID_FIELD
        if not item.unique and item.id not in (RECORD_ID_FIELD, key_field_id):
            raise InvalidValueError(
                f"{item.label!r} on {info.name} isn't a unique field, so a value could mean more "
                "than one record. Make it unique first."
            )
        if not can_match_parents(item):
            raise InvalidValueError(
                f"{item.label!r} on {info.name} is a {item.type} field, which a file's rows can't "
                "be matched by. Use a text or number field."
            )
        return _FoundParent(column, child, table, info.name, item, key_field_id)

    async def _parent_keys(self, match: "_FoundParent", rows: FileRows) -> ParentKeys:
        """The key of every parent the rows name, read a batch at a time."""
        label = match.child.label
        wanted = list(dict.fromkeys(row[label] for row in rows if row.get(label) is not None))
        found: list[tuple[Any, Any]] = []
        limit = self._transport.record_limit((await match.table.info()).id)
        select = sorted({match.parent_field.id, match.key_field_id})
        for batch in id_batches(wanted, limit):
            where = F(match.parent_field.id).is_in(batch)
            async for record in match.table.query(where=where, select=select):
                found.append((record[match.parent_field.id], record[match.key_field_id]))
        return ParentKeys(match.column, label, match.table_name, match.parent_field.label, found)

    async def triggers(self) -> list[AppTrigger]:
        """List the webhooks, Quickbase actions, notifications, subscriptions, reminders, and
        record-triggered automations that watch this table. See `App.triggers()`.

        Returns:
            An `AppTrigger` for each, active or not.

        Raises:
            PermissionDeniedError: The token isn't an administrator's.
        """
        table_id = (await self.info()).id
        return [item for item in await self._app.triggers() if item.table_id == table_id]

    async def _change_events(self) -> tuple[AppTrigger, ...] | None:
        """The active events on this table that changing records may set off, for a preview, or
        None if they can't be read, which shouldn't stop the preview."""
        try:
            found = await self.triggers()
        except (APIError, InvalidResponseError, PolicyRefusedError):
            return None
        return tuple(item for item in found if item.active and item.runs_on_changes)

    async def field_usage(
        self, fields: FieldRef | Sequence[FieldRef] | None = None
    ) -> list[FieldUsage]:
        """Say where fields are used, such as in reports, forms, formulas, and pipelines.

        These are the counts on each field's Usage page in Quickbase, which help to judge what
        deleting or changing a field would break.

        Args:
            fields: One field or a list of them, by label or ID. Defaults to every field.

        Returns:
            A `FieldUsage` for each field, in the order asked for, or the table's order.

        Raises:
            UnknownFieldError: A field doesn't exist. Nothing was read.
            PermissionDeniedError: The token isn't an administrator's.
        """
        table_id = (await self.info()).id
        if fields is None:
            wanted = [item.id for item in await self.fields()]
            # One request usually covers the table. Ask for any it left out one by one, which
            # also covers a table larger than one response.
            found = {item.field_id: item for item in await self._usage(table_id)}
        else:
            refs = [fields] if isinstance(fields, str | int) else list(fields)
            wanted = await self.resolve_field_ids(refs)
            found = {}
        for field_id in wanted:
            if field_id not in found:
                for item in await self._usage(table_id, field_id):
                    found[item.field_id] = item
        return [found[field_id] for field_id in wanted if field_id in found]

    async def _usage(self, table_id: str, field_id: int | None = None) -> list[FieldUsage]:
        path = "/fields/usage" if field_id is None else f"/fields/usage/{field_id}"
        payload = await self._transport.request("GET", path, params={"tableId": table_id})
        return parse(
            lambda rows: [field_usage_from_api(row) for row in rows], payload, "field usage"
        )

    async def run_formula(self, formula: str, *, record_id: int | None = None) -> FormulaResult:
        """Run a formula against this table, without saving it.

        Don't run formula text you don't control: a formula can read other tables, whichever
        table you run it on.

        Args:
            formula: The formula's text, in Quickbase's formula language. It can't be blank.
            record_id: The record whose values the formula reads. It's required if the formula
                uses fields.

        Returns:
            A `FormulaResult`. Its `value` is the result as a Python value where that's safe,
            and `text` is exactly what Quickbase sent.

        Raises:
            InvalidValueError: `formula` is blank, or `record_id` isn't a positive integer.
                Nothing was sent.
            BadRequestError: Quickbase can't run the formula, and its message says why.
            NotFoundError: The record doesn't exist.
        """
        require_formula(formula)
        if record_id is not None:
            require_id("record_id", record_id)
        body: dict[str, Any] = {"formula": formula, "from": (await self.info()).id}
        if record_id is not None:
            body["rid"] = record_id
        payload = await self._transport.request("POST", "/formula/run", json=body)
        return parse(formula_result_from_api, payload, "formula")

    async def _file_path(self, record_id: int, field: FieldRef, version: int) -> str:
        require_id("record_id", record_id)
        table_id = (await self.info()).id

        def resolve(fields: list[Field]) -> int:
            item = FieldIndex(fields).resolve(field)
            require_file_field(item)
            return item.id

        field_id = await self._with_fields(resolve)
        return f"/files/{table_id}/{record_id}/{field_id}/{version}"

    async def download_file(
        self,
        record_id: int,
        field: FieldRef,
        *,
        version: int | None = None,
        timeout: float | None = None,
    ) -> FileDownload:
        """Download a file from a record, by default its latest version.

        Quickbase keeps a limited number of versions, so an older one may be gone.

        Args:
            record_id: The Record ID# of the record that holds the file.
            field: The file attachment field, by label or ID.
            version: The version to download, starting at 1. Defaults to the latest.
            timeout: Seconds to allow for each step of the request, instead of the client's
                `timeout`, such as for a large file. It applies with your own `http_client` too.

        Returns:
            A `FileDownload`, with the file's `name`, `data`, and `content_type`. Don't trust
            `name` as a path, or `content_type` as a description of what's in the file.

        Raises:
            InvalidValueError: `record_id` or `version` isn't a positive integer, `timeout` isn't
                a positive number, or `field` isn't a file attachment field. Nothing was sent.
            UnknownFieldError: The table has no such field. Nothing was sent.
            NotFoundError: The record, version, or file doesn't exist.
        """
        _require_timeout(timeout)
        if version is not None:
            require_id("version", version)
        # Version 0 means the latest to Quickbase.
        path = await self._file_path(record_id, field, version or 0)
        response = await self._transport.get_raw(path, timeout=timeout)
        return parse(file_download_from_response, response, "file")

    async def delete_file_version(self, record_id: int, field: FieldRef, *, version: int) -> None:
        """Delete one version of a file. Deleting the only version leaves the field empty.

        The record stays, and the other versions keep their numbers.

        Args:
            record_id: The Record ID# of the record that holds the file.
            field: The file attachment field, by label or ID.
            version: The version to delete, starting at 1. It's required, because Quickbase
                treats version 0 as the latest and deletes it.

        Raises:
            InvalidValueError: `record_id` or `version` isn't a positive integer, or `field`
                isn't a file attachment field. Nothing was sent.
            UnknownFieldError: The table has no such field. Nothing was sent.
            NotFoundError: The record or version doesn't exist.
        """
        require_id("version", version)
        await self._transport.request("DELETE", await self._file_path(record_id, field, version))

    def _forget_fields(self, table_id: str) -> None:
        self._cache.delete(f"fields:{table_id}", f"relationships:{table_id}")

    async def create_field(
        self,
        label: str,
        type: str,
        *,
        choices: Sequence[str] | None = None,
        required: bool | None = None,
        unique: bool | None = None,
        properties: Mapping[str, Any] | None = None,
        formula: str | None = None,
        help_text: str | None = None,
        bold: bool | None = None,
        no_wrap: bool | None = None,
        find_enabled: bool | None = None,
        appears_by_default: bool | None = None,
        add_to_forms: bool | None = None,
    ) -> Field:
        """Create a field and return it.

        Quickbase sets `required` and `unique` in a second request, so if that one fails the field
        exists without them. Use `ensure_field()` to repair it.

        Args:
            label: The new field's label. Another field can't have the same label, ignoring case.
            type: One of `text`, `text-multiple-choice`, `text-multi-line`, `rich-text`,
                `numeric`, `currency`, `rating`, `percent`, `multitext`, `email`, `url`, `duration`,
                `date`, `datetime`, `timestamp`, `timeofday`, `checkbox`, `user`, `multiuser`,
                `address`, `phone`, or `file`. A `datetime` field reports its type as `timestamp`.
            choices: The options of a `text-multiple-choice` or `multitext` field. Quickbase still
                accepts other values unless `properties` sets `allowNewChoices` to False.
            required: Whether the field must have a value. Quickbase refuses this if the table has
                records, because the new field is empty on all of them.
            unique: Whether values must be different on every record.
            properties: Other settings, sent as they are, such as `{"decimalPlaces": 2}`. Quickbase
                refuses a key it doesn't know.
            formula: Makes this a formula field. `type` must match the formula's result, and
                can't be `timestamp` or `text-multi-line`. Use `datetime` for a timestamp formula.
            help_text: The help Quickbase shows beside the field on forms.
            bold: Whether forms and reports show the field's values in bold.
            no_wrap: Whether forms and reports keep the field's values on one line.
            find_enabled: Whether the field's values are searched by Quickbase's search box.
            appears_by_default: Whether a query or report without chosen columns returns the field.
            add_to_forms: Whether Quickbase adds the field to the table's forms. Quickbase doesn't
                report this afterward.

        Returns:
            The new `Field`.

        Raises:
            BadRequestError: Quickbase refused the field, such as for an unknown type, a label
                that's already used, or `choices` on a type without them. If it refused `required`
                or `unique`, the field was still created, and the message says so.
            InvalidValueError: `formula` is blank, or a setting has the wrong type. Nothing was
                sent.
        """
        merged = field_properties(properties, formula)
        settings = field_settings(
            help_text=help_text,
            bold=bold,
            no_wrap=no_wrap,
            find_enabled=find_enabled,
            appears_by_default=appears_by_default,
            add_to_forms=add_to_forms,
        )
        table_id = (await self.info()).id
        if choices is not None:
            merged["choices"] = list(choices)
        body: dict[str, Any] = {"label": label, "fieldType": type, **settings}
        if merged:
            body["properties"] = merged
        if "formula" in merged:
            await self._check_formula(table_id, merged["formula"])
        payload = await self._transport.request(
            "POST", "/fields", params={"tableId": table_id}, json=body, sources_checked=True
        )
        self._forget_fields(table_id)
        field = parse(field_from_api, payload, "field")
        self._transport.fields_created(table_id, {field.id: field.label})
        if required is None and unique is None:
            return field
        try:
            return await self.update_field(field.id, required=required, unique=unique)
        except QuickbaseError as exc:
            exc.args = (
                f"Field {field.id} was created, but setting required or unique failed, so it "
                f"exists without them. Use ensure_field() to repair it: {exc}",
            )
            exc._changed = True  # pyright: ignore[reportPrivateUsage]
            raise

    async def update_field(
        self,
        field: FieldRef,
        *,
        label: str | None = None,
        required: bool | None = None,
        unique: bool | None = None,
        properties: Mapping[str, Any] | None = None,
        formula: str | None = None,
        help_text: str | None = None,
        bold: bool | None = None,
        no_wrap: bool | None = None,
        find_enabled: bool | None = None,
        appears_by_default: bool | None = None,
    ) -> Field:
        """Change a field's settings and return it. Anything left as None stays as it is.

        A field's type can't be changed here.

        Args:
            field: The field's label or ID.
            label: A new label.
            required: Whether the field must have a value. Quickbase refuses `True` if any record
                has this field empty.
            unique: Whether values must be different on every record. Quickbase refuses `True` if
                the field already holds duplicates.
            properties: Other settings, sent as they are. `{"choices": [...]}` replaces the whole
                list of choices.
            formula: New formula text, only for a formula field. It can't be blank, because
                Quickbase would accept that and empty the field's values.
            help_text: The help Quickbase shows beside the field on forms.
            bold: Whether forms and reports show the field's values in bold.
            no_wrap: Whether forms and reports keep the field's values on one line.
            find_enabled: Whether the field's values are searched by Quickbase's search box.
            appears_by_default: Whether a query or report without chosen columns returns the field.

        Returns:
            The `Field`, with its new settings.

        Raises:
            UnknownFieldError: The table has no such field. Nothing was sent.
            InvalidValueError: There's nothing to change, `formula` is blank, or a setting has the
                wrong type. Nothing was sent.
            BadRequestError: Quickbase refused the change, and the field is as it was.
        """
        merged = field_properties(properties, formula)
        settings = field_settings(
            help_text=help_text,
            bold=bold,
            no_wrap=no_wrap,
            find_enabled=find_enabled,
            appears_by_default=appears_by_default,
        )
        table_id = (await self.info()).id
        target = await self._with_fields(lambda fields: FieldIndex(fields).resolve(field))
        field_id = target.id
        if "formula" in merged:
            if self._transport.policy is not None and target.type in RICH_FORMULA_TYPES:
                decision = self._transport.policy._rich_formula(table_id)  # pyright: ignore[reportPrivateUsage]
                if not decision.allowed:
                    raise PolicyRefusedError(decision)
            await self._check_formula(table_id, merged["formula"], target.formula)
        optional = {
            "label": label,
            "required": required,
            "unique": unique,
            "properties": merged or None,
            **settings,
        }
        body = {k: v for k, v in optional.items() if v is not None}
        if not body:
            raise InvalidValueError("update_field() needs at least one setting to change.")
        payload = await self._transport.request(
            "POST",
            f"/fields/{field_id}",
            params={"tableId": table_id},
            json=body,
            sources_checked=True,
        )
        self._forget_fields(table_id)
        return parse(field_from_api, payload, "field")

    async def _rename_field(self, field_id: int, label: str) -> None:
        """Rename a field known to exist, without reading the table's fields to look for it."""
        table_id = (await self.info()).id
        await self._transport.request(
            "POST", f"/fields/{field_id}", params={"tableId": table_id}, json={"label": label}
        )
        self._forget_fields(table_id)

    async def _check_formula(self, table_id: str, formula: Any, current: str | None = None) -> None:
        """Refuse a formula that reads what this client can't, when it has a policy. It may keep an
        app variable that `current`, the field's formula now, uses."""
        policy = self._transport.policy
        if policy is None or not isinstance(formula, str):
            return
        fields = await self.fields()
        kept = kept_references(formula, current, [item.label for item in fields])
        names = await self._transport.variable_names(self._app.id) if kept else frozenset[str]()
        check_formula_sources(formula, fields, policy, table_id, kept & names)

    async def _check_parent_field(self, parent: "AsyncTable", field_id: int, what: str) -> None:
        """Refuse a lookup of a parent's field that this client can't read, or from a parent
        with a row limit."""
        policy = self._transport.policy
        if policy is not None:
            parent_id = (await parent.info()).id
            check_lookup_parent(policy, parent_id, what)
            found = await parent._with_fields(lambda fields: FieldIndex(fields).resolve(field_id))  # pyright: ignore[reportPrivateUsage]
            check_readable(found, policy, parent_id, what)

    async def _check_own_fields(
        self, field_ids: Sequence[int | None], what: str, verb: Any = "lookup"
    ) -> None:
        """Refuse a summary or lookup that shows this table's fields, unless they're readable."""
        policy = self._transport.policy
        if policy is None:
            return
        table_id = (await self.info()).id
        index = await self._with_fields(FieldIndex)
        for field_id in field_ids:
            if field_id is None:
                raise PolicyRefusedError(
                    PolicyDecision(
                        allowed=False,
                        verb=verb,
                        layer="derived",
                        reason=f"{what} needs the relationship's foreign key, which this client "
                        "can't see",
                    )
                )
            check_readable(index.resolve(field_id), policy, table_id, what, verb)

    async def delete_fields(self, fields: FieldRef | Sequence[FieldRef]) -> None:
        """Delete fields and all their data.

        Args:
            fields: One field or a list of them, by label or ID.

        Raises:
            UnknownFieldError: A field doesn't exist. Nothing was deleted.
            InvalidValueError: The list is empty. Nothing was sent.
            WriteError: A field couldn't be deleted, such as a built-in field. The others in the
                list were still deleted.
        """
        table_id = (await self.info()).id
        refs = [fields] if isinstance(fields, str | int) else list(fields)
        if not refs:
            raise InvalidValueError("delete_fields() needs at least one field.")
        field_ids = await self.resolve_field_ids(refs)
        payload = await self._transport.request(
            "DELETE", "/fields", params={"tableId": table_id}, json={"fieldIds": field_ids}
        )
        self._forget_fields(table_id)
        errors, deleted = parse(
            lambda data: (list(data.get("errors") or ()), list(data.get("deletedFieldIds") or ())),
            payload,
            "delete fields",
        )
        if errors:
            error = WriteError(
                f"Some fields weren't deleted, and fields {deleted} were: "
                f"{'; '.join(map(str, errors))}"
            )
            error._changed = bool(deleted)  # pyright: ignore[reportPrivateUsage]
            raise error

    async def create_relationship(
        self,
        parent: "AsyncTable",
        *,
        foreign_key: str,
        lookup_fields: Sequence[FieldRef] = (),
    ) -> Relationship:
        """Make this table a child of `parent`, with a new foreign key field on this table.

        Quickbase also adds two fields to the parent: a list of the child's records, and a link to
        add one. Calling this again makes another relationship, even with the same label, so use
        `ensure_relationship()` in a script that may run twice.

        Args:
            parent: The `Table` to link to, which becomes the parent.
            foreign_key: The label of the new field on this table, which holds the Record
                ID# of each record's parent.
            lookup_fields: Fields of the parent to show on this table, by label or ID. Quickbase
                names each new field after the foreign key and the field, such as
                `Project - Name`.

        Returns:
            The `Relationship`. Its `lookup_field_ids` are the new fields on this table, so don't
            pass them back as `lookup_fields`.

        Raises:
            UnknownFieldError: The parent has no such field. Nothing was sent.
        """
        table_id = (await self.info()).id
        parent_id = (await parent.info()).id
        lookup_ids = list(dict.fromkeys(await parent.resolve_field_ids(lookup_fields)))
        for lookup_id in lookup_ids:
            await self._check_parent_field(parent, lookup_id, "A lookup")
        payload = await self._transport.request(
            "POST",
            f"/tables/{table_id}/relationship",
            json={
                "parentTableId": parent_id,
                "foreignKeyField": {"label": foreign_key},
                "lookupFieldIds": lookup_ids[:_LOOKUPS_AT_ONCE],
            },
            sources_checked=True,
        )
        self._forget_fields(table_id)
        self._forget_fields(parent_id)
        relationship = parse(relationship_from_api, payload, "relationship")
        self._know_created(table_id, payload)
        for start in range(_LOOKUPS_AT_ONCE, len(lookup_ids), _LOOKUPS_AT_ONCE):
            try:
                payload = await self._send_lookups(
                    relationship, lookup_ids[start : start + _LOOKUPS_AT_ONCE]
                )
                relationship = parse(relationship_from_api, payload, "relationship")
            except QuickbaseError as exc:
                exc.args = (
                    f"Relationship {relationship.id} was created with {start} of its "
                    f"{len(lookup_ids)} lookups, but adding more failed. Use "
                    f"ensure_lookup_field() to add the rest: {exc}",
                )
                exc._changed = True  # pyright: ignore[reportPrivateUsage]
                raise
            self._know_created(table_id, payload)
        return relationship

    def _know_created(self, table_id: str, payload: Any) -> None:
        """Tell the policy about the fields a relationship's response says are on this table."""
        made = {field["id"]: field.get("label", "") for field in _created_fields(payload)}
        self._transport.fields_created(table_id, made)

    async def _send_lookups(self, relationship: Relationship, target_ids: Sequence[int]) -> Any:
        """Add lookups of the parent's fields, at most `_LOOKUPS_AT_ONCE`, whose sources were
        checked. This adds to the existing lookups, even one of the same field, and takes the
        parent's field IDs, not the child's."""
        return await self._send_derived(relationship, {"lookupFieldIds": list(target_ids)})

    async def _send_derived(self, relationship: Relationship, body: Mapping[str, Any]) -> Any:
        table_id = (await self.info()).id
        payload = await self._transport.request(
            "POST",
            f"/tables/{table_id}/relationship/{relationship.id}",
            json=body,
            parent_table_id=relationship.parent_table_id,
            sources_checked=True,
        )
        self._forget_fields(table_id)
        self._forget_fields(relationship.parent_table_id)
        return payload

    async def ensure_field(
        self,
        label: str,
        type: str,
        *,
        choices: Sequence[str] | None = None,
        required: bool | None = None,
        unique: bool | None = None,
        properties: Mapping[str, Any] | None = None,
        formula: str | None = None,
        help_text: str | None = None,
        bold: bool | None = None,
        no_wrap: bool | None = None,
        find_enabled: bool | None = None,
        appears_by_default: bool | None = None,
    ) -> Field:
        """Return the field with this label, creating it or changing it to match what you pass.

        This makes a setup script safe to run again, and repairs a field whose `required` or
        `unique` didn't get set, because Quickbase sets those in a second request. The arguments
        are the same as for `create_field()`, and anything left as None is ignored on an existing
        field. `choices` are compared ignoring order.

        Args:
            label: The field's label, ignoring case.
            type: The field's type. `datetime` matches a field that reports `timestamp`.
            choices: The options of a `text-multiple-choice` or `multitext` field.
            required: Whether the field must have a value. Quickbase refuses `True` if any record
                has this field empty, which includes a new field on a table with records.
            unique: Whether values must be different on every record.
            properties: Other settings, sent as they are.
            formula: The text of a formula field.
            help_text: The help Quickbase shows beside the field on forms.
            bold: Whether forms and reports show the field's values in bold.
            no_wrap: Whether forms and reports keep the field's values on one line.
            find_enabled: Whether the field's values are searched by Quickbase's search box.
            appears_by_default: Whether a query or report without chosen columns returns the field.

        Returns:
            The `Field`, whether it was found, created, or changed.

        Raises:
            SchemaMismatchError: The field exists with a different type, because Quickbase can't
                always convert one. It wasn't changed.
            BadRequestError: Quickbase refused the field or the change.
        """
        given: dict[str, Any] = {
            "help_text": help_text,
            "bold": bold,
            "no_wrap": no_wrap,
            "find_enabled": find_enabled,
            "appears_by_default": appears_by_default,
        }
        settings = field_settings(**given)
        fields = await self.fields(refresh=True)
        found = next((item for item in fields if item.label.casefold() == label.casefold()), None)
        if found is None:
            return await self.create_field(
                label,
                type,
                choices=choices,
                required=required,
                unique=unique,
                properties=properties,
                formula=formula,
                **given,
            )
        reported_type = "timestamp" if type == "datetime" else type
        if found.type != reported_type:
            raise SchemaMismatchError(
                f"Field {found.label!r} is {found.type}, not {type}, so it wasn't changed."
            )
        wanted = field_properties(properties, formula)
        if choices is not None:
            wanted["choices"] = list(choices)
        current: Mapping[str, Any] = found.raw.get("properties") or {}
        changed = {
            key: value
            for key, value in wanted.items()
            if not _same_property(key, current.get(key), value)
        }
        new_required = required if required not in (None, found.required) else None
        new_unique = unique if unique not in (None, found.unique) else None
        api_names = {api: name for name, api in FIELD_SETTINGS.items()}
        new_settings = {
            api_names[key]: value
            for key, value in settings.items()
            if found.raw.get(key, "" if key == "fieldHelp" else None) != value
        }
        if not changed and new_required is None and new_unique is None and not new_settings:
            return found
        return await self.update_field(
            found.id,
            required=new_required,
            unique=new_unique,
            properties=changed or None,
            **new_settings,
        )

    async def ensure_relationship(self, parent: "AsyncTable", *, foreign_key: str) -> Relationship:
        """Return this table's relationship with `parent`, creating it if it doesn't exist.

        Use the result with `ensure_lookup_field()` and `ensure_summary_field()`.

        Args:
            parent: The `Table` to link to, which becomes the parent.
            foreign_key: The label of the field on this table that holds the Record ID# of
                each record's parent, ignoring case when looking for an existing relationship.

        Returns:
            The existing or new `Relationship`.

        Raises:
            UnknownTableError: This app has no such table, or no such parent.
            BadRequestError: Quickbase refused to create the relationship.
            PolicyRefusedError: The client's policy doesn't allow it. Nothing was created.
        """
        parent_id = (await parent.info()).id
        labels = {item.id: item.label.casefold() for item in await self.fields(refresh=True)}
        for item in await self.relationships(refresh=True):
            label = labels.get(item.foreign_key_field_id or 0)
            if item.parent_table_id == parent_id and label == foreign_key.casefold():
                return item
        return await self.create_relationship(parent, foreign_key=foreign_key)

    async def ensure_lookup_field(
        self, relationship: Relationship, parent_field: FieldRef, *, label: str | None = None
    ) -> Field:
        """Return this table's lookup of `parent_field`, creating it if it doesn't exist.

        Call this on the child table, and the new field is on the child. It's found by what it
        points at, so renaming it doesn't make a script create another.

        Args:
            relationship: The relationship, from `ensure_relationship()`.
            parent_field: The parent's field to look up, by label or ID.
            label: A label for the lookup, since Quickbase names one after the foreign key and the
                field, such as `Project - Name`. An existing lookup is renamed to match.

        Returns:
            The lookup `Field`, on this table.

        Raises:
            UnknownFieldError: The parent has no such field. Nothing was sent.
        """
        parent = self._app.table(relationship.parent_table_id)
        target_id = (await parent.resolve_field_ids([parent_field]))[0]
        found = await self._find_lookup(relationship, target_id)
        if found is None:
            table_id = (await self.info()).id
            await self._check_parent_field(parent, target_id, "A lookup")
            await self._check_own_fields([relationship.foreign_key_field_id], "A lookup")
            await self._send_lookups(relationship, [target_id])
            found = await self._find_lookup(relationship, target_id)
            if found is None:
                raise self._created_but_unseen(f"A lookup of field {target_id}")
            self._transport.fields_created(table_id, {found.id: found.label})
        if label is not None and found.label != label:
            return await self.update_field(found.id, label=label)
        return found

    async def _find_lookup(self, relationship: Relationship, target_id: int) -> Field | None:
        for item in await self.fields(refresh=True):
            if (
                item.mode == "lookup"
                and item.lookup_reference_field_id == relationship.foreign_key_field_id
                and item.lookup_target_field_id == target_id
            ):
                return item
        return None

    async def ensure_summary_field(
        self,
        relationship: Relationship,
        child_field: FieldRef,
        label: str,
        *,
        function: str = "sum",
        where: WhereExpression | str | None = None,
    ) -> Field:
        """Return the summary of this table's `child_field` on the parent, creating it if needed.

        Call this on the child table, and the new field is on the parent. **A summary with no child
        records is empty, not 0**, so wrap it in `Nz()` in a formula if your code expects a number.
        To count the child records, use `ensure_count_field()`.

        Args:
            relationship: The relationship, from `ensure_relationship()`.
            child_field: This table's field to summarize, by label or ID.
            label: The label of the summary field on the parent.
            function: The calculation: `sum`, `avg`, `max`, `min`, `std_dev`, `distinct_count`,
                `combined_text`, or `combined_user`. Quickbase's names, such as `STD-DEV`, work
                too.
            where: Only combine the child records that match, as a condition on this table built
                with `F`, or a string such as `{7.EX.true}`. It's checked first, as Quickbase saves
                one it can't use and the summary is then always empty.

        Returns:
            The summary `Field`, on the parent.

        Raises:
            InvalidValueError: `function` isn't one of these, or is `count`, which takes no field.
                Nothing was sent.
            UnknownFieldError: This table has no such field. Nothing was sent.
            InvalidQueryError: `where` can't be sent as written. Nothing was sent.
            SchemaMismatchError: The label is already used on the parent by anything but this
                summary. It wasn't changed.
            BadRequestError: Quickbase can't apply `function` to this field, such as `sum` of a
                checkbox.
        """
        found = summary_function(function)
        if found is None:
            raise InvalidValueError(f"function must be one of: {', '.join(SUMMARY_FUNCTIONS)}.")
        if found == "count":
            raise InvalidValueError(
                "count counts the child records rather than summarizing a field, so use "
                "ensure_count_field()."
            )
        target_id = (await self.resolve_field_ids([child_field]))[0]
        code = quickbase_function(found)
        return await self._ensure_summary(relationship, label, code, target_id, where)

    async def ensure_count_field(
        self, relationship: Relationship, label: str, *, where: WhereExpression | str | None = None
    ) -> Field:
        """Return the count of this table's records for each parent, creating it if needed.

        Call this on the child table, and the new field is on the parent. Unlike other summaries,
        a parent with no child records counts 0, not empty.

        Args:
            relationship: The relationship, from `ensure_relationship()`.
            label: The label of the count field on the parent.
            where: Only count the records that match, as in `ensure_summary_field()`.

        Returns:
            The count `Field`, on the parent.

        Raises:
            SchemaMismatchError: The label is already used on the parent by anything but this
                count. It wasn't changed.
            UnknownFieldError: `where` uses a field this table doesn't have. Nothing was sent.
            InvalidQueryError: `where` can't be sent as written. Nothing was sent.
        """
        return await self._ensure_summary(relationship, label, "COUNT", None, where)

    async def _ensure_summary(
        self,
        relationship: Relationship,
        label: str,
        function: str,
        target_id: int | None,
        where: WhereExpression | str | None,
    ) -> Field:
        """Find or create a summary on the parent. A count has no target, which Quickbase records
        as field 0. Under a policy, the child's row limit is ANDed into the filter, and an existing
        summary's filter is compared when the policy shows it, which it does when every field it
        uses is readable here."""
        table_id = (await self.info()).id
        policy = self._transport.policy
        clause = None if where is None else await self.compile_where(where)
        if clause is not None:
            check_filterable(clause, policy, table_id, "A summary")
        clause = limited_where(policy, table_id, clause)
        parent = self._app.table(relationship.parent_table_id)
        fields = await parent.fields(refresh=True)
        found = find_summary(fields, relationship, label, function, target_id, clause, policy)
        if found is not None:
            return found
        shown = [relationship.foreign_key_field_id]
        await self._check_own_fields(
            [*shown, target_id] if target_id is not None else shown, "A summary", "summary"
        )
        await self._send_derived(
            relationship, {"summaryFields": [summary_body(label, function, target_id, clause)]}
        )
        fields = await parent.fields(refresh=True)
        created = next((item for item in fields if item.label.casefold() == label.casefold()), None)
        if created is None:
            raise self._created_but_unseen(f"Summary {label!r}")
        self._transport.fields_created(relationship.parent_table_id, {created.id: created.label})
        return created

    def _created_but_unseen(self, what: str) -> QuickbaseError:
        """The error for a field Quickbase made that this client can't find afterward."""
        if self._transport.policy is not None:
            error: QuickbaseError = UnknownFieldError(
                f"{what} was created, but this client's policy hides new fields, so it can't be "
                "returned. Use new_fields='read', or bind the policy again."
            )
        else:
            error = InvalidResponseError(
                f"Quickbase accepted {what.lower()}, but it can't be found."
            )
        error._changed = True  # pyright: ignore[reportPrivateUsage]
        return error

    async def resolve_field_ids(self, fields: Sequence[FieldRef]) -> list[int]:
        """Turn field labels or IDs into IDs.

        Args:
            fields: The fields, by label or ID, in any mix.

        Returns:
            The field IDs, in the same order as `fields`.

        Raises:
            UnknownFieldError: The table has no such field.
        """
        return await self._with_fields(
            lambda known: [FieldIndex(known).resolve(ref).id for ref in fields]
        )

    async def operation(
        self,
        name: TableOperationName,
        *,
        fields: Sequence[FieldRef] | None = None,
        field_descriptions: Mapping[FieldRef, str] | None = None,
        reports: Sequence[str] | None = None,
        report_descriptions: Mapping[str, str] | None = None,
        formula: str | None = None,
        max_records_per_call: int | None = None,
        max_records_per_write: int = DEFAULT_MAX_ROWS,
        scope: WhereExpression | None = None,
        require_preview: bool = False,
        max_default_fields: int | None = None,
    ) -> "AsyncTableOperation":
        """Make one operation on this table into a tool for a model, with its JSON Schema.

        The schema describes the arguments a model may send, and `run()` checks them against the
        same lists before calling the table, so a model can't use anything it wasn't offered. The
        lists hold only what the client's policy allows, narrowed by `fields`.

        ```python
        search = await tasks.operation(
            "query", fields=["Title", "Status"]
        )
        tool = {
            "name": "search_tasks",
            "input_schema": search.input_schema,
        }
        scope = F("Project") == project
        page = await search.run(arguments, scope=scope)
        ```

        See [Using pyquickbase from an AI agent](agents/operations.md#giving-a-model-operations) for
        what each operation takes.

        Args:
            name: What the operation does, such as `query` or `insert`. Each runs the method of the
                same name, and `run_report` and `run_summary_report` run a report.
            fields: The only fields it may use, by label or ID. Defaults to every field the client
                may use for the operation.
            field_descriptions: What fields mean, as `{label or ID: text}`, which the schema shows
                the model. Each must be for a field the operation offers.
            reports: The reports `run_report` or `run_summary_report` may run, by ID. Defaults to
                every report of that kind the client may run.
            report_descriptions: What reports are for, as `{ID: text}`, which the schema shows the
                model. Each must be for a report the operation offers.
            formula: For `run_formula`, the formula's text, which your code fixes. The model only
                chooses the record, as a formula can read any table.
            max_records_per_call: The most records one call may return, or for `delete`, may
                match. A delete that matches more is refused. Give `preview_delete` the same
                number, and its result says when a delete would be refused. Defaults to 100, or for
                `summarize`, 10,000 records read. The client's policy can lower it, and its
                `max_paging_depth` also limits how far `skip` can page.
            max_records_per_write: The most records one `insert` or `update` may send.
            scope: A condition your code fixes, such as the user's project, that every record the
                operation reaches must match, as `run()`'s `scope` does. Given here, the schema
                also tells the model what it is, leaves its fields out of what a write may set,
                and refuses a write that sets one with a message that says why. An `insert`
                needs a scope of only `==` conditions joined with `&`, whose fields the client's
                policy lets it set. A report or formula can't take one.
            require_preview: For `insert`, `update`, `upsert` and `delete`: run only with the
                `confirmation` that `preview_insert`, `preview_update`, `preview_upsert` or
                `preview_delete` returns for exactly the same arguments, within 15 minutes, so a
                model can't skip the preview. A delete is also refused if how many records match
                has changed since. Make the preview with the same client and `scope`.
            max_default_fields: For `query`: the most of the table's default fields to return
                when the model doesn't name any in `select`. A table with more returns its first
                ones, and `tool_result()` says how many it left out. Defaults to every one.

        Returns:
            An `TableOperation`, with its `schema` and `run()`.

        Raises:
            PolicyRefusedError: The client's policy doesn't allow this operation at all.
            ConfigurationError: The table has nothing for it, such as no file fields, or
                `formula` is missing or given for another operation.
            UnknownFieldError: `fields` or `field_descriptions` names a field the client can't see,
                or one the operation doesn't offer.
            UnknownReportError: `reports` has an ID this table doesn't have, or
                `report_descriptions` has one the operation doesn't offer.
        """
        if name not in operation_names():
            raise ConfigurationError(f"name must be one of: {', '.join(operation_names())}.")
        transport = self._transport
        info = await self.info()
        if isinstance(reports, Mapping):
            raise ConfigurationError(
                "reports takes report IDs. Describe them with report_descriptions={ID: text}."
            )
        if isinstance(reports, str):
            raise ConfigurationError("reports takes a list of report IDs, not a single string.")
        report_ids = None if reports is None else [str(item) for item in reports]
        report_notes = {str(key): str(text) for key, text in (report_descriptions or {}).items()}
        needs_reports = name in ("run_report", "run_summary_report")
        allowed = allowed_for(
            await self.fields(),
            await self.reports() if needs_reports else (),
            table_id=info.id,
            key_field_id=info.key_field_id,
            policy=transport.policy,
            wanted=fields,
            wanted_reports=report_ids if needs_reports else None,
        )
        offered_reports = {item.id for item in (*allowed.reports, *allowed.summary_reports)}
        unknown = sorted(set(report_notes) - offered_reports)
        if unknown:
            raise UnknownReportError(
                f"report_descriptions has {', '.join(unknown)}, which this operation doesn't offer."
            )
        scope_text, scope_labels = "", frozenset[str]()
        if scope is not None:
            index = FieldIndex(await self.fields())
            scope_labels = check_scope(name, scope, index, allowed)
            scope_text = describe_scope(scope, index)
        reason = unavailable(name, allowed, formula)
        if reason is not None:
            policy = transport.policy
            raise refused_operation(
                name,
                reason,
                limited=policy is not None,
                table=None if policy is None else policy._named_table(info.id),  # pyright: ignore[reportPrivateUsage]
            )
        spec = make_spec(
            name,
            allowed,
            descriptions=field_descriptions,
            report_descriptions=report_notes,
            max_records=max_records_per_call,
            max_rows=max_records_per_write,
            formula=formula,
            scope=scope,
            scope_text=scope_text,
            scope_labels=scope_labels,
            require_preview=require_preview,
            max_default_fields=max_default_fields,
        )
        return AsyncTableOperation(self, spec)

    async def update_info(
        self,
        *,
        name: str | None = None,
        description: str | None = None,
        single_record_name: str | None = None,
        plural_record_name: str | None = None,
    ) -> TableInfo:
        """Change the table's name or descriptions, and return its new details. Anything left as
        None stays as it is.

        This `Table` keeps working after a rename, even if it was found by its old name.

        Args:
            name: A new name. Another table in the app can't have it.
            description: A new description.
            single_record_name: What the table calls one record, such as `Project`.
            plural_record_name: What the table calls several records, such as `Projects`.

        Returns:
            The table's `TableInfo`, with its new settings.

        Raises:
            InvalidValueError: There's nothing to change. Nothing was sent.
            BadRequestError: Quickbase refused the change, such as for a name another table has.
        """
        optional = {
            "name": name,
            "description": description,
            "singleRecordName": single_record_name,
            "pluralRecordName": plural_record_name,
        }
        body = {key: value for key, value in optional.items() if value is not None}
        if not body:
            raise InvalidValueError("update_info() needs at least one setting to change.")
        table_id = (await self.info()).id
        payload = await self._transport.request(
            "POST", f"/tables/{table_id}", params={"appId": self._app.id}, json=body
        )
        self._cache.delete(f"tables:{self._app.id}")
        self._ref = table_id  # The old name no longer finds it.
        return parse(table_info_from_api, payload, "table")

    async def _set_key_field(self, field_id: int) -> None:
        """Change which field is the table's key, for a schema plan, which checks it first."""
        table_id = (await self.info()).id
        await self._transport.xml.call(SET_KEY_FIELD, table_id, {"fid": field_id})
        self._cache.delete(f"tables:{self._app.id}")

    async def delete_relationship(self, relationship: Relationship) -> None:
        """Delete a relationship in which this table is the child.

        Quickbase also deletes its lookup fields on this table, and its summary fields and the
        fields that list and add child records on the parent. The foreign key field stays, with
        its values, as a plain number field.

        Args:
            relationship: The relationship, from `relationships()`.

        Raises:
            InvalidValueError: This table isn't the relationship's child. Nothing was sent.
            NotFoundError: The relationship doesn't exist.
        """
        table_id = (await self.info()).id
        if relationship.child_table_id != table_id:
            raise InvalidValueError(
                f"Relationship {relationship.id} belongs to child table "
                f"{relationship.child_table_id}, so call delete_relationship() on that table."
            )
        await self._transport.request(
            "DELETE",
            f"/tables/{table_id}/relationship/{relationship.id}",
            parent_table_id=relationship.parent_table_id,
        )
        self._forget_fields(table_id)
        self._forget_fields(relationship.parent_table_id)

    async def drop(self, *, confirm: str) -> None:
        """Delete this table and all its records.

        Args:
            confirm: The table's exact name, so a wrong variable can't drop the wrong table.

        Raises:
            InvalidValueError: `confirm` isn't the table's exact name. Nothing was sent.
        """
        info = await self.info()
        if confirm != info.name:
            raise InvalidValueError(
                f"Not dropping table {info.name!r}: confirm must be its exact name."
            )
        await self._transport.request(
            "DELETE", f"/tables/{info.id}", params={"appId": self._app.id}
        )
        self._forget_fields(info.id)
        self._cache.delete(f"tables:{self._app.id}", f"reports:{info.id}")

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self._ref!r}, app={self._app.id!r})"


class AsyncReport:
    """A report on a table. Create one with `table.report("Open tasks")`."""

    def __init__(self, transport: AsyncTransport, table: AsyncTable, ref: str) -> None:
        self._transport = transport
        self._table = table
        self._ref = ref

    async def info(self) -> ReportInfo:
        """Get the report's metadata, from the table's cached list of reports.

        Returns:
            A `ReportInfo`.

        Raises:
            UnknownReportError: The table has no such report, or several share the name. An ID takes
                priority over a name.
        """
        reports = await self._table.reports()
        found = find_report(reports, self._ref)
        if found is None:
            # The report may be newer than the cache, so look once more before giving up.
            reports = await self._table.reports(refresh=True)
            found = find_report(reports, self._ref)
        if found is None:
            raise UnknownReportError(unknown_report_message(reports, self._ref))
        return found

    async def url(self, *, edit: bool = False) -> str:
        """Link to the report in Quickbase, for viewing it or changing how it's built.

        It only contacts Quickbase to look up the report's and table's IDs, as `info()` does, and
        the client's cache usually has them.

        Args:
            edit: Link to the page that changes the report's settings, rather than the report.

        Returns:
            The URL, on the client's realm.

        Raises:
            UnknownReportError: The table has no such report, or several share the name, or the
                client's policy hides it.
            UnknownTableError: The app has no such table, or the client's policy hides it.
        """
        report_id = (await self.info()).id
        table_id = (await self._table.info()).id
        app_id = self._table._app.id  # pyright: ignore[reportPrivateUsage]
        return report_url(self._transport.realm, app_id, table_id, report_id, edit=edit)

    async def _load_target(self) -> dict[str, Any]:
        info = await self.info()
        require_table_report(info)
        return {"id": info.id, "tableId": (await self._table.info()).id, "type": info.type}

    async def _fetch_page(self, target: dict[str, Any], top: int, skip: int) -> RecordPage:
        # Quickbase silently ignores top and skip in the body and returns every record.
        payload = await self._transport.request(
            "POST",
            f"/reports/{target['id']}/run",
            params={"tableId": target["tableId"], "top": top, "skip": skip},
            report_type=target["type"],
        )
        return parse(page_from_api, payload, "report")

    async def run_page(self, *, limit: int = 100, skip: int = 0) -> RecordPage:
        """Fetch one page of the report's records, for controlling paging yourself.

        Records hold only the report's columns, and each run adds to the report's usage count in
        Quickbase.

        Args:
            limit: The most records to return.
            skip: How many records to pass over first. Use the previous page's `next_skip`.

        Returns:
            A `RecordPage`, whose `total` counts every record in the report.

        Raises:
            UnknownReportError: The table has no such report, or several share the name.
            UnsupportedReportError: It isn't a complete table report, such as a summary, chart, or
                ask-the-user report.
        """
        _require_positive("limit", limit)
        if skip < 0:
            raise InvalidQueryError("skip can't be negative.")
        return await self._fetch_page(await self._load_target(), limit, skip)

    def run(self, *, page_size: int = 1000, max_total: int | None = None) -> AsyncRecordIterator:
        """Iterate over the report's records, fetching further pages as needed.

        Records hold only the report's columns, so `record.id` raises `KeyError` if Record ID#
        isn't one of them. Each run adds to the report's usage count in Quickbase.

        Args:
            page_size: Records to request per call to Quickbase.
            max_total: Stop after this many records in all, across pages.

        Returns:
            An iterator of `Record`, which only contacts Quickbase once you start iterating.

        Raises:
            UnknownReportError: The table has no such report, or several share the name.
            UnsupportedReportError: It isn't a complete table report, such as a summary, chart, or
                ask-the-user report. Their raw results are available through `qb.request()`.
        """
        _require_positive("page_size", page_size)
        if max_total is not None:
            _require_positive("max_total", max_total)
        return AsyncRecordIterator(self._load_target, self._fetch_page, page_size, max_total)

    async def run_summary(
        self, *, page_size: int = 1000, max_total: int | None = None
    ) -> list[dict[str, Any]]:
        """Get a summary or chart report's rows, as `{column label: value}`.

        Quickbase does the calculating, using the report as it was built in the UI. Values are what
        Quickbase returns, so a chart's dates are text in the app's format, such as `01-01-2026`.
        Each run adds to the report's usage count in Quickbase.

        Args:
            page_size: Rows to request per call to Quickbase.
            max_total: Stop after this many rows in all, across pages.

        Returns:
            The rows. A summary report's total column is labeled like `Hours (tot)`.

        Raises:
            UnknownReportError: The table has no such report, or several share the name.
            UnsupportedReportError: It's a table report, which `run()` reads as records. Or
                Quickbase can't run it, such as a report that asks the user for a value, or two of
                its columns have the same label.
            InvalidResponseError: Quickbase stopped returning rows before the end.
        """
        _require_positive("page_size", page_size)
        if max_total is not None:
            _require_positive("max_total", max_total)
        info = await self.info()
        require_summary_report(info)
        table_id = (await self._table.info()).id
        rows: list[dict[str, Any]] = []
        while True:
            top = page_size if max_total is None else min(page_size, max_total - len(rows))
            # Quickbase silently ignores top and skip in the body and returns every row.
            payload = await self._transport.request(
                "POST",
                f"/reports/{info.id}/run",
                params={"tableId": table_id, "top": top, "skip": len(rows)},
                report_type=info.type,
            )
            page, total = parse(summary_rows_from_api, payload, "report")
            rows.extend(page)
            if len(rows) >= total or len(rows) == max_total:
                return rows
            if not page:
                raise InvalidResponseError(
                    f"Quickbase returned an empty page at {len(rows)} of {total} rows."
                )

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self._ref!r}, table={self._table!r})"


class AsyncTableOperation:
    """One operation on a table, for a model's tool call. Create one with `table.operation()`."""

    def __init__(self, table: AsyncTable, spec: OperationSpec) -> None:
        self._table = table
        self._spec = spec

    @property
    def name(self) -> TableOperationName:
        """What the operation does, such as `query`."""
        return self._spec.name

    @property
    def input_schema(self) -> dict[str, Any]:
        """The JSON Schema of the arguments a model may send, for a tool's input.

        It's self-contained, with no `$ref`, and a new dictionary each time, so you can add to it.
        """
        return copy_schema(self._spec.schema)

    async def run(
        self, arguments: Mapping[str, Any], *, scope: WhereExpression | None = None
    ) -> Any:
        """Check a model's arguments, and run the operation.

        Arguments the schema doesn't allow are refused before anything is sent, with a message that
        says where the mistake is, and doesn't repeat the values sent. Spellings models tend to
        write for a closed value are read as the one they mean, such as `sort` for `order_by`,
        `"order": "DESC"` for `"direction": "desc"`, and `starts with` for `starts_with`. Labels
        must match exactly.

        Args:
            arguments: The arguments from the model's tool call.
            scope: A condition your code fixes, such as the user's project, that every record must
                match. It's added to every filter. An operation that names records, such as
                `update`, first checks that they all match it. A write can't set a field the scope
                uses, and `insert` fills those fields in from the scope, which must then be only
                `==` conditions joined with `&`. A report can't take one.

        Returns:
            What the table method returns, such as a `RecordPage` for `query`, which `tool_result()`
            takes.

        Raises:
            InvalidQueryError: An argument can't be used, a record named isn't in `scope`, a write
                sets a field the scope uses, or a delete matches more than `max_records_per_call`.
                Nothing was sent, other than the query that checks the scope or counts a delete.
            InvalidValueError: A record or value can't be written. Nothing was sent.
        """
        # Read once in the schema's spelling, so a preview and its change sent with different
        # spellings of the same arguments share a confirmation.
        arguments = self._spec.normalize(arguments)
        fixed = self._spec.context.scope
        if fixed is not None:
            scope = fixed if scope is None else fixed & scope
        call = self._spec.plan(arguments, scope)
        table = self._table
        if scope is not None and "rows" in call.arguments:
            call = scope_rows(call, scope, FieldIndex(await table.fields()))
        matching: int | None = None
        if call.most is not None:
            matching = await table.count(call.arguments["where"])
            if matching > call.most:
                raise InvalidQueryError(
                    f"{matching} records match, and this tool may delete at most {call.most} at "
                    "once, so nothing was deleted. Narrow the filter."
                )
        if call.record_ids and scope is not None:
            ids = list(call.record_ids)
            found = await table.count(scope & F(RECORD_ID_FIELD).is_in(ids))
            if found != len(ids):
                raise InvalidQueryError(
                    "Some of these records don't exist, or aren't ones this tool may use, so "
                    "nothing was done."
                )
        if "merge_on" in call.arguments and scope is not None:
            await self._check_matches_in_scope(call, scope)
        if "rows" in call.arguments:
            await self._check_users(call.arguments["rows"])
        if self._spec.context.require_preview:
            await self._check_confirmation(arguments, scope, matching)
        if call.report_id is not None:
            report = table.report(call.report_id)
            return await getattr(report, call.method)(**call.arguments)
        if call.method in ("insert", "update"):
            return await getattr(table, call.method)(call.arguments["rows"])
        if call.method == "upsert":
            rows, merge_on = call.arguments["rows"], call.arguments["merge_on"]
            return await table.upsert(rows, merge_on=merge_on)
        if call.method == "preview_insert":
            return extend(
                await table.preview_insert(call.arguments["rows"]),
                ConfirmedInsertPreview,
                confirmation=await self._confirmation("insert", arguments, scope, None),
            )
        if call.method == "preview_update":
            return extend(
                await table.preview_update(call.arguments["rows"]),
                ConfirmedUpdatePreview,
                confirmation=await self._confirmation("update", arguments, scope, None),
            )
        if call.method == "preview_upsert":
            rows, merge_on = call.arguments["rows"], call.arguments["merge_on"]
            return extend(
                await table.preview_upsert(rows, merge_on=merge_on),
                ConfirmedUpsertPreview,
                confirmation=await self._confirmation("upsert", arguments, scope, None),
            )
        result = await getattr(table, call.method)(**call.arguments)
        if call.method == "count":
            return Count(result)
        if call.method == "summarize":
            rows = sort_rows(result, call.group_sort)
            end = None if call.group_limit is None else call.group_skip + call.group_limit
            return GroupPage(
                rows=tuple(rows[call.group_skip : end]), total=len(rows), skip=call.group_skip
            )
        if call.method == "query_page" and call.fields_left_out:
            return extend(
                cast(RecordPage, result), FieldsLeftOutPage, fields_left_out=call.fields_left_out
            )
        if call.method == "delete":
            return DeletedCount(result)
        if call.method == "preview_delete":
            preview = cast(DeletePreview, result)
            limit = self._spec.context.limit
            confirmation = None
            if preview.total <= limit:
                confirmation = await self._confirmation("delete", arguments, scope, preview.total)
            return extend(
                preview, DeletePreviewPage, max_deletable=limit, confirmation=confirmation
            )
        return result

    async def _confirmation(
        self,
        kind: ConfirmationKind,
        arguments: Mapping[str, Any],
        scope: WhereExpression | None,
        matching: int | None,
    ) -> str:
        table_id = (await self._table.info()).id
        transport = self._table._transport  # pyright: ignore[reportPrivateUsage]
        bound = confirmation_binding(
            kind, table_id, arguments, scope, matching, transport.policy_hash
        )
        return issue_confirmation(transport.confirmation_key, kind, bound)

    async def _check_users(self, rows: Sequence[Mapping[str, Any]]) -> None:
        """Refuse an email address no user has, which Quickbase would make a new user of."""
        allowed = self._spec.context.allowed
        for email in user_emails(rows, [*allowed.insertable, *allowed.updatable]):
            try:
                await self._table._transport.xml.call(  # pyright: ignore[reportPrivateUsage]
                    FIND_USER, "main", {"email": email}, policy_checked=True
                )
            except NotFoundError:
                raise InvalidValueError(
                    f"No Quickbase user has the email address {email!r}, so nothing was written. "
                    "Quickbase would add it as a new user."
                ) from None

    async def _check_matches_in_scope(self, call: Call, scope: WhereExpression) -> None:
        """Refuse an upsert, or its preview, whose rows match a record outside the scope, which
        the upsert would otherwise change."""
        merge_on = call.arguments["merge_on"]
        keys = [row[merge_on] for row in call.arguments["rows"]]
        matched = F(merge_on).is_in(keys)
        table = self._table
        if await table.count(matched) != await table.count(scope & matched):
            raise InvalidQueryError(
                f"Some of these rows match records by {merge_on} that this tool may not use, so "
                "nothing was done."
            )

    async def _check_confirmation(
        self, arguments: Mapping[str, Any], scope: WhereExpression | None, matching: int | None
    ) -> None:
        kind = PREVIEWED[self._spec.name]
        table_id = (await self._table.info()).id
        transport = self._table._transport  # pyright: ignore[reportPrivateUsage]
        bound = confirmation_binding(
            kind, table_id, arguments, scope, matching, transport.policy_hash
        )
        check_confirmation(transport.confirmation_key, kind, arguments.get("confirmation"), bound)

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self._spec.name!r}, table={self._table!r})"


class AsyncCodePage:
    """One code page in an app. Create one with `app.code_page()`. This makes no network calls.

    A code page runs in the browser of whoever opens it, with that person's permissions. A
    client's policy controls what the client may do, and has no say in what a page does once
    someone opens it.
    """

    def __init__(self, transport: AsyncTransport, app_id: str, ref: str | int) -> None:
        self._transport = transport
        self._app_id = app_id
        self._ref = ref

    def _target(self) -> dict[str, str | int]:
        return {"pageID" if isinstance(self._ref, int) else "pagename": self._ref}

    def _content(self, text: str, page_id: int | None = None) -> CodePageContent:
        name = self._ref if isinstance(self._ref, str) else None
        if page_id is None and isinstance(self._ref, int):
            page_id = self._ref
        return content(page_id=page_id, name=name, text=text)

    def url(self) -> str:
        """Link to the page, as someone would open it. This makes no network calls.

        Returns:
            The URL, on the client's realm.
        """
        return code_page_url(self._transport.realm, self._app_id, self._ref)

    async def read(self) -> CodePageContent:
        """Read the page's text.

        Quickbase returns every line ending as LF, whatever was written, so the original line
        endings can't be recovered.

        Returns:
            A `CodePageContent`.

        Raises:
            NotFoundError: There's no page with that name or ID.
            BadRequestError: The page is a home page, which can't be read this way.
            PolicyRefusedError: The client's policy doesn't allow code pages. Nothing was sent.
        """
        root = await self._transport.xml.call(READ_PAGE, self._app_id, self._target())
        return self._content(parse(page_text_from_xml, root, "code page"))

    async def _current(self) -> CodePageContent | None:
        """The page now, or None for a name that isn't in use. A missing ID stays an error."""
        try:
            return await self.read()
        except NotFoundError:
            if isinstance(self._ref, int):
                raise
            return None

    async def preview_change(self, text: str) -> CodePagePreview:
        """Say what `write()` would do with this text, without writing it.

        Args:
            text: The page's whole new text.

        Returns:
            A `CodePagePreview`, with a diff against the page as it is now.

        Raises:
            BadRequestError: The page is a home page.
            NotFoundError: There's no page with that ID.
            PolicyRefusedError: The client's policy doesn't allow code pages. Nothing was sent.
        """
        wanted = check_text(text)
        return build_preview(self._ref, await self._current(), wanted)

    async def write(self, text: str, *, expected_sha256: str | None = None) -> CodePageWriteResult:
        """Create the page, or replace its text.

        A name that isn't in use makes a new page, and a name in use overwrites that page, keeping
        its ID. Quickbase keeps no history, so the result holds what was overwritten, and
        Quickbase has no way to delete a page. It can't check the page hasn't changed at the
        moment it writes, so a change just before this one can still be overwritten.

        Args:
            text: The page's whole new text. Line endings are written as LF.
            expected_sha256: The hash of the version you expect to replace, from `read()` or
                `preview_change()`. If the page differs, nothing is written.

        Returns:
            A `CodePageWriteResult`, with what was there before.

        Raises:
            CodePageChangedError: The page isn't the expected version. Nothing was written.
            BadRequestError: The page is a home page, or Quickbase couldn't save it, as for a page
                of several megabytes.
            NotFoundError: There's no page with that ID.
            PolicyRefusedError: The client's policy doesn't allow writing code pages. Nothing was
                sent.
        """
        wanted = check_text(text)
        current = await self._current()
        found = None if current is None else current.sha256
        if expected_sha256 is not None and found != expected_sha256:
            raise CodePageChangedError(
                "The page isn't the version you expected, so nothing was written. Read it again."
            )
        return await self._send(wanted, current)

    async def _send(self, text: str, current: CodePageContent | None) -> CodePageWriteResult:
        fields: dict[str, str | int] = {**self._write_target(), "pagetype": 1, "pagebody": text}
        root = await self._transport.xml.call(WRITE_PAGE, self._app_id, fields)
        page_id = parse(page_id_from_xml, root, "code page")
        return CodePageWriteResult(
            content=self._content(text, page_id), previous=current, created=current is None
        )

    def _write_target(self) -> dict[str, str | int]:
        return {"pageid" if isinstance(self._ref, int) else "pagename": self._ref}

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self._ref!r}, app={self._app_id!r})"


class AsyncAppOperation:
    """One app operation, for a model's tool call. Create one with `app.operation()`."""

    def __init__(
        self,
        app: AsyncApp,
        name: AppOperationName,
        input_schema: dict[str, Any],
        max_changes: int = DEFAULT_MAX_CHANGES,
    ) -> None:
        self._app = app
        self._name: AppOperationName = name
        self._schema = input_schema
        self._max_changes = max_changes

    @property
    def name(self) -> AppOperationName:
        """What the operation does, such as `preview_schema_changes`."""
        return self._name

    @property
    def input_schema(self) -> dict[str, Any]:
        """The JSON Schema of the arguments a model may send, for a tool's input.

        It's self-contained, with no `$ref`, and a new dictionary each time, so you can add to it.
        """
        return copy_schema(self._schema)

    async def run(self, arguments: Mapping[str, Any]) -> Any:
        """Check a model's arguments, and run the operation.

        Text a code page holds is untrusted input, as field values are.

        Args:
            arguments: The arguments from the model's tool call.

        Returns:
            For `describe_schema`, a list of `TableSchema`. For `preview_schema_changes`, a
            `SchemaPlan`, whose `confirmation` `apply_schema_changes` needs, unless the plan has
            blockers or changes nothing. For `apply_schema_changes`, a `SchemaChangeResult`. For
            `list_code_pages`, a list of `CodePageInfo`. For `read_code_page`, a
            `CodePageContent`. For `preview_code_page_change`, a `CodePagePreview`, whose
            `confirmation` `apply_code_page_change` needs. For `apply_code_page_change`, a
            `CodePageWriteResult`. `tool_result()` takes each.

        Raises:
            InvalidValueError: An argument can't be used. Nothing was sent.
            InvalidConfirmationError: An `apply_` operation has no confirmation, or one that
                doesn't match these arguments and the app as it is now. Nothing was changed.
            SchemaChangeError: A change failed while applying. Its `result` says which were made.
        """
        if not isinstance(arguments, Mapping):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise InvalidValueError("The arguments must be an object.")
        if self._name in CODE_PAGE_OPERATIONS:
            arguments = normalize_page_arguments(arguments)
        unknown = sorted(set(arguments) - set(self._schema["properties"]))
        if unknown:
            raise InvalidValueError(f"This tool doesn't take: {', '.join(unknown)}.")
        if self._name in CODE_PAGE_OPERATIONS:
            return await self._run_code_page(arguments)
        return await self._run_schema(arguments)

    async def _run_code_page(self, arguments: Mapping[str, Any]) -> Any:
        if self._name == "list_code_pages":
            return await self._app.code_pages()
        ref = check_ref(arguments.get("code_page"))
        page = self._app.code_page(ref)
        if self._name == "read_code_page":
            return await page.read()
        text = check_text(arguments.get("text"))
        current = await page._current()  # pyright: ignore[reportPrivateUsage]
        transport = self._app._transport  # pyright: ignore[reportPrivateUsage]
        bound = code_page_binding(
            self._app.id,
            ref,
            text_sha256(text),
            None if current is None else current.sha256,
            transport.policy_hash,
        )
        key = transport.confirmation_key
        if self._name == "preview_code_page_change":
            preview = build_preview(ref, current, text)
            if preview.unchanged:
                return preview
            return replace(preview, confirmation=issue_confirmation(key, "code_page", bound))
        check_confirmation(key, "code_page", arguments.get("confirmation"), bound)
        return await page._send(text, current)  # pyright: ignore[reportPrivateUsage]

    async def _run_schema(self, arguments: Mapping[str, Any]) -> Any:
        if self._name == "describe_schema":
            return await self._describe(arguments.get("tables"))
        changes = changes_from_json(arguments.get("changes"), most=self._max_changes)
        offered = {item["properties"]["action"]["const"] for item in self._actions()}
        for position, change in enumerate(changes):
            if change_to_json(change)["action"] not in offered:
                actions = ", ".join(sorted(offered))
                raise InvalidValueError(
                    f"changes[{position}].action isn't one this tool offers: {actions}."
                )
        plan = await AsyncPlanner(self._app).plan(changes)
        transport = self._app._transport  # pyright: ignore[reportPrivateUsage]
        bound = schema_binding(
            self._app.id, canonical_changes(changes), plan.fingerprint, transport.rules_hash
        )
        key = transport.confirmation_key
        if self._name == "preview_schema_changes":
            if plan.blockers or not plan.has_changes:
                return plan
            return replace(plan, confirmation=issue_confirmation(key, "schema", bound))
        check_confirmation(key, "schema", arguments.get("confirmation"), bound)
        return await apply_checked(self._app, plan)

    def _actions(self) -> list[dict[str, Any]]:
        return self._schema["properties"]["changes"]["items"]["oneOf"]

    async def _describe(self, wanted: Any) -> list[TableSchema]:
        tables = await self._app.tables(refresh=True)
        if wanted is not None:
            if not isinstance(wanted, list) or not all(isinstance(item, str) for item in wanted):  # pyright: ignore[reportUnknownVariableType]
                raise InvalidValueError("tables must be a list of table names.")
            names = {item.casefold() for item in cast(list[str], wanted)}
            known = {item.name.casefold() for item in tables}
            missing = sorted(names - known)
            if missing:
                raise InvalidValueError(f"There's no table {missing[0]!r}.")
            tables = [item for item in tables if item.name.casefold() in names]

        async def described(info: TableInfo) -> TableSchema:
            table = self._app.table(info.id)
            return TableSchema(
                info=info,
                fields=tuple(await table.fields(refresh=True)),
                relationships=tuple(await table.relationships(refresh=True)),
            )

        return await in_parallel(described, tables)

    def __repr__(self) -> str:
        return f"{type(self).__name__}({self._name!r}, app={self._app.id!r})"


def _created_fields(payload: Any) -> list[Mapping[str, Any]]:
    """The fields a new relationship made on the child: its foreign key and lookups."""
    if not isinstance(payload, Mapping):
        return []
    data = cast(Mapping[str, Any], payload)
    found: list[Mapping[str, Any]] = []
    key = data.get("foreignKeyField")
    if isinstance(key, Mapping) and "id" in key:
        found.append(cast(Mapping[str, Any], key))
    for item in data.get("lookupFields") or ():
        if isinstance(item, Mapping) and "id" in item:
            found.append(cast(Mapping[str, Any], item))
    return found
