"""Bounded external waits: MCP server start-up and handshake, MCP tool calls, Gmail
HTTP requests, and a sync whose listing or message hangs becoming a failed run or a
failed message instead of a stall."""

import socket
import sqlite3
import sys
import threading
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

import anyio
import pytest
from google.oauth2.credentials import Credentials
from mcp import StdioServerParameters
from mcp.shared.exceptions import McpError

from leadops import live, mcp_client
from leadops.actions import store
from leadops.integrations import gmail_adapter
from leadops.integrations.gmail_adapter import GmailAdapter, authorized_http
from leadops.mcp_servers import mail_server
from leadops.sync import SyncService

from fake_crm import Clock

SLOW_SERVER = Path(__file__).resolve().parents[1] / "support" / "slow_mcp_server.py"
# Termination of a server that does not exit when its input closes takes a grace
# period of about 2 seconds; process start-up on a busy machine takes a few more.
SLACK = 8.0
# Request limit for the hung-call sync tests. The limit also covers the handshake, so it
# must stay above the test server's start-up time on a busy machine.
HUNG_CALL_LIMIT = timedelta(seconds=8)


def slow_server(monkeypatch: pytest.MonkeyPatch, *args: str) -> None:
    """Make every open_session start the slow test server instead of a LeadOps server."""

    def parameters(server: str, mode: str, cwd: Path | None = None, *, db_path: Any = None):
        return StdioServerParameters(
            command=sys.executable,
            args=[str(SLOW_SERVER), *args],
            env=mcp_client.get_default_environment(),
        )

    monkeypatch.setattr(mcp_client, "server_parameters", parameters)


def elapsed(started: float) -> float:
    return time.monotonic() - started


# MCP start-up and handshake


def test_a_server_that_never_answers_the_handshake_times_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slow_server(monkeypatch, "--hang")

    async def run() -> None:
        async with mcp_client.open_session("mail", "read", startup_timeout=timedelta(seconds=1)):
            pytest.fail("the session must not open")

    started = time.monotonic()
    with pytest.raises(TimeoutError):  # itself, not wrapped in an exception group
        anyio.run(run)
    assert elapsed(started) < 1 + SLACK


def test_the_default_start_up_limit_applies(monkeypatch: pytest.MonkeyPatch) -> None:
    slow_server(monkeypatch, "--hang")
    monkeypatch.setattr(mcp_client, "STARTUP_TIMEOUT", timedelta(seconds=1))

    async def run() -> None:
        async with mcp_client.open_session("mail", "read"):
            pass

    started = time.monotonic()
    with pytest.raises(TimeoutError):
        anyio.run(run)
    assert elapsed(started) < 1 + SLACK


def test_the_documented_limits() -> None:
    assert mcp_client.STARTUP_TIMEOUT == timedelta(seconds=30)
    assert mcp_client.REQUEST_TIMEOUT == timedelta(seconds=60)
    assert gmail_adapter.HTTP_TIMEOUT_SECONDS == 30
    # The session limit stays above the start-up limit, so a slow start is reported as
    # a start-up timeout and not as a failed request.
    assert mcp_client.REQUEST_TIMEOUT > mcp_client.STARTUP_TIMEOUT


# MCP tool calls


def test_a_tool_call_that_takes_too_long_fails_and_the_server_is_stopped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slow_server(monkeypatch)
    times: dict[str, float] = {}

    async def run() -> None:
        async with mcp_client.open_session(
            "mail", "read", request_timeout=timedelta(seconds=10)
        ) as session:
            times["call"] = time.monotonic()
            try:
                await session.call_tool(
                    "wait", {"seconds": 120}, read_timeout_seconds=timedelta(seconds=1)
                )
            finally:
                times["failed"] = time.monotonic()

    with pytest.raises(McpError) as raised:
        anyio.run(run)
    closed = time.monotonic()
    assert raised.value.error.code == 408
    assert times["failed"] - times["call"] < 1 + 2
    # Leaving the session ended the server although its tool was still blocking.
    assert closed - times["failed"] < SLACK


def test_the_session_limit_applies_to_calls_without_their_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slow_server(monkeypatch)
    times: dict[str, float] = {}

    async def run() -> None:
        async with mcp_client.open_session(
            "mail", "read", request_timeout=timedelta(seconds=6)
        ) as session:
            assert (await session.call_tool("wait", {"seconds": 0})).isError is False
            times["call"] = time.monotonic()
            await session.call_tool("wait", {"seconds": 120})

    with pytest.raises(McpError):
        anyio.run(run)
    assert 5 < time.monotonic() - times["call"] < 6 + SLACK


