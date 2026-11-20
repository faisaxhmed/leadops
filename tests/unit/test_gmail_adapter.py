import base64
import json
import os
import stat
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from google.auth.exceptions import RefreshError
from google.oauth2.credentials import Credentials

from leadops.config import Settings
from leadops.integrations.gmail_adapter import (
    SCOPES,
    GmailAdapter,
    GmailAuthError,
    extract_body_text,
    html_to_text,
    load_credentials,
    parse_message,
    save_token,
)

LoadMessage = Callable[[str], dict[str, Any]]

PLAIN_BODY = "Hello,\nWe need a quote for our café.\nThanks, Ada"
HTML_BODY = "Hello & welcome,\nWe need a quote.\nOffices\nWindows\nThanks\nAda"


def test_parses_plain_text_message(gmail_message: LoadMessage) -> None:
    email = parse_message(gmail_message("plain_text"))

    assert email.gmail_id == "msg-1"
    assert email.thread_id == "thread-1"
    assert email.rfc_message_id == "<fixture-1@example.com>"
    assert email.from_address == "ada@example.com"
    assert email.subject == "Office cleaning quote"
    assert email.received_at == datetime(2026, 9, 21, 14, 13, 20, tzinfo=UTC)
    assert email.body_text == PLAIN_BODY


def test_multipart_alternative_prefers_plain_text(gmail_message: LoadMessage) -> None:
    assert parse_message(gmail_message("multipart_alternative")).body_text == PLAIN_BODY


def test_html_only_is_converted_to_text(gmail_message: LoadMessage) -> None:
    assert parse_message(gmail_message("html_only")).body_text == HTML_BODY


def test_nested_multipart_finds_body_and_skips_attachments(gmail_message: LoadMessage) -> None:
    body = parse_message(gmail_message("nested_multipart")).body_text

    assert body == PLAIN_BODY
    assert "Attached notes" not in body


def test_missing_subject_becomes_empty_string(gmail_message: LoadMessage) -> None:
    assert parse_message(gmail_message("missing_subject")).subject == ""


def test_missing_message_id_header_becomes_none(gmail_message: LoadMessage) -> None:
    message = gmail_message("plain_text")
    message["payload"]["headers"] = [
        h for h in message["payload"]["headers"] if h["name"] != "Message-ID"
    ]

    assert parse_message(message).rfc_message_id is None


def test_header_names_are_case_insensitive(gmail_message: LoadMessage) -> None:
    message = gmail_message("plain_text")
    message["payload"]["headers"] = [{"name": "SUBJECT", "value": "Upper"}]

    assert parse_message(message).subject == "Upper"


def test_message_without_automation_headers_has_none(gmail_message: LoadMessage) -> None:
    assert parse_message(gmail_message("plain_text")).automation_headers == {}


def test_automation_headers_are_kept_and_list_values_are_not(gmail_message: LoadMessage) -> None:
    message = gmail_message("plain_text")
    message["payload"]["headers"] += [
        {"name": "Auto-Submitted", "value": " Auto-Replied "},
        {"name": "PRECEDENCE", "value": "Bulk"},
        {"name": "List-Id", "value": "News <news.example.com>"},
        {"name": "list-unsubscribe", "value": "<https://example.com/u?token=SECRET123>"},
        {"name": "Reply-To", "value": "other@example.com"},
        {"name": "X-Mailer", "value": "Bulk Mailer 9"},
    ]

    email = parse_message(message)

    assert email.automation_headers == {
        "auto-submitted": "auto-replied",
        "precedence": "bulk",
        "list-id": "present",
        "list-unsubscribe": "present",
    }
    dumped = email.model_dump_json()
    assert "SECRET123" not in dumped
    assert "news.example.com" not in dumped


def test_long_automation_header_value_is_capped(gmail_message: LoadMessage) -> None:
    message = gmail_message("plain_text")
    message["payload"]["headers"].append({"name": "Precedence", "value": "x" * 500})

    assert parse_message(message).automation_headers["precedence"] == "x" * 64


def test_decodes_url_safe_base64_without_padding() -> None:
    data = base64.urlsafe_b64encode(b"?>>").rstrip(b"=").decode()
    assert "-" in data

    payload = {"mimeType": "text/plain", "body": {"data": data}}

    assert extract_body_text(payload) == "?>>"


def test_blank_plain_part_falls_back_to_html() -> None:
    def encoded(text: str) -> str:
        return base64.urlsafe_b64encode(text.encode()).decode()

    payload = {
        "mimeType": "multipart/alternative",
        "parts": [
            {"mimeType": "text/plain", "body": {"data": encoded(" \r\n")}},
            {"mimeType": "text/html", "body": {"data": encoded("<p>From HTML</p>")}},
        ],
    }

    assert extract_body_text(payload) == "From HTML"


def test_message_without_text_has_empty_body() -> None:
    assert extract_body_text({"mimeType": "application/pdf", "body": {"attachmentId": "a"}}) == ""


def test_html_to_text_handles_unclosed_head() -> None:
    assert html_to_text("<head><title>Hidden</title><body>Visible") == "Visible"


