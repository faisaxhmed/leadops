import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import anyio
import pytest
from mcp.server.fastmcp import FastMCP
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import CallToolResult

from leadops.config import Settings

FIXTURES_DIR = Path(__file__).parent / "fixtures"


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        sf_domain_url="https://example-org.my.salesforce.com",
        sf_client_id="test-client-id",
        sf_client_secret="test-client-secret",
        sf_api_version="62.0",
        gmail_token_path=tmp_path / "token.json",
    )


@pytest.fixture
def gmail_message() -> Callable[[str], dict[str, Any]]:
    def load(name: str) -> dict[str, Any]:
        path = FIXTURES_DIR / "gmail" / f"{name}.json"
        return json.loads(path.read_text(encoding="utf-8"))

    return load


ToolCaller = Callable[[FastMCP, str, dict[str, Any]], CallToolResult]


@pytest.fixture
def call_tool() -> ToolCaller:
    """Call a tool on a server through a connected in-memory MCP client session."""

    def call(server: FastMCP, name: str, arguments: dict[str, Any]) -> CallToolResult:
        async def run() -> CallToolResult:
            async with create_connected_server_and_client_session(server) as session:
                return await session.call_tool(name, arguments)

        return anyio.run(run)

    return call
