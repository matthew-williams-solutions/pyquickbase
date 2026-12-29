"""Send one logical request: auth, headers, retries, and error mapping."""

import secrets
from collections.abc import Callable, Mapping
from typing import Any, TypeVar, cast

import anyio
import httpx

from .._bound import BoundPolicy
from .._config import build_url, is_read
from .._decision import PolicyDecision
from .._models import app_info_from_api, parse
from .._query import where_field_ids
from .._read_request import ReadRequest, describe_read
from .._response import error_from_response, error_from_transport, parse_response
from .._retry import RetryPolicy, parse_retry_after
from .._write_request import WriteRequest, describe_write
from ..errors import APIError, InvalidResponseError, PolicyRefusedError
from ._xml_transport import AsyncXmlTransport

# Failures where nothing reached Quickbase, so any request is safe to send again.
_NOT_SENT = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
# Failures after a request may have reached Quickbase, which only a read is safe to send again.
_READ_FAILURES = (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)
# A gateway or overloaded server, which only a read is safe to send again.
_READ_RETRY_STATUSES = frozenset({502, 503, 504})

# How many records one query checks against a row limit before an update.
_IDS_PER_CHECK = 100

_T = TypeVar("_T")


def _record_ids(json: Any) -> set[int] | None:
    """The Record ID# each row of an update names, or None if any can't be read."""
    found: set[int] = set()
    for row in cast(list[Mapping[str, Any]], cast(Mapping[str, Any], json)["data"]):
        cell = row.get("3")
        value = cast(Mapping[str, Any], cell).get("value") if isinstance(cell, Mapping) else None
        if isinstance(value, str) and value.isascii() and value.isdigit():
            value = int(value)
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            return None
        found.add(value)
    return found


async def run_blocking(work: Callable[..., _T], *args: Any) -> _T:
    """Run file work, which the async client does on a worker thread, to keep its loop free."""
    return await anyio.to_thread.run_sync(work, *args)


