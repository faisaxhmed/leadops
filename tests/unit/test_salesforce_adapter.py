from collections.abc import Callable
from urllib.parse import parse_qs

import httpx
import pytest

from leadops.config import Settings
from leadops.integrations.salesforce_adapter import (
    SalesforceAdapter,
    SalesforceAPIError,
    escape_soql_string,
)

INSTANCE = "https://instance.my.salesforce.com"
TOKEN_PATH = "/services/oauth2/token"
QUERY_PATH = "/services/data/v62.0/query"

Handler = Callable[[httpx.Request], httpx.Response]


def token_response(request: httpx.Request, token: str = "token-1") -> httpx.Response:
    return httpx.Response(200, json={"access_token": token, "instance_url": INSTANCE})


def make_adapter(settings: Settings, handler: Handler) -> SalesforceAdapter:
    return SalesforceAdapter(settings, client=httpx.Client(transport=httpx.MockTransport(handler)))


def test_token_fetch_uses_client_credentials_and_instance_url(settings: Settings) -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == TOKEN_PATH:
            return token_response(request)
        return httpx.Response(200, json={"records": [{"Id": "00Q1"}], "done": True})

    records = make_adapter(settings, handler).query("SELECT Id FROM Lead")

    token_request, query_request = requests
    assert str(token_request.url) == f"https://example-org.my.salesforce.com{TOKEN_PATH}"
    assert parse_qs(token_request.content.decode()) == {
        "grant_type": ["client_credentials"],
        "client_id": ["test-client-id"],
        "client_secret": ["test-client-secret"],
    }
    assert query_request.url.host == "instance.my.salesforce.com"
    assert query_request.url.path == QUERY_PATH
    assert query_request.url.params["q"] == "SELECT Id FROM Lead"
    assert query_request.headers["Authorization"] == "Bearer token-1"
    assert records == [{"Id": "00Q1"}]


def test_token_is_reused_between_calls(settings: Settings) -> None:
    token_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal token_calls
        if request.url.path == TOKEN_PATH:
            token_calls += 1
            return token_response(request)
        return httpx.Response(200, json={"records": [], "done": True})

    adapter = make_adapter(settings, handler)
    adapter.query("SELECT Id FROM Lead")
    adapter.query("SELECT Id FROM Lead")

    assert token_calls == 1


def test_401_reauthenticates_and_retries_once(settings: Settings) -> None:
    token_calls = 0
    tokens_used: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal token_calls
        if request.url.path == TOKEN_PATH:
            token_calls += 1
            return token_response(request, f"token-{token_calls}")
        tokens_used.append(request.headers["Authorization"])
        if len(tokens_used) == 1:
            return httpx.Response(
                401, json=[{"errorCode": "INVALID_SESSION_ID", "message": "Session expired"}]
            )
        return httpx.Response(200, json={"records": [{"Id": "00Q1"}], "done": True})

    records = make_adapter(settings, handler).query("SELECT Id FROM Lead")

    assert records == [{"Id": "00Q1"}]
    assert token_calls == 2
    assert tokens_used == ["Bearer token-1", "Bearer token-2"]


def test_401_twice_raises_api_error(settings: Settings) -> None:
    token_calls = 0
    query_calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal token_calls, query_calls
        if request.url.path == TOKEN_PATH:
            token_calls += 1
            return token_response(request)
        query_calls += 1
        return httpx.Response(
            401, json=[{"errorCode": "INVALID_SESSION_ID", "message": "Session expired"}]
        )

    with pytest.raises(SalesforceAPIError) as exc_info:
        make_adapter(settings, handler).query("SELECT Id FROM Lead")

    assert exc_info.value.status_code == 401
    assert exc_info.value.error_code == "INVALID_SESSION_ID"
    assert token_calls == 2
    assert query_calls == 2


def test_rest_error_is_mapped(settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == TOKEN_PATH:
            return token_response(request)
        return httpx.Response(
            400, json=[{"errorCode": "MALFORMED_QUERY", "message": "unexpected token"}]
        )

    with pytest.raises(SalesforceAPIError) as exc_info:
        make_adapter(settings, handler).query("SELECT")

    assert exc_info.value.status_code == 400
    assert exc_info.value.error_code == "MALFORMED_QUERY"
    assert exc_info.value.message == "unexpected token"


def test_token_error_is_mapped_without_secrets(settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400, json={"error": "invalid_client", "error_description": "invalid client credentials"}
        )

    with pytest.raises(SalesforceAPIError) as exc_info:
        make_adapter(settings, handler).authenticate()

    assert exc_info.value.status_code == 400
    assert exc_info.value.error_code == "invalid_client"
    assert "test-client-secret" not in str(exc_info.value)
    assert "test-client-id" not in str(exc_info.value)


def test_non_json_error_body_is_not_echoed(settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, text="<html>internal details</html>")

    with pytest.raises(SalesforceAPIError) as exc_info:
        make_adapter(settings, handler).authenticate()

    assert exc_info.value.status_code == 500
    assert exc_info.value.error_code == "UNKNOWN"
    assert "internal details" not in str(exc_info.value)


def test_incomplete_token_response_is_mapped(settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"access_token": "only-a-token"})

    with pytest.raises(SalesforceAPIError) as exc_info:
        make_adapter(settings, handler).authenticate()

    assert exc_info.value.error_code == "INVALID_TOKEN_RESPONSE"
    assert "only-a-token" not in str(exc_info.value)


