"""Read-only access to the Gmail test account."""

import base64
import logging
import os
import re
from datetime import UTC, datetime
from email.utils import getaddresses, parseaddr
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

import httplib2
from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_httplib2 import AuthorizedHttp
from googleapiclient.discovery import build
from pydantic import BaseModel, ConfigDict

from leadops.config import Settings

logger = logging.getLogger(__name__)

# gmail.compose also permits sending. The OAuth scope therefore cannot prevent it:
# the application guarantees no sending by never implementing a send capability.
SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/gmail.compose",
]

_REAUTH_MESSAGE = (
    "Gmail authorization is missing or no longer valid. Re-run scripts/gmail_auth.py "
    "(refresh tokens expire after 7 days while the OAuth consent screen is in Testing mode)."
)
_MAX_PAGE_SIZE = 500
# Limit in seconds for each network operation of a Gmail API request (connecting,
# sending, and each wait for response data), so a hung connection fails the request.
HTTP_TIMEOUT_SECONDS = 30

# Headers that mark automated or bulk mail. Values are kept for the two short,
# enumerated headers; the list headers are recorded as present only, because their
# values carry list addresses and unsubscribe tokens.
_VALUE_HEADERS = ("auto-submitted", "precedence")
_PRESENCE_HEADERS = ("list-id", "list-unsubscribe")
AUTOMATION_HEADERS = _VALUE_HEADERS + _PRESENCE_HEADERS
HEADER_PRESENT = "present"
MAX_AUTOMATION_HEADER_LENGTH = 64


class GmailAuthError(Exception):
    """Gmail credentials cannot be used and the user has to sign in again."""


class RawEmail(BaseModel):
    """One Gmail message. from_address is the From header's address as written; it is
    not validated here and the From header can be forged."""

    model_config = ConfigDict(frozen=True)

    gmail_id: str
    thread_id: str
    rfc_message_id: str | None
    from_address: str
    subject: str
    received_at: datetime
    body_text: str
    # Lowercase header name -> trimmed, lowercased value (at most 64 characters), or
    # "present" for list headers. Only names in AUTOMATION_HEADERS appear.
    automation_headers: dict[str, str] = {}
    # The Reply-To header's addresses as written, not validated. Empty when absent.
    reply_to: tuple[str, ...] = ()


def automation_headers(headers: dict[str, str]) -> dict[str, str]:
    """Pick the automation headers from lowercase-named message headers."""
    found: dict[str, str] = {}
    for name in _VALUE_HEADERS:
        if name in headers:
            found[name] = headers[name].strip().lower()[:MAX_AUTOMATION_HEADER_LENGTH]
    for name in _PRESENCE_HEADERS:
        if name in headers:
            found[name] = HEADER_PRESENT
    return found


class _HTMLTextExtractor(HTMLParser):
    _SKIPPED_TAGS = {"script", "style", "title"}
    _BLOCK_TAGS = {
        "address", "article", "blockquote", "br", "div", "footer", "h1", "h2", "h3", "h4",
        "h5", "h6", "header", "hr", "li", "ol", "p", "pre", "section", "table", "tr", "ul",
    }  # fmt: skip

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._chunks: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._SKIPPED_TAGS:
            self._skip_depth += 1
        elif tag in self._BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIPPED_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
        elif tag in self._BLOCK_TAGS:
            self._chunks.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self._chunks.append(data)

    def text(self) -> str:
        lines = (re.sub(r"\s+", " ", line).strip() for line in "".join(self._chunks).split("\n"))
        return "\n".join(line for line in lines if line)


def html_to_text(html: str) -> str:
    extractor = _HTMLTextExtractor()
    extractor.feed(html)
    extractor.close()
    return extractor.text()


def _decode_body(data: str) -> str:
    # Gmail returns base64url without padding.
    decoded = base64.urlsafe_b64decode(data + "=" * (-len(data) % 4))
    return decoded.decode("utf-8", errors="replace").replace("\r\n", "\n")


def _collect_text_parts(part: dict[str, Any], plain: list[str], html: list[str]) -> None:
    mime_type = part.get("mimeType", "").lower()
    if mime_type.startswith("multipart/"):
        for child in part.get("parts", []):
            _collect_text_parts(child, plain, html)
        return

    body = part.get("body", {})
    if part.get("filename") or body.get("attachmentId") or not body.get("data"):
        return
    if mime_type == "text/plain":
        plain.append(_decode_body(body["data"]))
    elif mime_type == "text/html":
        html.append(_decode_body(body["data"]))