class AsyncTransport:
    def __init__(
        self,
        *,
        realm: str,
        auth: httpx.Auth,
        base_url: str,
        retry: RetryPolicy,
        timeout: float,
        user_agent: str,
        http_client: httpx.AsyncClient | None,
        policy: BoundPolicy | None = None,
        confirmation_key: bytes | None = None,
    ) -> None:
        self.realm = realm
        # Signs the confirmations previews return. Without a shared key, each client makes its own,
        # so a confirmation only works with operations from the client that issued it.
        self.confirmation_key = (
            secrets.token_bytes(32) if confirmation_key is None else confirmation_key
        )
        # Replaced, never changed, when this client creates a table.
        self.policy = policy
        self.xml = AsyncXmlTransport(self)
        self.base_url = base_url
        self.user_agent = user_agent
        self._auth = auth
        self._retry = retry
        self._headers = {"QB-Realm-Hostname": realm, "User-Agent": user_agent}
        self._owns_http = http_client is None
        self._http = httpx.AsyncClient(timeout=timeout) if http_client is None else http_client

    async def request(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Any = None,
        key_field_id: int | None = None,
        parent_table_id: str | None = None,
        sources_checked: bool = False,
        report_type: str | None = None,
        summarizing: bool = False,
        timeout: float | None = None,
        counted: bool = False,
    ) -> Any:
        """Send a request, and return its decoded body, trimmed by the policy.

        `report_type` and `summarizing` describe a read the request can't, as `describe_read()`
        explains, and `parent_table_id` a relationship's parent. `sources_checked` says that a
        formula, lookup, or summary field only reads what the client may read, and `counted` that
        a delete was counted against the policy's `max_records`. `request()` on the client can't
        pass any of these.
        """
        method = method.upper()
        json = self._limit_rows(method, path, json)
        written = self._check_write(
            method,
            path,
            params,
            json,
            key_field_id=key_field_id,
            parent_table_id=parent_table_id,
            sources_checked=sources_checked,
            counted=counted,
        )
        read = self._check_read(method, path, params, json, report_type, summarizing)
        if written is not None and written.action == "update":
            await self._check_rows_reached(written, json)
        response = await self._send(method, path, params, json, timeout)
        payload = parse_response(response, method, path)
        if self.policy is not None:
            payload = self.policy._trim_response(read, method, path, payload)  # pyright: ignore[reportPrivateUsage]
        return payload

    async def variable_names(self, app_id: str) -> frozenset[str]:
        """The names of an app's variables, in lowercase, or none if Quickbase doesn't say.

        A client with a policy can't read the app's details, so this is only for checking a formula,
        and gives no values, as apps often keep keys in them."""
        path = f"/apps/{app_id}"
        try:
            payload = parse_response(await self._send("GET", path, None, None, None), "GET", path)
            names = parse(app_info_from_api, payload, "app").variables or ()
            return frozenset(name.casefold() for name in names)
        except (APIError, InvalidResponseError):
            return frozenset()

    @property
    def policy_hash(self) -> str | None:
        """The hash of the client's policy, which a confirmation is bound to."""
        return None if self.policy is None else self.policy.hash

    @property
    def rules_hash(self) -> str | None:
        """The hash of the policy's rules alone, which a schema plan's confirmation is bound to."""
        return None if self.policy is None else self.policy._rules_hash  # pyright: ignore[reportPrivateUsage]

    @property
    def limited(self) -> bool:
        """Whether the client has a policy."""
        return self.policy is not None

    def summary_limit(self, table_id: str) -> int | None:
        """The most records the policy lets `summarize()` read from a table, if any."""
        return None if self.policy is None else self.policy._max_summary_records(table_id)  # pyright: ignore[reportPrivateUsage]

    def record_limit(self, table_id: str) -> int | None:
        """The most records the policy lets one query reach in a table, if any."""
        return None if self.policy is None else self.policy.max_records(table_id)

    def delete_limit(self, table_id: str) -> int | None:
        """The most records the policy lets one delete remove from a table, if any."""
        return None if self.policy is None else self.policy._max_delete(table_id)  # pyright: ignore[reportPrivateUsage]

    def check_write(
        self,
        method: str,
        path: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Any = None,
        parent_table_id: str | None = None,
    ) -> None:
        """Raise what the policy would raise for this write, without sending it.

        A plan uses this to report a change the client would refuse. Formulas, lookups, and
        summaries count as checked, as a plan checks what they read itself.
        """
        self._check_write(
            method.upper(),
            path,
            params,
            json,
            parent_table_id=parent_table_id,
            sources_checked=True,
            counted=True,
        )

    def table_created(self, table_id: str, name: str) -> None:
        """Give the client a new policy that knows the table it just created."""
        if self.policy is not None:
            self.policy = self.policy._with_created(table_id, name)  # pyright: ignore[reportPrivateUsage]

    def fields_created(self, table_id: str, fields: Mapping[int, str]) -> None:
        """Give the client a new policy that knows the fields it just created on a table."""
        if self.policy is not None:
            self.policy = self.policy._with_created_fields(table_id, fields)  # pyright: ignore[reportPrivateUsage]

    def _limit_rows(self, method: str, path: str, json: Any) -> Any:
        """AND the policy's row limit onto a query or delete."""
        if self.policy is None or path not in ("/records/query", "/records"):
            return json
        if (method, path) not in (("POST", "/records/query"), ("DELETE", "/records")):
            return json
        if not isinstance(json, Mapping):
            return json
        body = cast(Mapping[str, Any], json)
        table_id = body.get("from")
        limit = self.policy.row_limit(table_id) if isinstance(table_id, str) else None
        if limit is None:
            return body
        where = body.get("where")
        if not isinstance(where, str) or not where.strip():
            return {**body, "where": limit}
        # Checked alone, because text such as `{a})OR({b}` only balances once it's wrapped.
        if where_field_ids(where) is None:
            raise PolicyRefusedError(
                PolicyDecision(
                    allowed=False,
                    verb="delete" if method == "DELETE" else "read",
                    layer="rows",
                    rule=self.policy._row_limit_rule(cast(str, table_id)),  # pyright: ignore[reportPrivateUsage]
                    reason="Its filter can't be read, so the row limit can't be added to it",
                    table=self.policy._named_table(cast(str, table_id)),  # pyright: ignore[reportPrivateUsage]
                )
            )
        return {**body, "where": f"({limit})AND({where})"}

    def _check_write(
        self,
        method: str,
        path: str,
        params: Mapping[str, Any] | None,
        json: Any,
        *,
        key_field_id: int | None = None,
        parent_table_id: str | None = None,
        sources_checked: bool = False,
        counted: bool = False,
    ) -> WriteRequest | None:
        """Apply the policy to a write, which comes first, so a refused write says so."""
        policy = self.policy
        if policy is None or is_read(method, path):
            return None
        request = describe_write(
            method,
            path,
            json,
            params=params,
            key_field_id=key_field_id,
            parent_table_id=parent_table_id,
        )
        if request.derived and not sources_checked:
            kinds = " and ".join(sorted(request.derived))
            raise PolicyRefusedError(
                PolicyDecision(
                    allowed=False,
                    verb="formula" if "formula" in request.derived else "lookup",
                    layer="derived",
                    reason=f"This client has a policy, so it only makes {kinds} fields through "
                    "methods such as create_field() and ensure_lookup_field(), which check what "
                    f"they read, not {method} {path}",
                )
            )
        decision = policy.decide(request)
        if not decision.allowed:
            raise PolicyRefusedError(decision)
        table_id = request.table_id
        if request.action == "delete" and table_id and not counted:
            most = policy._max_delete(table_id)  # pyright: ignore[reportPrivateUsage]
            if most is not None:
                raise PolicyRefusedError(
                    PolicyDecision(
                        allowed=False,
                        verb="delete",
                        rule=decision.rule,
                        reason=f"The policy allows deleting at most {most} records at once, so "
                        "only table.delete(), which counts them first, can delete here",
                        table=decision.table,
                    )
                )
        if request.action == "upsert" and table_id and policy.row_limit(table_id) is not None:
            raise PolicyRefusedError(
                PolicyDecision(
                    allowed=False,
                    verb="update",
                    layer="rows",
                    rule=policy._row_limit_rule(table_id),  # pyright: ignore[reportPrivateUsage]
                    reason="The table has a row limit, and an upsert can change any record its "
                    "key matches. Use insert(), or update() by Record ID#",
                    table=decision.table,
                )
            )
        return request

    async def _check_rows_reached(self, request: WriteRequest, json: Any) -> None:
        """Refuse an update by Record ID# that names a record outside the table's row limit.

        One query per hundred records asks which of them match the limit. A record someone else
        changes between that query and the write can still slip through.
        """
        policy, table_id = self.policy, request.table_id
        limit = None if policy is None or table_id is None else policy.row_limit(table_id)
        if policy is None or table_id is None or limit is None:
            return
        found = _record_ids(json)
        if found is None:
            raise PolicyRefusedError(
                PolicyDecision(
                    allowed=False,
                    verb="update",
                    layer="rows",
                    rule=policy._row_limit_rule(table_id),  # pyright: ignore[reportPrivateUsage]
                    reason="Its Record ID# values can't be read, so the row limit can't be checked",
                    table=policy._named_table(table_id),  # pyright: ignore[reportPrivateUsage]
                )
            )
        named = sorted(found)
        missing = set(named)
        for start in range(0, len(named), _IDS_PER_CHECK):
            chunk = named[start : start + _IDS_PER_CHECK]
            ids = "OR".join(f"{{3.EX.{item}}}" for item in chunk)
            body = {
                "from": table_id,
                "select": [3],
                "where": f"({limit})AND({ids})",
                "options": {"top": len(chunk)},
            }
            response = await self._send("POST", "/records/query", None, body, None)
            payload = parse_response(response, "POST", "/records/query")
            for row in payload.get("data") or ():
                missing.discard(int(row["3"]["value"]))
        if missing:
            shown = ", ".join(str(item) for item in sorted(missing)[:5])
            more = f" and {len(missing) - 5} more" if len(missing) > 5 else ""
            raise PolicyRefusedError(
                PolicyDecision(
                    allowed=False,
                    verb="update",
                    layer="rows",
                    rule=policy._row_limit_rule(table_id),  # pyright: ignore[reportPrivateUsage]
                    reason=f"Record ID# {shown}{more} isn't within the table's row limit, or "
                    "doesn't exist",
                    table=policy._named_table(table_id),  # pyright: ignore[reportPrivateUsage]
                )
            )

    def _check_read(
        self,
        method: str,
        path: str,
        params: Mapping[str, Any] | None,
        json: Any,
        report_type: str | None,
        summarizing: bool,
    ) -> ReadRequest | None:
        if self.policy is None:
            return None
        read = describe_read(
            method, path, params, json, report_type=report_type, summarizing=summarizing
        )
        if read is not None:
            decision = self.policy.decide(read)
            if not decision.allowed:
                raise PolicyRefusedError(decision)
        return read

    async def get_raw(self, path: str, *, timeout: float | None = None) -> httpx.Response:
        """GET something that isn't JSON, such as a file, with the usual retries and errors."""
        self._check_write("GET", path, None, None)
        self._check_read("GET", path, None, None, None, False)
        response = await self._send("GET", path, None, None, timeout)
        if not response.is_success:
            raise error_from_response(response, "GET", path)
        return response

    async def _send(
        self,
        method: str,
        path: str,
        params: Mapping[str, Any] | None,
        json: Any,
        timeout: float | None = None,
    ) -> httpx.Response:
        # httpx reads timeout=None as "never time out", so only a value given is passed on.
        extra: dict[str, Any] = {} if timeout is None else {"timeout": timeout}
        return await self.send_with_retries(
            method,
            build_url(self.base_url, path),
            path,
            safe_to_repeat=is_read(method, path),
            params=params,
            json=json,
            headers=self._headers,
            **extra,
        )

    async def send_with_retries(
        self,
        method: str,
        url: str,
        path: str,
        *,
        safe_to_repeat: bool,
        status_of: Callable[[httpx.Response], int] | None = None,
        **request: Any,
    ) -> httpx.Response:
        """Send a request, repeating it as far as `safe_to_repeat` and rate limits allow.

        `path` is what an error names. `status_of` is the status a response counts as for retrying,
        for a wire format that reports failures in its body. The last response is returned, even
        when it's a failure, for the caller to turn into an error.
        """
        attempt = 0
        while True:
            try:
                response = await self._http.request(method, url, auth=self._auth, **request)
            except httpx.RequestError as exc:
                retryable = isinstance(exc, _NOT_SENT) or (
                    safe_to_repeat and isinstance(exc, _READ_FAILURES)
                )
                if not retryable or attempt >= self._retry.max_retries:
                    raise error_from_transport(exc, method, path) from exc
                delay = self._retry.backoff(attempt)
            else:
                if attempt >= self._retry.max_retries:
                    return response
                status = response.status_code if status_of is None else status_of(response)
                if safe_to_repeat and status in _READ_RETRY_STATUSES:
                    await anyio.sleep(self._retry.backoff(attempt))
                    attempt += 1
                    continue
                if status != 429:
                    return response
                retry_after = parse_retry_after(response.headers.get("retry-after"))
                wait = self._retry.rate_limit_delay(attempt, retry_after)
                if wait is None:
                    return response
                delay = wait
            await anyio.sleep(delay)
            attempt += 1

    async def aclose(self) -> None:
        """Close the HTTP client, unless the caller supplied it and so still owns it."""
        if self._owns_http:
            await self._http.aclose()
