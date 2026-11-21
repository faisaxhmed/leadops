"""Start LeadOps MCP servers as stdio child processes and connect to them.

Every wait is bounded: starting the server process and the MCP handshake must finish
within startup_timeout, and each request on the session (a tool call or tool listing)
waits at most request_timeout for its reply unless the caller passes its own limit.
A request that times out raises McpError; a start-up that times out raises
TimeoutError. Leaving the session closes the server's input and ends the process
(terminated after a short grace period), also when a tool call is still running in it.
"""

import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Literal

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import get_default_environment, stdio_client
from mcp.types import Tool

from leadops.mcp_servers.toolsets import ToolsetMode

ServerName = Literal["mail", "crm"]

# Python start-up, server imports and the initialize handshake.
STARTUP_TIMEOUT = timedelta(seconds=30)
# Default wait for the reply to one request. Gmail and Salesforce requests inside the
# servers have shorter HTTP timeouts of their own.
REQUEST_TIMEOUT = timedelta(seconds=60)

_SERVER_MODULES: dict[ServerName, str] = {
    "mail": "leadops.mcp_servers.mail_server",
    "crm": "leadops.mcp_servers.crm_server",
}
# Servers receive their own configuration and nothing else from the parent environment.
_SERVER_ENV_PREFIXES = ("GMAIL_", "SF_")


def server_parameters(
    server: ServerName, mode: ToolsetMode, cwd: Path | None = None, *, db_path: Path | None = None
) -> StdioServerParameters:
    """Parameters for one server process. A write-mode server learns the action
    database from db_path, or else from LEADOPS_DB_PATH in this process's environment."""
    env = get_default_environment()
    env.update(
        (key, value) for key, value in os.environ.items() if key.startswith(_SERVER_ENV_PREFIXES)
    )
    # Only a write-mode server uses the action database, so only it learns where it is.
    if mode == "write":
        if db_path is not None:
            env["LEADOPS_DB_PATH"] = str(db_path)
        elif "LEADOPS_DB_PATH" in os.environ:
            env["LEADOPS_DB_PATH"] = os.environ["LEADOPS_DB_PATH"]
    return StdioServerParameters(
        command=sys.executable,
        args=["-m", _SERVER_MODULES[server], "--mode", mode],
        env=env,
        cwd=cwd,
    )


@asynccontextmanager
async def open_session(
    server: ServerName,
    mode: ToolsetMode,
    cwd: Path | None = None,
    *,
    db_path: Path | None = None,
    startup_timeout: timedelta | None = None,
    request_timeout: timedelta | None = None,
) -> AsyncIterator[ClientSession]:
    """Start a server in the given toolset mode and yield an initialised session.

    An error raised inside the session reaches the caller as itself, not wrapped in
    the exception groups of the transport's task groups. The limits default to
    STARTUP_TIMEOUT and REQUEST_TIMEOUT.
    """
    startup_timeout = startup_timeout or STARTUP_TIMEOUT
    request_timeout = request_timeout or REQUEST_TIMEOUT
    parameters = server_parameters(server, mode, cwd, db_path=db_path)
    try:
        async with stdio_client(parameters) as (read, write):
            async with ClientSession(read, write, read_timeout_seconds=request_timeout) as session:
                with anyio.fail_after(startup_timeout.total_seconds()):
                    await session.initialize()
                yield session
    except BaseExceptionGroup as group:
        single = _single_error(group)
        if single is None:
            raise
        raise single from None


def _single_error(group: BaseExceptionGroup) -> Exception | None:
    """The only error inside nested exception groups, if there is exactly one."""
    leaves: list[BaseException] = []
    pending: list[BaseException] = [group]
    while pending:
        current = pending.pop()
        if isinstance(current, BaseExceptionGroup):
            pending.extend(current.exceptions)
        else:
            leaves.append(current)
    if len(leaves) == 1 and isinstance(leaves[0], Exception):
        return leaves[0]
    return None


async def discover_tools(
    server: ServerName, mode: ToolsetMode, cwd: Path | None = None
) -> list[Tool]:
    async with open_session(server, mode, cwd) as session:
        return (await session.list_tools()).tools
