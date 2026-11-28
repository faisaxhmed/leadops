"""The real services behind the command line and the web API: Gmail through the mail
server, the CRM through the crm server, and the Claude models.

Every wait on an external service is bounded, so a hung service becomes a failed call
instead of a stalled command or sync:
- start-up and handshake of each MCP server: mcp_client.STARTUP_TIMEOUT;
- each read tool call: mcp_client.REQUEST_TIMEOUT; write tool calls: the executor's
  TOOL_TIMEOUT;
- each Gmail API request inside the mail server: gmail_adapter.HTTP_TIMEOUT_SECONDS;
  Salesforce requests inside the crm server have their own HTTP timeout;
- Claude calls: the SDK timeout and transport retries in ExtractionSettings and
  DraftingSettings.

Listing and processing open read-mode servers only. write_tools is the only function
that starts a write-mode server; it is used for one execution or reconciliation at a
time and closed straight after.
"""

import logging
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from leadops.actions.executor import McpWriteTools, WriteTools
from leadops.business_profile import BusinessProfile
from leadops.drafting import DraftingModel
from leadops.extraction_model import ExtractionModel
from leadops.integrations.gmail_adapter import RawEmail
from leadops.mcp_client import open_session
from leadops.pipeline import EnquiryResult, process_enquiry

logger = logging.getLogger(__name__)


class MailToolError(Exception):
    """The mail server answered with an error or without a usable result."""


class WriteSessionUnavailable(Exception):
    """A write-mode server (crm or mail) could not be started; nothing was sent."""

    def __init__(self, message: str, server: str = "crm") -> None:
        super().__init__(message)
        self.server = server


def _structured(result: Any) -> Any:
    if result.isError or result.structuredContent is None:
        raise MailToolError("The mail server could not read the enquiry")
    content = result.structuredContent
    if set(content) == {"result"}:
        return content["result"]
    return content


async def list_enquiries(max_results: int | None = None) -> list[str]:
    """Gmail IDs of messages matching the inbound query, at most max_results (the
    server's default when None)."""
    arguments = {} if max_results is None else {"max_results": max_results}
    async with open_session("mail", "read") as mail:
        return list(_structured(await mail.call_tool("list_new_enquiries", arguments)))


@dataclass(frozen=True)
class Processor:
    """Runs the enquiry pipeline on one Gmail message with the Claude models.

    Built once per command or sync run, so a configuration problem (a missing API key
    or business profile) is found before any message is read.
    """

    extraction_model: ExtractionModel
    drafting_model: DraftingModel
    profile: BusinessProfile

    @classmethod
    def from_settings(cls) -> "Processor":
        from leadops.business_profile import load_business_profile
        from leadops.config import DraftingSettings, ExtractionSettings
        from leadops.drafting import ClaudeDraftingModel
        from leadops.extraction_model import ClaudeExtractionModel

        return cls(
            extraction_model=ClaudeExtractionModel.from_settings(ExtractionSettings()),
            drafting_model=ClaudeDraftingModel.from_settings(DraftingSettings()),
            profile=load_business_profile(),
        )

    async def __call__(self, gmail_id: str) -> tuple[EnquiryResult, RawEmail]:
        async with open_session("mail", "read") as mail:
            raw = RawEmail.model_validate(
                _structured(await mail.call_tool("get_enquiry", {"message_id": gmail_id}))
            )
        async with open_session("crm", "read") as crm:
            result = await process_enquiry(
                raw,
                extraction_model=self.extraction_model,
                drafting_model=self.drafting_model,
                profile=self.profile,
                crm_session=crm,
            )
        return result, raw


@asynccontextmanager
async def write_tools(
    db_path: Path | None = None, server: Literal["crm", "mail"] = "crm"
) -> AsyncIterator[WriteTools]:
    """A short-lived write-mode session for one execution or reconciliation: the CRM
    server for Lead and Task actions, the mail server for reply drafts.

    If the server cannot be started, WriteSessionUnavailable is raised before anything
    is claimed or sent. Once the attempt has run, its outcome is recorded in the
    database by the server and the executor, so an error while closing the session is
    logged and dropped instead of hiding that outcome from the caller.
    """
    name = server.upper() if server == "crm" else "mail"
    session_cm = (
        open_session("crm", "write", db_path=db_path)
        if server == "crm"
        else open_session("mail", "write", db_path=db_path)
    )
    try:
        session = await session_cm.__aenter__()
    except Exception as exc:
        logger.warning("%s write server could not be started (%s)", name, type(exc).__name__)
        raise WriteSessionUnavailable(f"The {name} server could not be started", server) from None
    try:
        yield McpWriteTools(session)
    except BaseException as exc:
        if not await session_cm.__aexit__(type(exc), exc, exc.__traceback__):
            raise
    else:
        try:
            await session_cm.__aexit__(None, None, None)
        except Exception as exc:
            logger.warning("%s write session did not close cleanly (%s)", name, type(exc).__name__)


def mail_write_tools(db_path: Path | None = None) -> AbstractAsyncContextManager[WriteTools]:
    """The write-mode mail session that saves approved reply drafts. It has no send tool."""
    return write_tools(db_path, server="mail")
