"""Check the web API as a real server process against the real services.

Run from the repository root with LEADOPS_LIVE=1:
    uv run python scripts/smoke_api.py          # read-only, no Claude calls
    uv run python scripts/smoke_api.py --sync   # also one Sync now run (Claude calls)

The server is started with `python -m leadops.api` on a free port and a new, temporary
database, so the development database is never touched. Checks:
1. the API answers on 127.0.0.1 and refuses a foreign Host, a cross-origin request and
   a change without the custom header, over real HTTP;
2. the server cannot be reached on the machine's network address, if it has one;
3. the inbound Gmail listing works through a read-mode mail server started from a
   worker thread with its own event loop, as Sync now runs it, and finishes within the
   start-up and request limits;
4. a read-mode CRM server starts and completes the handshake within its limit;
5. with --sync: one Sync now run with at most one message, which reads Gmail, calls
   Claude, searches the CRM read-only and stores the enquiry and any proposals in the
   temporary database; nothing is approved or executed and no write server is started.
Nothing is written to Salesforce or Gmail in any case.
"""

import argparse
import os
import socket
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import anyio
import anyio.to_thread
import httpx

from leadops import live, mcp_client
from leadops.api.security import REQUEST_HEADER

from live_opt_in import NOT_CONFIRMED_EXIT_CODE, live_run_confirmed

READY_SECONDS = 60
SYNC_SECONDS = 600


def free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def report(passed: bool, description: str) -> bool:
    print(f"{'PASS' if passed else 'FAIL'}  {description}")
    return passed


def wait_until_ready(base: str, server: subprocess.Popen) -> bool:
    deadline = time.monotonic() + READY_SECONDS
    while time.monotonic() < deadline:
        if server.poll() is not None:
            return False
        try:
            if httpx.get(f"{base}/api/overview", timeout=2).status_code == 200:
                return True
        except httpx.TransportError:
            pass
        time.sleep(0.5)
    return False


def check_protections(base: str) -> list[bool]:
    port = base.rsplit(":", 1)[1]
    results = [report(httpx.get(f"{base}/api/overview").status_code == 200, "overview answers")]
    foreign = httpx.get(f"{base}/api/overview", headers={"host": f"evil.example:{port}"})
    results.append(report(foreign.status_code == 403, "a foreign Host header is refused"))
    cross = httpx.post(
        f"{base}/api/sync",
        json={"requested_by": "smoke"},
        headers={"origin": "http://evil.example", REQUEST_HEADER: "1"},
    )
    results.append(report(cross.status_code == 403, "a cross-origin change is refused"))
    bare = httpx.post(f"{base}/api/sync", json={"requested_by": "smoke"})
    results.append(report(bare.status_code == 403, "a change without the custom header is refused"))
    return results


def check_not_on_network(port: int) -> list[bool]:
    try:
        address = socket.gethostbyname(socket.gethostname())
    except OSError:
        address = "127.0.0.1"
    if address.startswith("127."):
        print(f"SKIP  no network address to test ({address})")
        return []
    with socket.socket() as probe:
        probe.settimeout(2)
        reachable = probe.connect_ex((address, port)) == 0
    return [report(not reachable, f"not reachable on the network address {address}")]


def check_listing() -> list[bool]:
    started = time.monotonic()
    try:
        ids = anyio.run(lambda: anyio.to_thread.run_sync(anyio.run, live.list_enquiries, 5))
    except Exception as exc:
        return [report(False, f"Gmail listing from a worker thread ({type(exc).__name__})")]
    took = time.monotonic() - started
    limit = (mcp_client.STARTUP_TIMEOUT + mcp_client.REQUEST_TIMEOUT).total_seconds()
    return [
        report(True, f"Gmail listing from a worker thread: {len(ids)} message IDs"),
        report(took < limit, f"listing finished in {took:.1f} s (limit {limit:.0f} s)"),
    ]