def test_timeout_is_mapped(settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    with pytest.raises(SalesforceAPIError) as exc_info:
        make_adapter(settings, handler).authenticate()

    assert exc_info.value.status_code is None
    assert exc_info.value.error_code == "TIMEOUT"


def test_connection_error_is_mapped(settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    with pytest.raises(SalesforceAPIError) as exc_info:
        make_adapter(settings, handler).authenticate()

    assert exc_info.value.status_code is None
    assert exc_info.value.error_code == "TRANSPORT_ERROR"


def test_requests_set_an_explicit_timeout(settings: Settings) -> None:
    timeouts: list[dict[str, float]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        timeouts.append(request.extensions["timeout"])
        if request.url.path == TOKEN_PATH:
            return token_response(request)
        return httpx.Response(200, json={"records": [], "done": True})

    make_adapter(settings, handler).query("SELECT Id FROM Lead")

    assert len(timeouts) == 2
    assert all(timeout["read"] == 10.0 for timeout in timeouts)


def test_query_follows_pagination(settings: Settings) -> None:
    next_path = f"{QUERY_PATH}/01g-page-2"
    query_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == TOKEN_PATH:
            return token_response(request)
        query_requests.append(request)
        if request.url.path == QUERY_PATH:
            return httpx.Response(
                200,
                json={"records": [{"Id": "1"}], "done": False, "nextRecordsUrl": next_path},
            )
        if request.url.path == next_path:
            return httpx.Response(
                200,
                json={
                    "records": [{"Id": "2"}],
                    "done": False,
                    "nextRecordsUrl": f"{QUERY_PATH}/01g-page-3",
                },
            )
        return httpx.Response(200, json={"records": [{"Id": "3"}], "done": True})

    records = make_adapter(settings, handler).query("SELECT Id FROM Lead")

    assert [record["Id"] for record in records] == ["1", "2", "3"]
    assert len(query_requests) == 3
    assert "q" not in query_requests[1].url.params


def test_latest_api_version_is_discovered_when_unset(settings: Settings) -> None:
    settings = settings.model_copy(update={"sf_api_version": None})
    paths: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == TOKEN_PATH:
            return token_response(request)
        paths.append(request.url.path)
        if request.url.path == "/services/data/":
            return httpx.Response(
                200,
                json=[{"version": "9.0"}, {"version": "63.0"}, {"version": "62.0"}],
            )
        return httpx.Response(200, json={"records": [], "done": True})

    adapter = make_adapter(settings, handler)
    adapter.query("SELECT Id FROM Lead")
    adapter.query("SELECT Id FROM Lead")

    assert adapter.api_version == "63.0"
    assert paths.count("/services/data/") == 1
    assert "/services/data/v63.0/query" in paths


def test_configured_api_version_skips_discovery(settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request expected")

    assert make_adapter(settings, handler).api_version == "62.0"


def test_describe_sobject(settings: Settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == TOKEN_PATH:
            return token_response(request)
        assert request.url.path == "/services/data/v62.0/sobjects/Lead/describe"
        return httpx.Response(200, json={"name": "Lead", "fields": []})

    assert make_adapter(settings, handler).describe_sobject("Lead")["name"] == "Lead"


@pytest.mark.parametrize("name", ["", "../sobjects", "Lead/describe", "Lead?x=1"])
def test_describe_rejects_invalid_sobject_name(settings: Settings, name: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request expected")

    with pytest.raises(ValueError):
        make_adapter(settings, handler).describe_sobject(name)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("plain", "plain"),
        ("O'Brien", "O\\'Brien"),
        ("back\\slash", "back\\\\slash"),
        ("\\'", "\\\\\\'"),
        ("x' OR Name != '", "x\\' OR Name != \\'"),
        ("line\nbreak", "line\\nbreak"),
        ("", ""),
    ],
)
def test_escape_soql_string(value: str, expected: str) -> None:
    assert escape_soql_string(value) == expected


def test_escaped_injection_cannot_close_the_string_literal() -> None:
    escaped = escape_soql_string("x' OR Name != '")

    # Every quote is preceded by an odd number of backslashes, so it stays inside the literal.
    for index, character in enumerate(escaped):
        if character == "'":
            preceding = escaped[:index]
            backslashes = len(preceding) - len(preceding.rstrip("\\"))
            assert backslashes % 2 == 1
