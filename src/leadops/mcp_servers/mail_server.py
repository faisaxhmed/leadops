"""MCP server for the Gmail test account.

Run with: python -m leadops.mcp_servers.mail_server --mode read (or --mode write)

Read mode registers the read-only tools only. Write mode adds create_reply_draft and
reconcile_action, both behind the approval gate (leadops.actions.mail_gate); they take
no text, only an approved, claimed execution. There is no tool that sends email: the
Gmail compose scope would permit sending, so LeadOps guarantees it by never
implementing it.
"""

import logging
import re
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from functools import cache
from typing import Annotated, Protocol

from googleapiclient.errors import HttpError
from httplib2 import HttpLib2Error
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import BaseModel, ConfigDict, Field

from leadops.actions import store
from leadops.actions.gate import ExecutionResult, ReconcileResult
from leadops.actions.mail_gate import DraftWriter, MailGate
from leadops.config import Settings, StoreSettings
from leadops.email_address import InvalidEmailError, parse_email
from leadops.integrations.gmail_adapter import GmailAdapter, GmailAuthError, RawEmail
from leadops.integrations.gmail_drafts import MailDrafts
from leadops.mcp_servers.toolsets import CREATE, READ_ONLY, ToolsetMode, parse_mode

logger = logging.getLogger(__name__)

MAX_HISTORY_SUBJECT_LENGTH = 120

_MESSAGE_ID_PATTERN = re.compile(r"[A-Za-z0-9]{1,64}")


class MailReader(Protocol):
    def list_message_ids(self, query: str, max_results: int) -> list[str]: ...

    def get_message(self, message_id: str) -> RawEmail: ...


class SenderMessage(BaseModel):
    model_config = ConfigDict(frozen=True)

    gmail_id: str
    thread_id: str
    subject: str
    received_at: datetime


@contextmanager
def _mail_errors() -> Iterator[None]:
    try:
        yield
    except GmailAuthError as exc:
        raise ToolError(str(exc)) from None
    except HttpError as exc:
        logger.warning("Gmail request failed (HTTP %s)", exc.status_code)
        raise ToolError(f"Gmail request failed (HTTP {exc.status_code})") from None
    except (TimeoutError, OSError, HttpLib2Error) as exc:
        # A timeout or a connection that could not be made or broke off; no response.
        logger.warning("Gmail request failed (%s)", type(exc).__name__)
        raise ToolError("Gmail could not be reached") from None


def _check_message_id(message_id: str) -> None:
    if not _MESSAGE_ID_PATTERN.fullmatch(message_id):
        raise ToolError("message_id must be a Gmail message ID")


def _identity(address: str) -> str | None:
    """Identity of a From address, or None when it is not a valid address."""
    try:
        return parse_email(address).identity
    except InvalidEmailError:
        return None


StoreOpener = Callable[[], tuple[sqlite3.Connection, sqlite3.Connection]]


def create_server(
    mode: ToolsetMode,
    mail: Callable[[], MailReader],
    lead_query: Callable[[], str],
    drafts: Callable[[], DraftWriter] | None = None,
    store_opener: StoreOpener | None = None,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> FastMCP:
    """Create the mail server. mail, lead_query, drafts and the store are used on first
    use, not at startup. drafts and store_opener are used in write mode only."""
    server = FastMCP("leadops-mail")

    @server.tool(annotations=READ_ONLY)
    def list_new_enquiries(max_results: Annotated[int, Field(ge=1, le=100)] = 20) -> list[str]:
        """List the Gmail message IDs of enquiries matching the configured inbound query."""
        with _mail_errors():
            return mail().list_message_ids(lead_query(), max_results)

    @server.tool(annotations=READ_ONLY)
    def get_enquiry(message_id: str) -> RawEmail:
        """Get one enquiry email, including its body text."""
        _check_message_id(message_id)
        with _mail_errors():
            return mail().get_message(message_id)

    @server.tool(annotations=READ_ONLY)
    def get_sender_history(
        sender_email: str, max_results: Annotated[int, Field(ge=1, le=20)] = 10
    ) -> list[SenderMessage]:
        """List earlier emails from the enquiry's sender: IDs, dates and short subjects only."""
        try:
            sender = parse_email(sender_email.strip())
        except InvalidEmailError:
            raise ToolError("sender_email must be a plain email address") from None

        with _mail_errors():
            reader = mail()
            # Valid addresses may contain characters that are Gmail search operators
            # ({, }, |, -). Quoted, they are matched literally; a validated address
            # never contains a quote, so it cannot end the quoted part early.
            message_ids = reader.list_message_ids(f'from:"{sender.normalized}"', max_results)
            history = [reader.get_message(message_id) for message_id in message_ids]
        return [
            SenderMessage(
                gmail_id=email.gmail_id,
                thread_id=email.thread_id,
                subject=email.subject[:MAX_HISTORY_SUBJECT_LENGTH],
                received_at=email.received_at,
            )
            for email in history
            # Gmail's from: operator also matches display names and ignores case, so
            # every message is re-checked by address identity (see email_address).
            if _identity(email.from_address) == sender.identity
        ]

    if mode == "write":
        _add_write_tools(server, drafts, store_opener, clock)
    return server


def _add_write_tools(
    server: FastMCP,
    drafts: Callable[[], DraftWriter] | None,
    store_opener: StoreOpener | None,
    clock: Callable[[], datetime],
) -> None:
    @cache
    def gate() -> MailGate:
        if store_opener is None or drafts is None:
            raise sqlite3.OperationalError("no action database or Gmail writer configured")
        readonly, consumer = store_opener()
        return MailGate(readonly, consumer, drafts, clock)

    @server.tool(annotations=CREATE)
    def create_reply_draft(
        execution_id: str, claim_token: str, payload_hash: str
    ) -> ExecutionResult:
        """Save the approved reply of a claimed execution as a Gmail draft. Never sends.

        Takes no recipient, subject or text: only the stored, authorized reply is
        written, after verification and single-use consumption.
        """
        try:
            current = gate()
        except (sqlite3.Error, OSError):
            return ExecutionResult(status="refused", code="store_unavailable")
        return current.execute(execution_id, claim_token, payload_hash)

    @server.tool(annotations=READ_ONLY)
    def reconcile_action(action_row: int, payload_hash: str) -> ReconcileResult:
        """Report which LeadOps drafts with the action's key the Gmail thread holds.

        absent, match, differs or multiple. Never writes.
        """
        try:
            current = gate()
        except (sqlite3.Error, OSError):
            return ReconcileResult(status="refused", code="store_unavailable")
        return current.reconcile(action_row, payload_hash)


def main() -> None:
    mode = parse_mode()
    settings = cache(Settings)
    opener: StoreOpener | None = None
    writer: Callable[[], DraftWriter] | None = None
    if mode == "write":
        path = StoreSettings().db_path

        def opener() -> tuple[sqlite3.Connection, sqlite3.Connection]:
            return store.open_readonly(path), store.open_consumer(path)

        writer = cache(lambda: MailDrafts(settings()))
    create_server(
        mode,
        cache(lambda: GmailAdapter(settings())),
        lambda: settings().gmail_lead_query,
        writer,
        opener,
    ).run("stdio")


if __name__ == "__main__":
    main()
