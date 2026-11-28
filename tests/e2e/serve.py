"""Serve the web application for the browser tests, with Salesforce and Gmail in memory.

    uv run --offline python tests/e2e/serve.py

A new temporary database holds three synthetic enquiries, processed by the real pipeline
with fake Claude replies and a fake read-only CRM:

- a qualified enquiry that proposes a new Lead, a follow-up Task and a reply;
- an enquiry without a company name, which proposes only a clarification reply;
- a qualified enquiry whose model draft breaks the drafting rules (it promises a start
  day and a price), so the draft is blocked and a person writes the reply.

The reply texts are hand-written fixtures standing in for the drafting model; none of
them is model output. They still pass through the real drafting checks. The real API,
store, approval, executor, CRM write gate and mail gate serve them; only Salesforce and
the Gmail mailbox are replaced by the in-memory fakes from the test suite, and inbox
checking is not available. Network access other than loopback is blocked for the whole
process.

The interface is served from a copy of frontend/dist whose page carries the demo marker
(<meta name="leadops-mode" content="demo">), so it shows that Gmail, Salesforce and the
AI are simulated and names the fixture replies as hand-written examples.

The port comes from LEADOPS_E2E_PORT (default 8765); the built frontend must exist in
frontend/dist (npm run build).
"""

import json
import os
import shutil
import sys
import tempfile
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "support"))

import network_guard  # noqa: E402

for name in list(os.environ):
    if name.startswith(("SF_", "GMAIL_", "ANTHROPIC_")):
        del os.environ[name]
os.environ.setdefault(
    network_guard.LOG_ENV, os.path.join(tempfile.gettempdir(), "leadops-e2e-network.log")
)
network_guard.install()

import uvicorn  # noqa: E402

from leadops import enquiries  # noqa: E402
from leadops.actions import store  # noqa: E402
from leadops.actions.gate import Gate  # noqa: E402
from leadops.actions.mail_gate import MailGate  # noqa: E402
from leadops.api.app import Services, create_app  # noqa: E402
from leadops.api.security import local_hosts  # noqa: E402
from leadops.mcp_servers import crm_server  # noqa: E402

from fake_crm import FakeSalesforce, GateTools, Searches  # noqa: E402
from fake_gmail import FakeDrafts, MailGateTools  # noqa: E402
from fake_pipeline import message, processed, reply  # noqa: E402

HOST = "127.0.0.1"
CLARIFY_ID = "18c2f0a9b7d3e1f5"
BLOCKED_ID = "18c2f0a9b7d3e1f6"

# Fixture replies: hand-written stand-ins for the drafting model, not model output.
FIXTURE_QUOTE_QUESTION = (
    "Could you tell us roughly how large the office is and whether you prefer cleaning "
    "during or after working hours?"
)
FIXTURE_QUOTE_REPLY = (
    "Hi Ingrid,\n\n"
    "Thank you for contacting Brightwell Facility Services about regular office cleaning "
    "for Nordvik Logistics.\n\n"
    "We have noted what you are looking for: office cleaning twice per week and monthly "
    "window cleaning, starting next week.\n\n"
    "To prepare an accurate quote, could you tell us roughly how large the office is and "
    "whether you prefer cleaning during or after working hours?\n\n"
    "Kind regards,\nBrightwell Facility Services"
)
FIXTURE_CLARIFY_QUESTION = "Which company are you contacting us for?"
FIXTURE_CLARIFY_REPLY = (
    "Hi Sigrid,\n\n"
    "Thank you for your enquiry about office cleaning. We would be glad to help you find "
    "an arrangement that suits your office.\n\n"
    "So that we can register your enquiry correctly, which company are you contacting "
    "us for?\n\n"
    "Kind regards,\nBrightwell Facility Services"
)
# Breaks the drafting rules on purpose (a start day and a price), so it is blocked.
FIXTURE_BLOCKED_REPLY = (
    "Hello,\n\nWe can start on Monday for 5000 NOK.\n\nBrightwell Facility Services"
)


class FixtureDrafting:
    """A drafting model stand-in that answers with one hand-written fixture reply."""

    def __init__(self, body: str, questions: list[dict[str, str]] | None = None) -> None:
        self.text = json.dumps({"body": body, "questions": questions or []})

    def complete(self, request: Any, *, larger_output: bool = False) -> Any:
        return reply(self.text)


