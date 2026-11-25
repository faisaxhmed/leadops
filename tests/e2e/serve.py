"""Serve the web application for the browser tests, with Salesforce in memory.

    uv run --offline python tests/e2e/serve.py

A new temporary database holds one synthetic enquiry, processed by the real pipeline
with fake Claude replies and a fake read-only CRM, so it proposes a new Lead and a
follow-up Task. The real API, store, approval, executor and write gate serve it; only
Salesforce is replaced by the in-memory fake from the test suite, and Gmail checking is
not available. Network access other than loopback is blocked for the whole process.

The port comes from LEADOPS_E2E_PORT (default 8765); the built frontend must exist in
frontend/dist (npm run build).
"""

import os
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
from leadops.api.app import Services, create_app  # noqa: E402
from leadops.api.security import local_hosts  # noqa: E402
from leadops.mcp_servers import crm_server  # noqa: E402

from fake_crm import FakeSalesforce, GateTools, Searches  # noqa: E402
from fake_pipeline import message, processed  # noqa: E402

HOST = "127.0.0.1"


def main() -> None:
    port = int(os.environ.get("LEADOPS_E2E_PORT", "8765"))
    frontend_dir = ROOT / "frontend" / "dist"
    if not (frontend_dir / "index.html").is_file():
        sys.exit("No built frontend in frontend/dist; run npm run build first.")

    db_path = Path(tempfile.mkdtemp(prefix="leadops-e2e-")) / "leadops.db"
    conn = store.connect(db_path)
    raw = message()
    enquiries.process_and_record(conn, processed(raw=raw), raw, now=datetime.now(UTC))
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