def write_token(path: Path, **overrides: Any) -> None:
    values = {
        "token": "access",
        "refresh_token": "refresh",
        "client_id": "id",
        "client_secret": "secret",
        "token_uri": "https://oauth2.googleapis.com/token",
        "scopes": SCOPES,
        "expiry": "2000-01-01T00:00:00Z",
        **overrides,
    }
    path.write_text(json.dumps(values), encoding="utf-8")


def test_expired_token_is_refreshed_and_saved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token_path = tmp_path / "token.json"
    write_token(token_path)

    def refresh(self: Credentials, request: Any) -> None:
        self.token = "new-access"
        self.expiry = datetime(2999, 1, 1)

    monkeypatch.setattr(Credentials, "refresh", refresh)

    assert load_credentials(token_path).token == "new-access"
    assert json.loads(token_path.read_text(encoding="utf-8"))["token"] == "new-access"


def test_refresh_failure_raises_auth_error_naming_the_script(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    token_path = tmp_path / "token.json"
    write_token(token_path)

    def refresh(self: Credentials, request: Any) -> None:
        raise RefreshError("invalid_grant: Token has been expired or revoked.")

    monkeypatch.setattr(Credentials, "refresh", refresh)

    with pytest.raises(GmailAuthError, match=r"scripts/gmail_auth\.py"):
        load_credentials(token_path)


def test_missing_token_file_raises_auth_error(tmp_path: Path) -> None:
    with pytest.raises(GmailAuthError, match=r"scripts/gmail_auth\.py"):
        load_credentials(tmp_path / "missing.json")


def test_malformed_token_file_raises_auth_error(tmp_path: Path) -> None:
    token_path = tmp_path / "token.json"
    token_path.write_text("not json", encoding="utf-8")

    with pytest.raises(GmailAuthError, match=r"scripts/gmail_auth\.py"):
        load_credentials(token_path)


def test_token_without_required_scopes_raises_auth_error(tmp_path: Path) -> None:
    token_path = tmp_path / "token.json"
    write_token(token_path, scopes=[SCOPES[0]])

    with pytest.raises(GmailAuthError, match=r"scripts/gmail_auth\.py"):
        load_credentials(token_path)


@pytest.mark.skipif(os.name != "posix", reason="POSIX file permissions")
def test_saved_token_is_readable_by_owner_only(tmp_path: Path) -> None:
    token_path = tmp_path / "token.json"
    token_path.write_text("{}", encoding="utf-8")
    token_path.chmod(0o644)
    credentials = Credentials(token="access")

    save_token(credentials, token_path)

    assert stat.S_IMODE(token_path.stat().st_mode) == 0o600


class FakeRequest:
    def __init__(self, result: Any) -> None:
        self._result = result

    def execute(self) -> Any:
        if isinstance(self._result, Exception):
            raise self._result
        return self._result


class FakeGmailService:
    """Stands in for the googleapiclient service object."""

    def __init__(self, pages: list[dict[str, Any]] | None = None, message: Any = None) -> None:
        self._pages = iter(pages or [])
        self._message = message
        self.list_calls: list[dict[str, Any]] = []
        self.get_calls: list[dict[str, Any]] = []

    def users(self) -> "FakeGmailService":
        return self

    def messages(self) -> "FakeGmailService":
        return self

    def list(self, **kwargs: Any) -> FakeRequest:
        self.list_calls.append(kwargs)
        return FakeRequest(next(self._pages))

    def get(self, **kwargs: Any) -> FakeRequest:
        self.get_calls.append(kwargs)
        return FakeRequest(self._message)


def test_list_message_ids_follows_pages(settings: Settings) -> None:
    service = FakeGmailService(
        pages=[
            {"messages": [{"id": "a"}, {"id": "b"}], "nextPageToken": "page-2"},
            {"messages": [{"id": "c"}]},
        ]
    )

    ids = GmailAdapter(settings, service=service).list_message_ids("label:x", 10)

    assert ids == ["a", "b", "c"]
    assert service.list_calls[0]["q"] == "label:x"
    assert service.list_calls[0]["maxResults"] == 10
    assert service.list_calls[1]["pageToken"] == "page-2"
    assert service.list_calls[1]["maxResults"] == 8


def test_list_message_ids_stops_at_max_results(settings: Settings) -> None:
    service = FakeGmailService(
        pages=[{"messages": [{"id": "a"}, {"id": "b"}], "nextPageToken": "page-2"}]
    )

    assert GmailAdapter(settings, service=service).list_message_ids("q", 2) == ["a", "b"]
    assert len(service.list_calls) == 1


def test_list_message_ids_with_no_matches(settings: Settings) -> None:
    service = FakeGmailService(pages=[{"resultSizeEstimate": 0}])

    assert GmailAdapter(settings, service=service).list_message_ids("q", 5) == []


def test_get_message_requests_full_format(settings: Settings, gmail_message: LoadMessage) -> None:
    service = FakeGmailService(message=gmail_message("plain_text"))

    email = GmailAdapter(settings, service=service).get_message("msg-1")

    assert email.gmail_id == "msg-1"
    assert service.get_calls == [{"userId": "me", "id": "msg-1", "format": "full"}]


def test_refresh_failure_during_api_call_raises_auth_error(settings: Settings) -> None:
    service = FakeGmailService(message=RefreshError("invalid_grant"))

    with pytest.raises(GmailAuthError, match=r"scripts/gmail_auth\.py"):
        GmailAdapter(settings, service=service).get_message("msg-1")
