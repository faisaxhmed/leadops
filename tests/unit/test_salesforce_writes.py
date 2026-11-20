import inspect
import json
import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from leadops.config import Settings
from leadops.integrations import salesforce_adapter
from leadops.integrations.salesforce_adapter import (
    CREATE_FIELDS,
    KEY_FIELDS,
    SalesforceAdapter,
    SalesforceAPIError,
    SalesforceWriteFailed,
    SalesforceWriteUncertain,
)

INSTANCE = "https://instance.my.salesforce.com"
TOKEN_PATH = "/services/oauth2/token"
BASE = "/services/data/v62.0"
LEAD_ID = "00QjV0000067B1hUAE"
TASK_ID = "00TjV00000A1b2cUAB"
CONTACT_ID = "003jV000004XyZaQAK"

LEAD_FIELDS = {
    "FirstName": "Kari",
    "LastName": "Nordmann",
    "Company": "Fjord Bakeri",
    "Email": "kari@fjordbakeri.no",
    "LeadSource": "Email",
    "Status": "Open - Not Contacted",
    "LeadOps_Key__c": "gmail:18c2f0a9b7d3e1f4",
}
TASK_FIELDS = {
    "WhoId": CONTACT_ID,
    "Subject": "Follow up: office cleaning enquiry",
    "Priority": "Normal",
    "Status": "Not Started",
    "LeadOps_Action_Key__c": "task:8f2c7a1e4b3d4c5e9f6a1b2c3d4e5f60",
}

Responder = Callable[[httpx.Request], httpx.Response]


def created(record_id: str) -> Responder:
    return lambda request: httpx.Response(
        201, json={"id": record_id, "success": True, "errors": []}
    )


def error(status: int, code: str, message: str = "details") -> Responder:
    return lambda request: httpx.Response(status, json=[{"errorCode": code, "message": message}])