def check_crm_handshake() -> list[bool]:
    async def tools() -> list[str]:
        async with mcp_client.open_session("crm", "read") as session:
            return sorted(tool.name for tool in (await session.list_tools()).tools)

    try:
        names = anyio.run(tools)
    except Exception as exc:
        return [report(False, f"CRM read server start-up ({type(exc).__name__})")]
    expected = ["get_crm_activity", "get_crm_record", "search_crm"]
    return [report(names == expected, f"CRM read server started with tools {names}")]


def check_sync(base: str, db_path: Path) -> list[bool]:
    response = httpx.post(
        f"{base}/api/sync", json={"requested_by": "smoke"}, headers={REQUEST_HEADER: "1"}
    )
    if not report(response.status_code == 202, f"Sync now started ({response.status_code})"):
        return [False]
    run_id = response.json()["run_id"]
    deadline = time.monotonic() + SYNC_SECONDS
    run = response.json()
    while run["status"] == "running" and time.monotonic() < deadline:
        time.sleep(2)
        run = httpx.get(f"{base}/api/sync/runs/{run_id}").json()
    print(
        f"      run {run_id}: {run['status']} listed={run['listed']} "
        f"processed={run['processed']} failed={run['failed']} deferred={run['deferred']} "
        f"error={run['error_code']}"
    )
    results = [report(run["status"] == "completed", "Sync now completed")]
    # A failed or skipped message is not successful processing.
    results.append(
        report(
            run["processed"] == 1 and run["failed"] == 0,
            f"one message processed, none failed (processed={run['processed']}, "
            f"failed={run['failed']})",
        )
    )
    enquiries = httpx.get(f"{base}/api/enquiries").json()
    for enquiry in enquiries:
        print(
            f"      enquiry {enquiry['gmail_id']}: {enquiry['processing_status']}, "
            f"extraction {enquiry['extraction_status']}, "
            f"classification {enquiry['classification']}, "
            f"duplicates {enquiry['duplicate_status']}, "
            f"actions {[(a['row_id'], a['kind'], a['status']) for a in enquiry['actions']]}"
        )
    statuses = {action["status"] for e in enquiries for action in e["actions"]}
    results.append(report(statuses <= {"proposed"}, f"actions only proposed: {sorted(statuses)}"))
    conn = sqlite3.connect(db_path)
    try:
        granted = conn.execute("SELECT count(*) FROM authorizations").fetchone()[0]
        executed = conn.execute("SELECT count(*) FROM executions").fetchone()[0]
    finally:
        conn.close()
    results.append(report(granted == 0 and executed == 0, "nothing approved or executed"))
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--sync", action="store_true", help="also run Sync now (Claude calls)")
    args = parser.parse_args()
    if not live_run_confirmed("the Gmail account and Salesforce org (and Claude with --sync)"):
        return NOT_CONFIRMED_EXIT_CODE

    port = free_port()
    base = f"http://127.0.0.1:{port}"
    with tempfile.TemporaryDirectory(prefix="leadops-smoke-api-") as directory:
        db_path = Path(directory) / "smoke.db"
        env = {
            **os.environ,
            "LEADOPS_DB_PATH": str(db_path),
            "LEADOPS_API_PORT": str(port),
            "LEADOPS_SYNC_MAX_MESSAGES": "1",
            "LEADOPS_SYNC_LIST_LIMIT": "5",
        }
        server = subprocess.Popen([sys.executable, "-m", "leadops.api"], env=env)
        try:
            if not report(wait_until_ready(base, server), f"server ready on {base}"):
                return 1
            results = check_protections(base)
            results += check_not_on_network(port)
            results += check_listing()
            results += check_crm_handshake()
            if args.sync:
                results += check_sync(base, db_path)
        finally:
            server.terminate()
            server.wait(timeout=30)
    print(f"{sum(results)} of {len(results)} checks passed")
    return 0 if all(results) else 1


if __name__ == "__main__":
    sys.exit(main())