def test_an_error_inside_the_session_reaches_the_caller_as_itself(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slow_server(monkeypatch)

    async def run() -> None:
        async with mcp_client.open_session("mail", "read"):
            raise live.MailToolError("refused")

    with pytest.raises(live.MailToolError):
        anyio.run(run)


def test_several_errors_stay_grouped() -> None:
    single = ExceptionGroup("outer", [ExceptionGroup("inner", [TimeoutError()])])
    assert isinstance(mcp_client._single_error(single), TimeoutError)
    several = ExceptionGroup("outer", [TimeoutError(), ValueError()])
    assert mcp_client._single_error(several) is None
    cancelled = BaseExceptionGroup("outer", [KeyboardInterrupt()])
    assert mcp_client._single_error(cancelled) is None


# Gmail HTTP requests


@pytest.fixture
def silent_server() -> Iterator[int]:
    """A loopback HTTP server that accepts connections and never answers."""
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    accepted: list[socket.socket] = []
    stop = threading.Event()

    def accept() -> None:
        listener.settimeout(0.1)
        while not stop.is_set():
            try:
                accepted.append(listener.accept()[0])
            except TimeoutError:
                continue

    thread = threading.Thread(target=accept, daemon=True)
    thread.start()
    yield listener.getsockname()[1]
    stop.set()
    thread.join()
    for connection in accepted:
        connection.close()
    listener.close()


def test_a_gmail_request_without_an_answer_times_out(silent_server: int) -> None:
    http = authorized_http(Credentials(token="test-token"), timeout=0.5)

    started = time.monotonic()
    with pytest.raises(TimeoutError):
        http.request(f"http://127.0.0.1:{silent_server}/gmail/v1/users/me/messages")
    assert elapsed(started) < 3


def test_the_gmail_client_is_built_with_the_timeout(
    settings: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    built: dict[str, Any] = {}
    credentials = Credentials(token="test-token")
    monkeypatch.setattr(gmail_adapter, "load_credentials", lambda path: credentials)
    monkeypatch.setattr(gmail_adapter, "build", lambda *args, **kwargs: built.update(kwargs))

    GmailAdapter(settings)._get_service()

    http = built["http"]
    assert http.credentials is credentials
    assert http.http.timeout == gmail_adapter.HTTP_TIMEOUT_SECONDS
    assert "credentials" not in built


class UnreachableMail:
    def __init__(self, error: Exception) -> None:
        self.error = error

    def list_message_ids(self, query: str, max_results: int) -> list[str]:
        raise self.error

    def get_message(self, message_id: str) -> Any:
        raise self.error


@pytest.mark.parametrize(
    "error",
    [TimeoutError("timed out talking to 10.0.0.1"), ConnectionResetError("reset by 10.0.0.1")],
)
def test_the_mail_server_reports_an_unreachable_gmail_without_details(
    call_tool: Any, error: Exception
) -> None:
    server = mail_server.create_server("read", lambda: UnreachableMail(error), lambda: "q")

    for tool, arguments in (("list_new_enquiries", {}), ("get_enquiry", {"message_id": "a1"})):
        result = call_tool(server, tool, arguments)
        text = " ".join(block.text for block in result.content)
        assert result.isError
        assert "Gmail could not be reached" in text
        assert "10.0.0.1" not in text


# A hung call inside Sync now


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    connection = store.connect(tmp_path / "leadops.db")
    yield connection
    connection.close()


def test_a_hung_listing_fails_the_sync_run_instead_of_stalling_it(
    monkeypatch: pytest.MonkeyPatch, conn: sqlite3.Connection
) -> None:
    slow_server(monkeypatch, "--sleep", "120")
    monkeypatch.setattr(mcp_client, "REQUEST_TIMEOUT", HUNG_CALL_LIMIT)

    async def unused(gmail_id: str) -> Any:
        raise AssertionError("nothing was listed")

    service = SyncService(
        conn,
        inbox=live.list_enquiries,
        process=unused,
        max_messages=1,
        list_limit=5,
        clock=Clock(),
    )
    started = time.monotonic()
    run = anyio.run(service.sync, "faisa")

    assert (run.status, run.error_code) == ("failed", "McpError")
    assert elapsed(started) < HUNG_CALL_LIMIT.total_seconds() + SLACK + 5


def test_a_hung_message_becomes_a_failed_message_and_the_run_completes(
    monkeypatch: pytest.MonkeyPatch, conn: sqlite3.Connection
) -> None:
    slow_server(monkeypatch, "--sleep", "120")
    monkeypatch.setattr(mcp_client, "REQUEST_TIMEOUT", HUNG_CALL_LIMIT)

    async def inbox(limit: int) -> list[str]:
        return ["hung1"]

    processor = live.Processor(extraction_model=None, drafting_model=None, profile=None)  # type: ignore[arg-type]
    service = SyncService(
        conn, inbox=inbox, process=processor, max_messages=1, list_limit=5, clock=Clock()
    )
    started = time.monotonic()
    run = anyio.run(service.sync, "faisa")

    assert (run.status, run.processed, run.failed) == ("completed", 0, 1)
    assert conn.execute(
        "SELECT processing_status, attempts, error_code FROM enquiries WHERE gmail_id = 'hung1'"
    ).fetchone() == ("failed", 1, "McpError")
    assert elapsed(started) < HUNG_CALL_LIMIT.total_seconds() + SLACK + 5


# Write sessions


def failing_session(error: Exception, on: str) -> Any:
    @asynccontextmanager
    async def session(*args: Any, **kwargs: Any) -> AsyncIterator[Any]:
        if on == "enter":
            raise error
        yield object()
        if on == "exit":
            raise error

    return session


def test_a_write_server_that_cannot_start_is_reported_before_anything_is_claimed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(live, "open_session", failing_session(TimeoutError(), "enter"))

    async def run() -> None:
        async with live.write_tools():
            pytest.fail("no session")

    with pytest.raises(live.WriteSessionUnavailable):
        anyio.run(run)


def test_an_error_while_closing_does_not_hide_the_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(live, "open_session", failing_session(OSError("pipe"), "exit"))

    async def run() -> str:
        async with live.write_tools():
            return "outcome"

    assert anyio.run(run) == "outcome"


def test_an_error_inside_the_write_session_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(live, "open_session", failing_session(OSError("pipe"), "never"))

    async def run() -> None:
        async with live.write_tools():
            raise ValueError("inside")

    with pytest.raises(ValueError):
        anyio.run(run)
