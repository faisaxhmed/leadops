"""Saving approved replies as Gmail drafts. Never sending them.

LeadOps exposes no sending capability. The Gmail OAuth scope gmail.compose itself
permits sending, so the guarantee comes from the code: this module calls only
users.drafts.create, users.drafts.list, users.drafts.get and users.messages.get, and
nothing in LeadOps calls drafts.send or messages.send.

MailDrafts is used only by the write-mode mail server, behind the approval gate
(leadops.actions.mail_gate); the read-only adapter it extends stays read-only.

A draft is built from the approved envelope alone (reply_message): To, Subject,
In-Reply-To and References for threading, the X-LeadOps-Action header carrying the
action's key (so the draft can be found again for reconciliation), and the body as
UTF-8 plain text. The Gmail thread ID places it in the customer's conversation.
"""

import base64
import logging
import socket
from email.header import decode_header, make_header
from email.message import EmailMessage
from email.policy import SMTP
from typing import Any

import httplib2
from googleapiclient.errors import HttpError
from pydantic import BaseModel, ConfigDict

from leadops.actions.envelope import ReplyDraftAction
from leadops.email_address import InvalidEmailError, parse_email
from leadops.integrations.gmail_adapter import GmailAdapter, extract_body_text

logger = logging.getLogger(__name__)

DRAFT_HEADER = "X-LeadOps-Action"
# Drafts are scanned page by page to find a key; past this many the scan is not
# complete, and a lookup that cannot be complete is never read as "absent".
MAX_DRAFT_PAGES = 5
_PAGE_SIZE = 100
_TRANSIENT_STATUS = {408, 429}


class GmailDraftFailed(Exception):
    """Gmail refused the request; no draft was created. code is fixed text."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class GmailDraftUncertain(Exception):
    """The request may or may not have created a draft (timeout, connection loss,
    server error, or a reply without a draft ID)."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class GmailUnavailable(Exception):
    """A read needed before or after a write could not be completed."""


class DraftCopy(BaseModel):
    """A LeadOps draft as Gmail holds it, for comparison with the approved envelope."""

    model_config = ConfigDict(frozen=True)

    draft_id: str
    key: str | None
    to: str
    subject: str
    in_reply_to: str | None
    body: str


def recipient_header(address: str) -> str:
    """The address with its domain in IDNA ASCII form: header-safe without SMTPUTF8.
    Reply envelopes only allow ASCII local parts."""
    parsed = parse_email(address)
    return f"{parsed.local_part}@{parsed.ascii_domain}"


def reply_message(envelope: ReplyDraftAction) -> EmailMessage:
    message = EmailMessage(policy=SMTP)
    message["To"] = recipient_header(envelope.payload.to)
    message["Subject"] = envelope.payload.subject
    if envelope.target.in_reply_to is not None:
        message["In-Reply-To"] = envelope.target.in_reply_to
        message["References"] = envelope.target.in_reply_to
    message[DRAFT_HEADER] = envelope.target.key
    message.set_content(envelope.payload.body, charset="utf-8")
    return message


def raw_message(envelope: ReplyDraftAction) -> str:
    """The message in base64url, as users.drafts.create takes it."""
    return base64.urlsafe_b64encode(reply_message(envelope).as_bytes()).decode("ascii")


def same_address(left: str, right: str) -> bool:
    try:
        return parse_email(left.strip()).identity == parse_email(right.strip()).identity
    except InvalidEmailError:
        return False


def _text_of_body(body: str) -> str:
    lines = body.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    return "\n".join(line.rstrip() for line in lines).strip()


def matches(envelope: ReplyDraftAction, draft: DraftCopy) -> bool:
    """True when the draft holds exactly the approved recipient, subject, threading and
    text (line endings and trailing spaces aside, as mail transport changes them)."""
    return (
        draft.key == envelope.target.key
        and same_address(draft.to, envelope.payload.to)
        and draft.subject == envelope.payload.subject
        and draft.in_reply_to == envelope.target.in_reply_to
        and _text_of_body(draft.body) == envelope.payload.body
    )


def _header(headers: list[dict[str, str]], name: str) -> str | None:
    for header in headers:
        if header.get("name", "").lower() == name.lower():
            return str(make_header(decode_header(header.get("value", ""))))
    return None


def parse_draft(draft: dict[str, Any]) -> DraftCopy:
    payload = draft.get("message", {}).get("payload", {})
    headers = payload.get("headers", [])
    return DraftCopy(
        draft_id=draft["id"],
        key=_header(headers, DRAFT_HEADER),
        to=_header(headers, "To") or "",
        subject=_header(headers, "Subject") or "",
        in_reply_to=_header(headers, "In-Reply-To"),
        body=extract_body_text(payload),
    )


def _transport_errors() -> tuple[type[BaseException], ...]:
    return (TimeoutError, socket.timeout, ConnectionError, OSError, httplib2.HttpLib2Error)


class MailDrafts(GmailAdapter):
    """The three Gmail operations the mail gate needs. No send method exists."""

    def message_exists(self, message_id: str) -> bool:
        messages = self._get_service().users().messages()
        try:
            self._execute(messages.get(userId="me", id=message_id, format="minimal"))
        except HttpError as exc:
            if exc.resp.status == 404:
                return False
            raise GmailUnavailable(f"http_{exc.resp.status}") from None
        except _transport_errors():
            raise GmailUnavailable("transport") from None
        return True

    def drafts_with_key(self, thread_id: str, key: str) -> list[DraftCopy]:
        """Every draft in the thread carrying the key. Raises GmailUnavailable when the
        drafts cannot all be read."""
        drafts = self._get_service().users().drafts()
        found: list[DraftCopy] = []
        page_token = None
        try:
            for _ in range(MAX_DRAFT_PAGES):
                response = self._execute(
                    drafts.list(userId="me", maxResults=_PAGE_SIZE, pageToken=page_token)
                )
                for item in response.get("drafts", []):
                    if item.get("message", {}).get("threadId") != thread_id:
                        continue
                    full = self._execute(drafts.get(userId="me", id=item["id"], format="full"))
                    copy = parse_draft(full)
                    if copy.key == key:
                        found.append(copy)
                page_token = response.get("nextPageToken")
                if not page_token:
                    return found
        except HttpError as exc:
            raise GmailUnavailable(f"http_{exc.resp.status}") from None
        except _transport_errors():
            raise GmailUnavailable("transport") from None
        raise GmailUnavailable("too_many_drafts")

    def create_draft(self, raw: str, thread_id: str) -> str:
        """Create one draft in the thread and return its ID."""
        drafts = self._get_service().users().drafts()
        request = drafts.create(userId="me", body={"message": {"raw": raw, "threadId": thread_id}})
        try:
            response = self._execute(request)
        except HttpError as exc:
            status = exc.resp.status
            if status in _TRANSIENT_STATUS or status >= 500:
                raise GmailDraftUncertain(f"http_{status}") from None
            raise GmailDraftFailed(f"http_{status}") from None
        except _transport_errors():
            raise GmailDraftUncertain("transport") from None
        draft_id = response.get("id") if isinstance(response, dict) else None
        if not isinstance(draft_id, str) or not draft_id:
            raise GmailDraftUncertain("no_draft_id")
        logger.info("Created Gmail draft in thread %s", thread_id)
        return draft_id
