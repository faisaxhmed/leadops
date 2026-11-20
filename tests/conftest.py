import json
import os
import tempfile
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import anyio
import pytest
from mcp.client.stdio import get_default_environment
from mcp.server.fastmcp import FastMCP
from mcp.shared.memory import create_connected_server_and_client_session
from mcp.types import CallToolResult

from leadops import mcp_client
from leadops.config import DraftingSettings, ExtractionSettings, Settings

import live_gate
import network_guard

pytest_plugins = ["pytester"]

ROOT = Path(__file__).resolve().parents[1]
FIXTURES_DIR = Path(__file__).parent / "fixtures"
SUPPORT_DIR = Path(__file__).parent / "support"

# Configuration that could point tests at real services. It is removed for the whole
# session; only opted-in live tests get it back, through live_settings.
CONFIG_PREFIXES = ("SF_", "GMAIL_", "ANTHROPIC_")
_ORIGINAL_CONFIG = {k: v for k, v in os.environ.items() if k.startswith(CONFIG_PREFIXES)}


def pytest_configure(config: pytest.Config) -> None:
    descriptor, log_path = tempfile.mkstemp(prefix="leadops-network-guard-", suffix=".log")
    os.close(descriptor)
    os.environ[network_guard.LOG_ENV] = log_path
    # Child Python processes import sitecustomize from here and install the guard too.
    os.environ["PYTHONPATH"] = os.pathsep.join(
        filter(None, [str(SUPPORT_DIR), os.environ.get("PYTHONPATH")])
    )
    network_guard.install()


def pytest_unconfigure(config: pytest.Config) -> None:
    log_path = os.environ.pop(network_guard.LOG_ENV, None)
    if log_path and os.path.exists(log_path):
        os.remove(log_path)


def _guarded_child_environment() -> dict[str, str]:
    # MCP servers start with a filtered environment, so the guard settings are added back.
    env = get_default_environment()
    if not network_guard.is_suspended():
        env["PYTHONPATH"] = os.environ["PYTHONPATH"]
        env[network_guard.LOG_ENV] = os.environ[network_guard.LOG_ENV]
    return env


@pytest.fixture(scope="session", autouse=True)
def isolated_configuration(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Keep real credentials out of every test: no config variables, no .env file."""
    with pytest.MonkeyPatch.context() as patch:
        for name in _ORIGINAL_CONFIG:
            patch.delenv(name)
        patch.setitem(Settings.model_config, "env_file", None)
        patch.setitem(ExtractionSettings.model_config, "env_file", None)
        patch.setitem(DraftingSettings.model_config, "env_file", None)
        patch.chdir(tmp_path_factory.mktemp("cwd"))
        patch.setattr(mcp_client, "get_default_environment", _guarded_child_environment)
        yield


@pytest.fixture(autouse=True)
def no_network_access(request: pytest.FixtureRequest) -> Iterator[None]:
    """Fail any test during which a process tried to reach the network, even if the
    code under test caught the error. Opted-in live tests run without the guard."""
    if live_gate.is_live_test(request.node):
        network_guard.take_attempts()
        with network_guard.suspended():
            yield
        return

    yield
    attempts = network_guard.take_attempts()
    if attempts:
        pytest.fail("Blocked network access during the test:\n" + "\n".join(attempts))


@pytest.fixture
def live_settings(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Settings:
    """Real settings from the environment and the repository's .env, for live tests only."""
    if not live_gate.is_live_test(request.node):
        pytest.fail(f"live_settings needs an integration test run with {live_gate.LIVE_ENV}=1")
    for name, value in _ORIGINAL_CONFIG.items():
        monkeypatch.setenv(name, value)
    return Settings(_env_file=ROOT / ".env")


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        _env_file=None,
        sf_domain_url="https://example-org.my.salesforce.com",
        sf_client_id="test-client-id",
        sf_client_secret="test-client-secret",
        sf_api_version="62.0",
        gmail_credentials_path=tmp_path / "credentials.json",
        gmail_token_path=tmp_path / "token.json",
        gmail_lead_query="label:leadops-inbound",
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
