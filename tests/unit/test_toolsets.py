"""Capability limits: no sending, no deleting, and no write tools in read mode."""

import re
from pathlib import Path

import anyio
import pytest
from mcp.types import Tool

from leadops.mcp_client import discover_tools, server_parameters
from leadops.mcp_servers.toolsets import parse_mode

ROOT = Path(__file__).resolve().parents[2]
SOURCE_FILES = sorted([*(ROOT / "src").rglob("*.py"), *(ROOT / "scripts").rglob("*.py")])

READ_TOOLS = {
    "mail": {"list_new_enquiries", "get_enquiry", "get_sender_history"},
    "crm": {"search_crm", "get_crm_record", "get_crm_activity"},
}
WRITE_VERBS = {"create", "upsert", "update", "insert", "modify", "write"}
SEND_OR_DELETE_VERBS = {"send", "delete", "trash", "remove"}
SEND_PATTERNS = [r"\.send\s*\(", r"\bsend_message\b", r"\bsendMessage\b"]
DELETE_PATTERNS = [
    r"\.delete\s*\(",
    r"\.trash\s*\(",
    r"\.untrash\s*\(",
    r"\bbatchDelete\b",
    r"[\"']DELETE[\"']",
]


def tools_of(server: str, mode: str, cwd: Path) -> list[Tool]:
    return anyio.run(discover_tools, server, mode, cwd)


def name_parts(tool_name: str) -> set[str]:
    return set(tool_name.lower().split("_"))


@pytest.fixture(scope="module")
def discovered(tmp_path_factory: pytest.TempPathFactory) -> dict[str, list[Tool]]:
    # An empty working directory proves discovery needs no .env file or credentials.
    cwd = tmp_path_factory.mktemp("no-config")
    return {server: tools_of(server, "read", cwd) for server in READ_TOOLS}


@pytest.mark.parametrize("server", sorted(READ_TOOLS))
def test_read_mode_lists_exactly_the_read_tools(server: str, discovered) -> None:
    assert {tool.name for tool in discovered[server]} == READ_TOOLS[server]


@pytest.mark.parametrize("server", sorted(READ_TOOLS))
def test_read_mode_tools_are_all_marked_read_only(server: str, discovered) -> None:
    for tool in discovered[server]:
        assert tool.annotations is not None
        assert tool.annotations.readOnlyHint is True
        assert tool.annotations.destructiveHint is False
        assert not name_parts(tool.name) & (WRITE_VERBS | SEND_OR_DELETE_VERBS)


@pytest.mark.parametrize("server", sorted(READ_TOOLS))
def test_no_tool_can_send_or_delete_in_any_mode(server: str, tmp_path: Path) -> None:
    for mode in ("read", "write"):
        for tool in tools_of(server, mode, tmp_path):
            assert not name_parts(tool.name) & SEND_OR_DELETE_VERBS


@pytest.mark.parametrize("pattern", SEND_PATTERNS)
def test_source_has_no_email_sending_call(pattern: str) -> None:
    hits = [path.name for path in SOURCE_FILES if re.search(pattern, path.read_text("utf-8"))]
    assert hits == []


@pytest.mark.parametrize("pattern", DELETE_PATTERNS)
def test_source_has_no_delete_call(pattern: str) -> None:
    hits = [path.name for path in SOURCE_FILES if re.search(pattern, path.read_text("utf-8"))]
    assert hits == []


def test_source_files_are_scanned() -> None:
    names = {path.name for path in SOURCE_FILES}
    assert {"gmail_adapter.py", "salesforce_adapter.py", "mail_server.py", "crm_server.py"} <= names


def test_mode_is_required_and_limited_to_read_or_write() -> None:
    assert parse_mode(["--mode", "read"]) == "read"
    for argv in ([], ["--mode", "admin"]):
        with pytest.raises(SystemExit):
            parse_mode(argv)


def test_servers_receive_only_their_own_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SF_CLIENT_ID", "sf-value")
    monkeypatch.setenv("GMAIL_LEAD_QUERY", "gmail-value")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "unrelated-secret")

    env = server_parameters("crm", "read").env

    assert env["SF_CLIENT_ID"] == "sf-value"
    assert env["GMAIL_LEAD_QUERY"] == "gmail-value"
    assert "ANTHROPIC_API_KEY" not in env