def demo_frontend(built: Path) -> Path:
    """A copy of the built frontend whose page is marked as the offline demonstration,
    so the interface says that integrations and replies are simulated."""
    copy = Path(tempfile.mkdtemp(prefix="leadops-e2e-web-")) / "dist"
    shutil.copytree(built, copy)
    index = copy / "index.html"
    page = index.read_text(encoding="utf-8")
    if "<head>" not in page:
        sys.exit("The built index.html has no <head>; cannot mark it as the demo.")
    marker = '<head><meta name="leadops-mode" content="demo" />'
    index.write_text(page.replace("<head>", marker, 1), encoding="utf-8")
    return copy


def main() -> None:
    port = int(os.environ.get("LEADOPS_E2E_PORT", "8765"))
    built = ROOT / "frontend" / "dist"
    if not (built / "index.html").is_file():
        sys.exit("No built frontend in frontend/dist; run npm run build first.")
    frontend_dir = demo_frontend(built)

    db_path = Path(tempfile.mkdtemp(prefix="leadops-e2e-")) / "leadops.db"
    conn = store.connect(db_path)
    raw = message()
    quote = FixtureDrafting(
        FIXTURE_QUOTE_REPLY, [{"topic": "detail", "text": FIXTURE_QUOTE_QUESTION}]
    )
    enquiries.process_and_record(
        conn, processed(raw=raw, drafting=quote), raw, now=datetime.now(UTC)
    )
    unclear = message(sender="sigrid.dahl@example.org").model_copy(
        update={
            "gmail_id": CLARIFY_ID,
            "thread_id": "thread-2",
            "subject": "Cleaning",
            "body_text": "Hi, do you clean offices? We would need weekly cleaning. Sigrid Dahl",
        }
    )
    clarify = FixtureDrafting(
        FIXTURE_CLARIFY_REPLY, [{"topic": "company", "text": FIXTURE_CLARIFY_QUESTION}]
    )
    result = processed(
        raw=unclear,
        drafting=clarify,
        contact_name="Sigrid Dahl",
        company_name=None,
        email="sigrid.dahl@example.org",
        intent_detail="Office cleaning",
        requirements=["Weekly office cleaning"],
        timeline=None,
    )
    enquiries.process_and_record(conn, result, unclear, now=datetime.now(UTC))
    pricey = message(sender="maren.solberg@example.net").model_copy(
        update={
            "gmail_id": BLOCKED_ID,
            "thread_id": "thread-3",
            "subject": "Office cleaning price",
            "body_text": "Hello, Fjellheim Bakery needs weekly office cleaning. "
            "Can you start soon and what does it cost? Maren Solberg",
        }
    )
    blocked = processed(
        raw=pricey,
        drafting=FixtureDrafting(FIXTURE_BLOCKED_REPLY),
        contact_name="Maren Solberg",
        company_name="Fjellheim Bakery",
        email="maren.solberg@example.net",
        intent_detail="Weekly office cleaning",
        requirements=["Office cleaning weekly"],
        timeline=None,
    )
    enquiries.process_and_record(conn, blocked, pricey, now=datetime.now(UTC))
    conn.close()

    salesforce = FakeSalesforce()
    searches = Searches()

    @asynccontextmanager
    async def open_tools() -> AsyncIterator[Any]:
        readonly, consumer = crm_server.open_store(db_path)
        try:
            yield GateTools(
                Gate(readonly, consumer, lambda: salesforce, searches, lambda: datetime.now(UTC))
            )
        finally:
            readonly.close()
            consumer.close()

    gmail = FakeDrafts(messages={raw.gmail_id, CLARIFY_ID, BLOCKED_ID})

    @asynccontextmanager
    async def open_mail_tools() -> AsyncIterator[Any]:
        readonly, consumer = crm_server.open_store(db_path)
        try:
            yield MailGateTools(
                MailGate(readonly, consumer, lambda: gmail, lambda: datetime.now(UTC))
            )
        finally:
            readonly.close()
            consumer.close()

    async def inbox(limit: int) -> list[str]:
        raise RuntimeError("Gmail is not available in the browser tests")

    services = Services(
        db_path=db_path,
        ttl=timedelta(hours=24),
        open_tools=open_tools,
        inbox=inbox,
        processor=lambda: None,  # type: ignore[arg-type,return-value]
        max_messages=1,
        list_limit=1,
        open_mail_tools=open_mail_tools,
    )
    uvicorn.run(
        create_app(services, hosts=local_hosts(port), frontend_dir=frontend_dir),
        host=HOST,
        port=port,
        log_level="warning",
        proxy_headers=False,
        server_header=False,
    )


if __name__ == "__main__":
    main()
