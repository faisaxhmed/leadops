"""The real-service functions shared by the command line and the web API: listing and
processing use read-mode servers only; only write_tools starts a write-mode server."""

import ast
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import anyio
import pytest
from mcp.types import CallToolResult

from leadops import cli, live, mcp_client
from leadops.actions.executor import McpWriteTools
from leadops.app_service import AppService

from fake_pipeline import PROFILE, FakeCrm, FakeDrafting, FakeExtraction, message

ROOT = Path(__file__).resolve().parents[2]


class Session:
    def __init__(self, server: str, replies: dict[str, Any]) -> None:
        self.server = server
        self.replies = replies
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, name: str, arguments: dict[str, Any], **kwargs: Any) -> Any:
        self.calls.append((name, arguments))
        if self.server == "crm":
            return await FakeCrm().call_tool(name, arguments)
        reply = self.replies[name]
        if reply is None:
            return CallToolResult(content=[], isError=True)
        return CallToolResult(content=[], structuredContent={"result": reply})


class Sessions:
    def __init__(self, replies: dict[str, Any]) -> None:
        self.replies = replies
        self.opened: list[tuple[str, str, Any]] = []
        self.sessions: list[Session] = []

    @asynccontextmanager
    async def __call__(
        self, server: str, mode: str, *args: Any, db_path: Any = None, **kwargs: Any
    ) -> AsyncIterator[Session]:
        self.opened.append((server, mode, db_path))
        session = Session(server, self.replies)
        self.sessions.append(session)
        yield session


@pytest.fixture
def sessions(monkeypatch: pytest.MonkeyPatch) -> Sessions:
    fake = Sessions(
        {
            "list_new_enquiries": ["a1", "b2"],
            "get_enquiry": message().model_dump(mode="json"),
        }
    )
    monkeypatch.setattr(live, "open_session", fake)
    return fake


def test_listing_uses_a_read_mode_mail_server_and_the_limit(sessions: Sessions) -> None:
    assert anyio.run(live.list_enquiries, 7) == ["a1", "b2"]
    assert anyio.run(live.list_enquiries) == ["a1", "b2"]

    assert sessions.opened == [("mail", "read", None), ("mail", "read", None)]
    assert sessions.sessions[0].calls == [("list_new_enquiries", {"max_results": 7})]
    assert sessions.sessions[1].calls == [("list_new_enquiries", {})]


def test_processing_reads_the_message_and_looks_up_the_crm_in_read_mode(
    sessions: Sessions,
) -> None:
    processor = live.Processor(FakeExtraction(), FakeDrafting(), PROFILE)
    raw = message()

    result, read = anyio.run(processor, raw.gmail_id)

    assert read == raw and result.gmail_id == raw.gmail_id
    assert sessions.opened == [("mail", "read", None), ("crm", "read", None)]
    assert sessions.sessions[0].calls == [("get_enquiry", {"message_id": raw.gmail_id})]
    assert {name for name, _ in sessions.sessions[1].calls} == {"search_crm"}


def test_a_mail_server_error_is_reported_as_such(sessions: Sessions) -> None:
    sessions.replies["list_new_enquiries"] = None
    with pytest.raises(live.MailToolError):
        anyio.run(live.list_enquiries, 5)


def test_the_write_session_is_write_mode_for_the_given_database(
    sessions: Sessions, tmp_path: Path
) -> None:
    async def run() -> Any:
        async with live.write_tools(tmp_path / "x.db") as tools:
            return tools

    tools = anyio.run(run)

    assert isinstance(tools, McpWriteTools)
    assert sessions.opened == [("crm", "write", tmp_path / "x.db")]


def test_a_write_mode_server_learns_the_database_only_in_write_mode(tmp_path: Path) -> None:
    write = mcp_client.server_parameters("crm", "write", db_path=tmp_path / "x.db")
    read = mcp_client.server_parameters("crm", "read", db_path=tmp_path / "x.db")

    assert write.env["LEADOPS_DB_PATH"] == str(tmp_path / "x.db")
    assert "LEADOPS_DB_PATH" not in read.env


def test_only_write_tools_starts_a_write_mode_server() -> None:
    tree = ast.parse((ROOT / "src" / "leadops" / "live.py").read_text(encoding="utf-8"))
    modes: dict[str, list[tuple[str, str]]] = {}
    for function in ast.walk(tree):
        if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
            for node in ast.walk(function):
                if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "open_session":
                    server, mode = (argument.value for argument in node.args[:2])
                    modes.setdefault(function.name, []).append((server, mode))
    assert modes == {
        "list_enquiries": [("mail", "read")],
        "__call__": [("mail", "read"), ("crm", "read")],
        # The CRM server for Lead and Task actions, the mail server for reply drafts.
        "write_tools": [("crm", "write"), ("mail", "write")],
    }


def test_the_cli_reports_a_crm_server_that_cannot_start(monkeypatch: pytest.MonkeyPatch) -> None:
    async def execute(*args: Any) -> Any:
        raise live.WriteSessionUnavailable("no server")

    monkeypatch.setattr(AppService, "execute", lambda self, *args: execute(*args))

    with pytest.raises(cli.CommandError) as raised:
        cli._run(execute, 4, "digest")

    assert str(raised.value) == "Action 4: the CRM server could not be started; nothing was sent"


def test_the_cli_reports_a_mail_server_error_with_its_message(
    sessions: Sessions,
) -> None:
    sessions.replies["list_new_enquiries"] = None
    with pytest.raises(cli.CommandError) as raised:
        anyio.run(cli._live_inbox)
    assert str(raised.value) == "The mail server could not read the enquiry"
