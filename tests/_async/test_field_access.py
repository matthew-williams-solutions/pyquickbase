"""What each role may do with each field."""

from typing import Any

import httpx
import pytest

from pyquickbase import (
    AsyncQuickbase,
    InvalidResponseError,
    PermissionDeniedError,
    PolicyRefusedError,
    allow,
)
from tests.policy_helpers import bind

pytestmark = pytest.mark.anyio

TASKS = "bqtasks"


def field(field_id: int, label: str, *access: str) -> dict[str, Any]:
    roles = [
        {"roleId": 10 + at, "role": f"Role {at}", "permissionType": word, "extra": "x"}
        for at, word in enumerate(access)
    ]
    made: dict[str, Any] = {"id": field_id, "label": label, "fieldType": "text"}
    return {**made, "permissions": roles} if access else made


def client(fields: list[dict[str, Any]], **kwargs: Any) -> AsyncQuickbase:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v1/tables":
            return httpx.Response(200, json=[{"id": TASKS, "name": "Tasks", "keyFieldId": 3}])
        assert request.url.path == "/v1/fields"
        assert request.url.params["includeFieldPerms"] == "true"
        return httpx.Response(200, json=fields)

    http = httpx.AsyncClient(transport=httpx.MockTransport(answer))
    return AsyncQuickbase(realm="acme", token="t", http_client=http, **kwargs)


async def test_each_role_is_listed_for_each_field() -> None:
    fields = [field(6, "Title", "Modify", "View"), field(7, "Hours", "None", "Modify")]
    async with client(fields) as qb:
        found = await qb.app("bq1234567").table("Tasks").field_access()
    assert [(item.label, item.role_id, item.role, item.access) for item in found] == [
        ("Title", 10, "Role 0", "Modify"),
        ("Title", 11, "Role 1", "View"),
        ("Hours", 10, "Role 0", "None"),
        ("Hours", 11, "Role 1", "Modify"),
    ]


async def test_access_quickbase_leaves_out_is_refused_rather_than_empty() -> None:
    async with client([field(6, "Title", "Modify"), field(7, "Hours")]) as qb:
        with pytest.raises(PermissionDeniedError, match="edit the app's structure"):
            await qb.app("bq1234567").table("Tasks").field_access()


async def test_a_policy_leaves_out_the_fields_it_hides() -> None:
    policy = bind(
        allow.read(TASKS, ["Title"]), allow.schema(TASKS, "update_field", fields=["Title"])
    )
    fields = [field(6, "Title", "View"), field(7, "Hours", "None")]
    async with client(fields, policy=policy) as qb:
        found = await qb.app("bq1234567").table("Tasks").field_access()
    assert [(item.label, item.access) for item in found] == [("Title", "View")]


async def test_a_policy_that_changes_no_schema_hides_it() -> None:
    policy = bind(allow.read(TASKS), allow.update(TASKS, ["Title"]))
    async with client([field(6, "Title", "View")], policy=policy) as qb:
        with pytest.raises(PolicyRefusedError, match="may change how the table is built"):
            await qb.app("bq1234567").table("Tasks").field_access()


async def test_a_response_of_the_wrong_shape_is_refused() -> None:
    broken = field(6, "Title")
    broken["permissions"] = [{"role": "Viewer"}]
    async with client([broken]) as qb:
        with pytest.raises(InvalidResponseError):
            await qb.app("bq1234567").table("Tasks").field_access()