def extract_body_text(payload: dict[str, Any]) -> str:
    """Return the message text, preferring text/plain over converted HTML.

    Only multipart containers are descended into, so attachments and attached
    messages are not treated as part of the body.
    """
    plain: list[str] = []
    html: list[str] = []
    _collect_text_parts(payload, plain, html)
    plain_text = "\n".join(plain).strip()
    if plain_text:
        return plain_text
    return html_to_text("\n".join(html))


def parse_message(message: dict[str, Any]) -> RawEmail:
    """Convert a Gmail messages.get response in full format into a RawEmail."""
    payload = message["payload"]
    headers: dict[str, str] = {}
    for header in payload.get("headers", []):
        headers.setdefault(header["name"].lower(), header["value"])

    return RawEmail(
        gmail_id=message["id"],
        thread_id=message["threadId"],
        rfc_message_id=headers.get("message-id"),
        from_address=parseaddr(headers.get("from", ""))[1],
        subject=headers.get("subject", ""),
        received_at=datetime.fromtimestamp(int(message["internalDate"]) / 1000, tz=UTC),
        body_text=extract_body_text(payload),
        automation_headers=automation_headers(headers),
        reply_to=tuple(
            address for _, address in getaddresses([headers.get("reply-to", "")]) if address
        ),
    )


def save_token(credentials: Credentials, token_path: Path) -> None:
    """Write the OAuth token readable only by the owner on POSIX systems."""
    token_path.parent.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(token_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as token_file:
        token_file.write(credentials.to_json())
    if os.name == "posix":
        os.chmod(token_path, 0o600)


def load_credentials(token_path: Path) -> Credentials:
    """Load stored credentials, refreshing them if they have expired."""
    try:
        credentials = Credentials.from_authorized_user_file(str(token_path))
    except (OSError, ValueError) as exc:
        raise GmailAuthError(_REAUTH_MESSAGE) from exc

    if not credentials.has_scopes(SCOPES):
        raise GmailAuthError(_REAUTH_MESSAGE)
    if credentials.valid:
        return credentials
    if not credentials.refresh_token:
        raise GmailAuthError(_REAUTH_MESSAGE)

    try:
        credentials.refresh(Request())
    except RefreshError as exc:
        raise GmailAuthError(_REAUTH_MESSAGE) from exc
    save_token(credentials, token_path)
    return credentials


def authorized_http(
    credentials: Credentials, timeout: float = HTTP_TIMEOUT_SECONDS
) -> AuthorizedHttp:
    """An HTTP client for Gmail API requests with the given network timeout."""
    return AuthorizedHttp(credentials, http=httplib2.Http(timeout=timeout))


class GmailAdapter:
    def __init__(self, settings: Settings, service: Any = None) -> None:
        self._token_path = settings.gmail_token_path
        self._service = service

    def _get_service(self) -> Any:
        if self._service is None:
            credentials = load_credentials(self._token_path)
            self._service = build(
                "gmail", "v1", http=authorized_http(credentials), cache_discovery=False
            )
        return self._service

    @staticmethod
    def _execute(request: Any) -> dict[str, Any]:
        # The client refreshes an access token that expires between calls.
        try:
            return request.execute()
        except RefreshError as exc:
            raise GmailAuthError(_REAUTH_MESSAGE) from exc

    def list_message_ids(self, query: str, max_results: int) -> list[str]:
        messages = self._get_service().users().messages()
        ids: list[str] = []
        page_token = None
        while len(ids) < max_results:
            response = self._execute(
                messages.list(
                    userId="me",
                    q=query,
                    maxResults=min(max_results - len(ids), _MAX_PAGE_SIZE),
                    pageToken=page_token,
                )
            )
            ids.extend(message["id"] for message in response.get("messages", []))
            page_token = response.get("nextPageToken")
            if not page_token:
                break
        logger.info("Listed %d Gmail messages", len(ids))
        return ids

    def get_message(self, message_id: str) -> RawEmail:
        messages = self._get_service().users().messages()
        response = self._execute(messages.get(userId="me", id=message_id, format="full"))
        email = parse_message(response)
        logger.info("Fetched Gmail message %s (body length %d)", message_id, len(email.body_text))
        return email
