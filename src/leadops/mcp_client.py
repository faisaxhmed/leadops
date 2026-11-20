"""Start LeadOps MCP servers as stdio child processes and connect to them."""

import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import get_default_environment, stdio_client
from mcp.types import Tool

from leadops.mcp_servers.toolsets import ToolsetMode

ServerName = Literal["mail", "crm"]

_SERVER_MODULES: dict[ServerName, str] = {
    "mail": "leadops.mcp_servers.mail_server",
    "crm": "leadops.mcp_servers.crm_server",
}
# Servers receive their own configuration and nothing else from the parent environment.
_SERVER_ENV_PREFIXES = ("GMAIL_", "SF_")


def server_parameters(
    server: ServerName, mode: ToolsetMode, cwd: Path | None = None
) -> StdioServerParameters:
    env = get_default_environment()
    env.update(
        (key, value) for key, value in os.environ.items() if key.startswith(_SERVER_ENV_PREFIXES)
    )
    # Only a write-mode server uses the action database, so only it learns where it is.
    if mode == "write" and "LEADOPS_DB_PATH" in os.environ:
        env["LEADOPS_DB_PATH"] = os.environ["LEADOPS_DB_PATH"]
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", _SERVER_MODULES[server], "--mode", mode],
        env=env,
        cwd=cwd,
    )


@asynccontextmanager
async def open_session(
    server: ServerName, mode: ToolsetMode, cwd: Path | None = None
) -> AsyncIterator[ClientSession]:
    """Start a server in the given toolset mode and yield an initialised session."""
    async with stdio_client(server_parameters(server, mode, cwd)) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            yield session


async def discover_tools(
    server: ServerName, mode: ToolsetMode, cwd: Path | None = None
) -> list[Tool]:
    async with open_session(server, mode, cwd) as session:
        return (await session.list_tools()).tools
