"""MCP server with read-only tools for the Gmail test account.

Run with: python -m leadops.mcp_servers.mail_server --mode read
"""

import logging
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime
from functools import cache
from typing import Annotated, Protocol

from googleapiclient.errors import HttpError
from httplib2 import HttpLib2Error
from mcp.server.fastmcp import FastMCP
from mcp.server.fastmcp.exceptions import ToolError
from pydantic import BaseModel, ConfigDict, Field

from leadops.config import Settings
from leadops.email_address import InvalidEmailError, parse_email
from leadops.integrations.gmail_adapter import GmailAdapter, GmailAuthError, RawEmail
from leadops.mcp_servers.toolsets import READ_ONLY, ToolsetMode, parse_mode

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


def create_server(
    mode: ToolsetMode, mail: Callable[[], MailReader], lead_query: Callable[[], str]
) -> FastMCP:
    """Create the mail server. mail and lead_query are called on first use, not at startup."""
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

    return server


def main() -> None:
    mode = parse_mode()
    settings = cache(Settings)
    create_server(
        mode, cache(lambda: GmailAdapter(settings())), lambda: settings().gmail_lead_query
    ).run("stdio")


if __name__ == "__main__":
    main()