class FakeOrg:
    """A Salesforce org that records every request and answers from configuration."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.key_fields: dict[str, dict[str, Any] | None] = {
            "Lead": {
                "name": "LeadOps_Key__c",
                "unique": True,
                "externalId": True,
                "caseSensitive": False,
            },
            "Task": {
                "name": "LeadOps_Action_Key__c",
                "unique": True,
                "externalId": True,
                "caseSensitive": False,
            },
        }
        self.create: list[Responder] = []
        self.token: list[Responder] = []
        self.describe_error: Responder | None = None
        self.records: list[dict[str, Any]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        path = request.url.path
        if path == TOKEN_PATH:
            if self.token:
                return self.token.pop(0)(request)
            return httpx.Response(200, json={"access_token": "token-1", "instance_url": INSTANCE})
        if path.endswith("/describe"):
            if self.describe_error:
                return self.describe_error(request)
            sobject = path.split("/")[-2]
            field = self.key_fields[sobject]
            fields = [{"name": "Id"}, *([field] if field else [])]
            return httpx.Response(200, json={"name": sobject, "fields": fields})
        if path == f"{BASE}/query":
            return httpx.Response(
                200, json={"records": self.records, "done": True, "totalSize": len(self.records)}
            )
        if request.method == "POST" and self.create:
            return self.create.pop(0)(request)
        raise AssertionError(f"Unexpected request {request.method} {path}")

    def calls(self, method: str, path_part: str = "") -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method and path_part in r.url.path]

    @property
    def creates(self) -> list[httpx.Request]:
        return self.calls("POST", "/sobjects/")


@pytest.fixture
def org() -> FakeOrg:
    return FakeOrg()


@pytest.fixture
def adapter(settings: Settings, org: FakeOrg) -> SalesforceAdapter:
    return SalesforceAdapter(settings, client=httpx.Client(transport=httpx.MockTransport(org)))


def assert_only_get_and_post(org: FakeOrg) -> None:
    assert {request.method for request in org.requests} <= {"GET", "POST"}
    for request in org.calls("POST"):
        assert request.url.path in (
            TOKEN_PATH,
            f"{BASE}/sobjects/Lead/",
            f"{BASE}/sobjects/Task/",
        )


# Successful creates


def test_lead_create_posts_exactly_the_given_fields(
    adapter: SalesforceAdapter, org: FakeOrg
) -> None:
    org.create.append(created(LEAD_ID))
    assert adapter.create_record("Lead", LEAD_FIELDS) == LEAD_ID
    (request,) = org.creates
    assert request.url.path == f"{BASE}/sobjects/Lead/"
    assert request.headers["Authorization"] == "Bearer token-1"
    assert request.headers["Sforce-Duplicate-Rule-Header"] == "allowSave=false"
    assert request.headers["Content-Type"] == "application/json"
    assert json.loads(request.content) == LEAD_FIELDS
    assert_only_get_and_post(org)


def test_allow_duplicate_save_is_sent_only_when_chosen(
    adapter: SalesforceAdapter, org: FakeOrg
) -> None:
    org.create.append(created(LEAD_ID))
    adapter.create_record("Lead", LEAD_FIELDS, allow_duplicate_save=True)
    assert org.creates[0].headers["Sforce-Duplicate-Rule-Header"] == "allowSave=true"


def test_task_create_has_no_duplicate_rule_header(adapter: SalesforceAdapter, org: FakeOrg) -> None:
    org.create.append(created(TASK_ID))
    assert adapter.create_record("Task", TASK_FIELDS) == TASK_ID
    (request,) = org.creates
    assert request.url.path == f"{BASE}/sobjects/Task/"
    assert "Sforce-Duplicate-Rule-Header" not in request.headers
    with pytest.raises(ValueError):
        adapter.create_record("Task", TASK_FIELDS, allow_duplicate_save=True)


def test_key_field_is_described_once_after_it_is_confirmed(
    adapter: SalesforceAdapter, org: FakeOrg
) -> None:
    org.create.extend([created(LEAD_ID), created(LEAD_ID)])
    adapter.create_record("Lead", LEAD_FIELDS)
    adapter.create_record("Lead", LEAD_FIELDS)
    assert len(org.calls("GET", "/sobjects/Lead/describe")) == 1


# Definite failures: nothing was written


def test_duplicate_key_is_a_definite_failure_and_never_an_update(
    adapter: SalesforceAdapter, org: FakeOrg
) -> None:
    org.create.append(
        error(400, "DUPLICATE_VALUE", f"duplicate value found: LeadOps_Key__c on {LEAD_ID}")
    )
    with pytest.raises(SalesforceWriteFailed) as raised:
        adapter.create_record("Lead", LEAD_FIELDS)
    assert (raised.value.status_code, raised.value.error_code) == (400, "DUPLICATE_VALUE")
    assert len(org.creates) == 1
    assert_only_get_and_post(org)


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (400, "DUPLICATES_DETECTED"),
        (400, "INVALID_FIELD"),
        (400, "REQUIRED_FIELD_MISSING"),
        (400, "FIELD_CUSTOM_VALIDATION_EXCEPTION"),
        (400, "INVALID_OR_NULL_FOR_RESTRICTED_PICKLIST"),
        (400, "INVALID_CROSS_REFERENCE_KEY"),
        (403, "REQUEST_LIMIT_EXCEEDED"),
        (404, "NOT_FOUND"),
    ],
)
def test_rejections_are_definite_failures(
    adapter: SalesforceAdapter, org: FakeOrg, status: int, code: str
) -> None:
    org.create.append(error(status, code))
    with pytest.raises(SalesforceWriteFailed) as raised:
        adapter.create_record("Lead", LEAD_FIELDS)
    assert (raised.value.status_code, raised.value.error_code) == (status, code)
    assert len(org.creates) == 1


def test_a_4xx_without_a_salesforce_body_is_still_definite(
    adapter: SalesforceAdapter, org: FakeOrg
) -> None:
    org.create.append(lambda request: httpx.Response(400, text="<html>bad request</html>"))
    with pytest.raises(SalesforceWriteFailed) as raised:
        adapter.create_record("Lead", LEAD_FIELDS)
    assert raised.value.error_code == "UNKNOWN"
    assert "html" not in str(raised.value)


@pytest.mark.parametrize(
    ("sobject", "fields"),
    [
        ("Lead", {**LEAD_FIELDS, "Id": LEAD_ID}),
        ("Lead", {**LEAD_FIELDS, "OwnerId": "005000000000000AAA"}),
        ("Lead", {**LEAD_FIELDS, "Description": "free text"}),
        ("Lead", {k: v for k, v in LEAD_FIELDS.items() if k != "LeadOps_Key__c"}),
        ("Lead", {**LEAD_FIELDS, "LeadOps_Key__c": "GMAIL:18C2"}),
        ("Lead", {**LEAD_FIELDS, "LeadOps_Key__c": "gmail:x' OR Id != '"}),
        ("Lead", {**LEAD_FIELDS, "LeadOps_Key__c": "x" * 65}),
        ("Lead", {**LEAD_FIELDS, "Company": None}),
        ("Lead", {**LEAD_FIELDS, "LeadOps_Action_Key__c": "task:1"}),
        ("Task", {**TASK_FIELDS, "WhatId": "001jV000003AbCdQAK"}),
        ("Task", {**TASK_FIELDS, "IsDeleted": "true"}),
        ("Account", {"Name": "Fjord Bakeri"}),
        ("Contact", {"LastName": "Nordmann"}),
    ],
)
def test_invalid_fields_are_refused_before_anything_is_sent(
    adapter: SalesforceAdapter, org: FakeOrg, sobject: str, fields: dict[str, Any]
) -> None:
    with pytest.raises(ValueError):
        adapter.create_record(sobject, fields)  # type: ignore[arg-type]
    assert org.requests == []


# Authentication


def test_token_failure_before_the_create_is_definite(
    adapter: SalesforceAdapter, org: FakeOrg
) -> None:
    org.token.append(
        lambda request: httpx.Response(
            400, json={"error": "invalid_client", "error_description": "secret is wrong"}
        )
    )
    with pytest.raises(SalesforceWriteFailed) as raised:
        adapter.create_record("Lead", LEAD_FIELDS)
    assert raised.value.error_code == "invalid_client"
    assert "test-client-secret" not in str(raised.value)
    assert org.creates == []


def test_token_timeout_before_the_create_is_definite(
    adapter: SalesforceAdapter, org: FakeOrg
) -> None:
    def timeout(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("token", request=request)

    org.token.append(timeout)
    with pytest.raises(SalesforceWriteFailed) as raised:
        adapter.create_record("Lead", LEAD_FIELDS)
    assert raised.value.error_code == "TIMEOUT"
    assert org.creates == []


def test_401_on_create_reauthenticates_and_sends_once_more(
    adapter: SalesforceAdapter, org: FakeOrg
) -> None:
    org.create.extend([error(401, "INVALID_SESSION_ID"), created(LEAD_ID)])
    assert adapter.create_record("Lead", LEAD_FIELDS) == LEAD_ID
    assert len(org.creates) == 2
    assert len(org.calls("POST", TOKEN_PATH)) == 2


def test_401_twice_is_a_definite_failure(adapter: SalesforceAdapter, org: FakeOrg) -> None:
    org.create.extend([error(401, "INVALID_SESSION_ID"), error(401, "INVALID_SESSION_ID")])
    with pytest.raises(SalesforceWriteFailed) as raised:
        adapter.create_record("Lead", LEAD_FIELDS)
    assert (raised.value.status_code, raised.value.error_code) == (401, "INVALID_SESSION_ID")
    assert len(org.creates) == 2


def test_failed_reauthentication_after_401_is_definite(
    adapter: SalesforceAdapter, org: FakeOrg
) -> None:
    org.create.append(error(401, "INVALID_SESSION_ID"))
    adapter.authenticate()
    org.token.append(lambda request: httpx.Response(400, json={"error": "invalid_grant"}))
    with pytest.raises(SalesforceWriteFailed) as raised:
        adapter.create_record("Lead", LEAD_FIELDS)
    assert raised.value.error_code == "invalid_grant"
    assert len(org.creates) == 1


# Uncertain outcomes: may have been applied


def _raise(exception: type[Exception]) -> Responder:
    def respond(request: httpx.Request) -> httpx.Response:
        raise exception("failure", request=request)  # type: ignore[call-arg]

    return respond


@pytest.mark.parametrize(
    ("exception", "code"),
    [
        (httpx.ReadTimeout, "TIMEOUT"),
        (httpx.WriteTimeout, "TIMEOUT"),
        (httpx.ConnectTimeout, "TIMEOUT"),
        (httpx.ReadError, "TRANSPORT_ERROR"),
        (httpx.RemoteProtocolError, "TRANSPORT_ERROR"),
        (httpx.ConnectError, "TRANSPORT_ERROR"),
    ],
)
def test_timeouts_and_transport_errors_are_uncertain(
    adapter: SalesforceAdapter, org: FakeOrg, exception: type[Exception], code: str
) -> None:
    org.create.append(_raise(exception))
    with pytest.raises(SalesforceWriteUncertain) as raised:
        adapter.create_record("Lead", LEAD_FIELDS)
    assert raised.value.error_code == code
    assert len(org.creates) == 1


@pytest.mark.parametrize("status", [500, 502, 503, 504, 300, 302])
def test_5xx_and_unexpected_statuses_are_uncertain(
    adapter: SalesforceAdapter, org: FakeOrg, status: int
) -> None:
    org.create.append(error(status, "SERVER_ERROR"))
    with pytest.raises(SalesforceWriteUncertain) as raised:
        adapter.create_record("Lead", LEAD_FIELDS)
    assert raised.value.status_code == status
    assert len(org.creates) == 1


@pytest.mark.parametrize(
    "response",
    [
        lambda request: httpx.Response(201, text="not json"),
        lambda request: httpx.Response(201, json={"success": True}),
        lambda request: httpx.Response(201, json={"id": LEAD_ID, "success": False}),
        lambda request: httpx.Response(201, json={"id": TASK_ID, "success": True}),
        lambda request: httpx.Response(201, json={"id": "00QjV00000", "success": True}),
        lambda request: httpx.Response(200, json=[{"id": LEAD_ID}]),
        lambda request: httpx.Response(204),
    ],
    ids=["not-json", "no-id", "not-success", "wrong-object", "short-id", "list", "no-content"],
)
def test_success_status_without_a_usable_id_is_uncertain(
    adapter: SalesforceAdapter, org: FakeOrg, response: Responder
) -> None:
    org.create.append(response)
    with pytest.raises(SalesforceWriteUncertain) as raised:
        adapter.create_record("Lead", LEAD_FIELDS)
    assert raised.value.error_code == "INVALID_RESPONSE"


def test_write_errors_are_salesforce_api_errors() -> None:
    assert issubclass(SalesforceWriteFailed, SalesforceAPIError)
    assert issubclass(SalesforceWriteUncertain, SalesforceAPIError)
    assert not issubclass(SalesforceWriteUncertain, SalesforceWriteFailed)
    assert not issubclass(SalesforceWriteFailed, SalesforceWriteUncertain)


# Key-field uniqueness gate (OI-21)


@pytest.mark.parametrize(
    "field",
    [
        {"name": "LeadOps_Action_Key__c", "unique": False, "externalId": True},
        {"name": "LeadOps_Action_Key__c", "unique": True, "externalId": False},
        {"name": "LeadOps_Action_Key__c", "unique": "true", "externalId": True},
        {"name": "LeadOps_Action_Key__c"},
        None,
    ],
    ids=["not-unique", "not-external-id", "string-true", "no-attributes", "missing"],
)
def test_task_writes_are_blocked_until_the_key_is_unique(
    adapter: SalesforceAdapter, org: FakeOrg, field: dict[str, Any] | None
) -> None:
    org.key_fields["Task"] = field
    with pytest.raises(SalesforceWriteFailed) as raised:
        adapter.create_record("Task", TASK_FIELDS)
    assert raised.value.error_code == "KEY_FIELD_NOT_UNIQUE"
    assert org.creates == []


def test_lead_writes_need_a_unique_key_too(adapter: SalesforceAdapter, org: FakeOrg) -> None:
    org.key_fields["Lead"] = {"name": "LeadOps_Key__c", "unique": False, "externalId": True}
    with pytest.raises(SalesforceWriteFailed):
        adapter.create_record("Lead", LEAD_FIELDS)
    assert org.creates == []


def test_a_key_fixed_in_setup_is_picked_up_without_restart(
    adapter: SalesforceAdapter, org: FakeOrg
) -> None:
    org.key_fields["Task"] = {"name": "LeadOps_Action_Key__c", "unique": False, "externalId": True}
    with pytest.raises(SalesforceWriteFailed):
        adapter.create_record("Task", TASK_FIELDS)
    org.key_fields["Task"] = {"name": "LeadOps_Action_Key__c", "unique": True, "externalId": True}
    org.create.append(created(TASK_ID))
    assert adapter.create_record("Task", TASK_FIELDS) == TASK_ID


def test_describe_failure_blocks_the_write_as_definite(
    adapter: SalesforceAdapter, org: FakeOrg
) -> None:
    org.describe_error = error(500, "UNKNOWN_EXCEPTION")
    with pytest.raises(SalesforceWriteFailed) as raised:
        adapter.create_record("Task", TASK_FIELDS)
    assert raised.value.error_code == "UNKNOWN_EXCEPTION"
    assert org.creates == []


def test_key_field_status_reports_the_describe_attributes(
    adapter: SalesforceAdapter, org: FakeOrg
) -> None:
    status = adapter.key_field_status("Task")
    assert (status.exists, status.unique, status.external_id, status.case_sensitive) == (
        True,
        True,
        True,
        False,
    )
    assert status.enforces_uniqueness


# Reconciliation lookup


def test_find_by_key_queries_the_key_field_and_projects_create_fields(
    adapter: SalesforceAdapter, org: FakeOrg
) -> None:
    org.records = [{"attributes": {"type": "Lead"}, "Id": LEAD_ID, **LEAD_FIELDS, "Phone": "+47 1"}]
    records = adapter.find_by_key("Lead", "gmail:18c2f0a9b7d3e1f4")
    (query,) = org.calls("GET", "/query")
    assert query.url.params["q"] == (
        "SELECT Id, Company, Email, FirstName, LastName, LeadOps_Key__c, LeadSource, Status "
        "FROM Lead WHERE LeadOps_Key__c = 'gmail:18c2f0a9b7d3e1f4' LIMIT 2"
    )
    assert records == [{"Id": LEAD_ID, **LEAD_FIELDS}]
    assert_only_get_and_post(org)


def test_find_by_key_for_tasks(adapter: SalesforceAdapter, org: FakeOrg) -> None:
    org.records = [{"Id": TASK_ID, **TASK_FIELDS}, {"Id": TASK_ID, **TASK_FIELDS}]
    key = TASK_FIELDS["LeadOps_Action_Key__c"]
    assert len(adapter.find_by_key("Task", key)) == 2
    assert (
        f"FROM Task WHERE LeadOps_Action_Key__c = '{key}' LIMIT 2"
        in (org.calls("GET", "/query")[0].url.params["q"])
    )


@pytest.mark.parametrize("key", ["", "GMAIL:1", "x' OR Id != '", "a b", "x" * 65])
def test_find_by_key_rejects_invalid_keys(
    adapter: SalesforceAdapter, org: FakeOrg, key: str
) -> None:
    with pytest.raises(ValueError):
        adapter.find_by_key("Lead", key)
    assert org.requests == []


def test_find_by_key_only_for_written_objects(adapter: SalesforceAdapter, org: FakeOrg) -> None:
    with pytest.raises(ValueError):
        adapter.find_by_key("Account", "gmail:1")  # type: ignore[arg-type]
    assert org.requests == []


# No update or delete capability (G2, G30)


def test_adapter_has_no_update_upsert_or_delete_operation() -> None:
    names = {name.lower() for name, _ in inspect.getmembers(SalesforceAdapter)}
    for word in ("update", "upsert", "delete", "patch", "merge", "undelete", "put", "convert"):
        assert not any(word in name for name in names), word


def test_adapter_source_uses_no_mutating_http_method_but_post() -> None:
    source = Path(inspect.getfile(salesforce_adapter)).read_text(encoding="utf-8")
    for method in ('"PATCH"', '"DELETE"', '"PUT"', "'PATCH'", "'DELETE'", "'PUT'"):
        assert method not in source
    assert source.count('"POST"') == 2  # the token request and the create


def test_create_never_targets_an_existing_record_path(
    adapter: SalesforceAdapter, org: FakeOrg
) -> None:
    org.create.extend([created(LEAD_ID), created(TASK_ID)])
    adapter.create_record("Lead", LEAD_FIELDS)
    adapter.create_record("Task", TASK_FIELDS)
    for request in org.creates:
        assert request.url.path.endswith(("/sobjects/Lead/", "/sobjects/Task/"))
        assert LEAD_ID not in request.url.path
        assert "LeadOps" not in request.url.path
    assert_only_get_and_post(org)


def test_only_lead_and_task_are_writable() -> None:
    assert set(KEY_FIELDS) == set(CREATE_FIELDS) == {"Lead", "Task"}
    for fields in CREATE_FIELDS.values():
        assert "Id" not in fields


# Logging


def test_create_logs_no_field_values(
    adapter: SalesforceAdapter, org: FakeOrg, caplog: pytest.LogCaptureFixture
) -> None:
    org.create.extend([created(LEAD_ID), error(400, "DUPLICATE_VALUE", "kari@fjordbakeri.no")])
    with caplog.at_level(logging.DEBUG, logger="leadops"):
        adapter.create_record("Lead", LEAD_FIELDS)
        with pytest.raises(SalesforceWriteFailed):
            adapter.create_record("Lead", LEAD_FIELDS)
    for value in LEAD_FIELDS.values():
        assert value not in caplog.text
