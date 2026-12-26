"""Writing user fields by email through an operation, which checks that each address is a user's,
as Quickbase makes a new user of one it doesn't know."""

import json
from typing import Any
from xml.etree import ElementTree

import httpx
import pytest

from pyquickbase import AsyncQuickbase, InvalidValueError, allow

from ..policy_helpers import bind
from ..xml_fake import USER, envelope, failure

pytestmark = pytest.mark.anyio

TASKS = "bqtasks"
FIELDS = [
    {"id": 3, "label": "Record ID#", "fieldType": "recordid"},
    {"id": 6, "label": "Title", "fieldType": "text"},
    {"id": 7, "label": "Owner", "fieldType": "user"},
    {"id": 8, "label": "Team", "fieldType": "multiuser"},
]
USERS = {"ann@example.com", "bo@example.com"}


class Fake:
    def __init__(self) -> None:
        self.looked_up: list[str] = []
        self.written: list[Any] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/v1")
        if path == "/db/main":
            email = ElementTree.fromstring(request.content).findtext("email") or ""
            self.looked_up.append(email)
            if email.casefold() in USERS:
                return httpx.Response(200, content=envelope("API_GetUserInfo", USER))
            return httpx.Response(
                400, content=failure("API_GetUserInfo", 2, "Invalid input", "Does not exist.")
            )
        if path == "/tables":
            return httpx.Response(200, json=[{"id": TASKS, "name": "Tasks", "keyFieldId": 3}])
        if path == "/fields":
            return httpx.Response(200, json=FIELDS)
        if path == "/reports":
            return httpx.Response(200, json=[])
        self.written.append(json.loads(request.content))
        metadata = {"createdRecordIds": [2], "updatedRecordIds": [], "unchangedRecordIds": []}
        return httpx.Response(200, json={"metadata": metadata})


def client(fake: Fake, **kwargs: Any) -> AsyncQuickbase:
    http = httpx.AsyncClient(transport=httpx.MockTransport(fake))
    return AsyncQuickbase(realm="acme", token="t", http_client=http, **kwargs)


def bound(*, user_emails: bool) -> Any:
    return bind(
        allow.read(TASKS, [3, 6, 7, 8], user_emails=user_emails),
        allow.insert(TASKS, [6, 7, 8]),
        tables={TASKS: ("Tasks", FIELDS)},
        app_id="bq1234567",
    )


async def test_a_user_field_is_written_by_email_once_each_address_is_checked() -> None:
    fake = Fake()
    async with client(fake, policy=bound(user_emails=True)) as qb:
        insert = await qb.app("bq1234567").table("Tasks").operation("insert")
        shown = insert.input_schema["properties"]["records"]["items"]["properties"]
        assert "email address" in shown["Owner"]["description"]
        record = {
            "Title": "a",
            "Owner": " Ann@example.com ",
            "Team": ["ann@example.com", "bo@example.com"],
        }
        await insert.run({"records": [record]})
    assert fake.looked_up == ["Ann@example.com", "bo@example.com"]
    [row] = fake.written[0]["data"]
    assert row["7"] == {"value": "Ann@example.com"}
    assert row["8"] == {"value": ["ann@example.com", "bo@example.com"]}


async def test_an_address_no_user_has_is_refused_before_anything_is_written() -> None:
    fake = Fake()
    async with client(fake, policy=bound(user_emails=True)) as qb:
        insert = await qb.app("bq1234567").table("Tasks").operation("preview_insert")
        with pytest.raises(InvalidValueError, match="No Quickbase user has the email address"):
            await insert.run({"records": [{"Title": "a", "Owner": "typo@example.com"}]})
    assert not fake.written


async def test_user_fields_arent_offered_where_emails_are_hidden() -> None:
    fake = Fake()
    async with client(fake, policy=bound(user_emails=False)) as qb:
        insert = await qb.app("bq1234567").table("Tasks").operation("insert")
        record = insert.input_schema["properties"]["records"]["items"]["properties"]
        assert "Owner" not in record
        with pytest.raises(InvalidValueError, match="Owner can be read, but this tool may not"):
            await insert.run({"records": [{"Title": "a", "Owner": "ann@example.com"}]})
    assert fake.looked_up == []


@pytest.mark.parametrize("team", ["ann@example.com", ["ann@example.com", "not an address"]])
async def test_a_list_of_users_takes_only_email_addresses(team: Any) -> None:
    fake = Fake()
    async with client(fake, policy=bound(user_emails=True)) as qb:
        insert = await qb.app("bq1234567").table("Tasks").operation("insert")
        with pytest.raises(InvalidValueError, match="must be a list of email addresses"):
            await insert.run({"records": [{"Title": "a", "Team": team}]})
    assert fake.looked_up == []
