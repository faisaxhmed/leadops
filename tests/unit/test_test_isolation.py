"""The test run itself: no network access, no real configuration, live tests opt-in."""

import importlib.util
import os
import socket
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
from pydantic import ValidationError

from leadops import mcp_client
from leadops.config import Settings

import network_guard

ROOT = Path(__file__).resolve().parents[2]
# .invalid never resolves, so nothing could be contacted even without the guard.
BLOCKED_HOST = "leadops-test.invalid"
CONNECT_SCRIPT = (
    "import socket\n"
    "try:\n"
    f"    socket.create_connection(({BLOCKED_HOST!r}, 443), timeout=1)\n"
    "except OSError as exc:\n"
    "    print(type(exc).__name__)\n"
)


def test_outbound_connection_is_blocked_and_logged() -> None:
    with pytest.raises(network_guard.NetworkBlockedError):
        socket.create_connection((BLOCKED_HOST, 443), timeout=1)

    attempts = network_guard.take_attempts()
    assert len(attempts) == 1
    assert BLOCKED_HOST in attempts[0]


def test_connection_to_an_ip_address_is_blocked() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        with pytest.raises(network_guard.NetworkBlockedError):
            sock.connect(("192.0.2.1", 443))
    assert network_guard.take_attempts()


def test_swallowed_http_error_is_still_recorded() -> None:
    # httpx turns the guard's OSError into ConnectError, as it would for a real outage;
    # the attempt log is what lets the autouse check fail such a test.
    with pytest.raises(httpx.ConnectError):
        httpx.get(f"https://{BLOCKED_HOST}/", timeout=1)

    assert network_guard.take_attempts()


def test_a_test_that_hides_a_network_attempt_fails(pytester: pytest.Pytester) -> None:
    pytester.makeconftest((ROOT / "tests" / "conftest.py").read_text(encoding="utf-8"))
    pytester.makepyfile(
        "import httpx\n\n"
        "def test_hides_the_error():\n"
        "    try:\n"
        f"        httpx.get('https://{BLOCKED_HOST}/', timeout=1)\n"
        "    except httpx.HTTPError:\n"
        "        pass\n"
    )

    result = pytester.runpytest_subprocess("-p", "live_gate", "-p", "pytester")

    # The test body passes because it hides the error; the teardown check fails the run.
    result.assert_outcomes(passed=1, errors=1)
    assert result.ret != 0
    result.stdout.fnmatch_lines(["*Blocked network access during the test*"])


def test_loopback_connections_are_allowed() -> None:
    with socket.create_server(("127.0.0.1", 0)) as server:
        with socket.create_connection(server.getsockname(), timeout=1):
            pass
    assert network_guard.take_attempts() == []


def test_child_python_processes_are_guarded() -> None:
    result = subprocess.run(
        [sys.executable, "-c", CONNECT_SCRIPT], capture_output=True, text=True, timeout=30
    )

    assert result.stdout.strip() == "NetworkBlockedError"
    assert any(BLOCKED_HOST in attempt for attempt in network_guard.take_attempts())


def test_mcp_server_processes_are_guarded_and_get_no_credentials() -> None:
    env = mcp_client.server_parameters("crm", "read").env

    assert not any(name.startswith(("SF_", "GMAIL_", "ANTHROPIC_")) for name in env)
    result = subprocess.run(
        [sys.executable, "-c", CONNECT_SCRIPT],
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert result.stdout.strip() == "NetworkBlockedError"
    assert network_guard.take_attempts()


def test_no_configuration_variables_are_inherited() -> None:
    assert not [name for name in os.environ if name.startswith(("SF_", "GMAIL_", "ANTHROPIC_"))]


def test_tests_do_not_run_from_the_repository_root() -> None:
    assert Path.cwd().resolve() != ROOT


def test_settings_never_read_a_dotenv_file_implicitly(tmp_path, monkeypatch) -> None:
    (tmp_path / ".env").write_text(
        "SF_DOMAIN_URL=https://example-org.my.salesforce.com\n"
        "SF_CLIENT_ID=from-dotenv\n"
        "SF_CLIENT_SECRET=from-dotenv\n",
        encoding="utf-8",
    )
    monkeypatch.chdir(tmp_path)

    with pytest.raises(ValidationError):
        Settings()


def test_live_settings_are_refused_outside_live_tests(pytester: pytest.Pytester) -> None:
    pytester.makeconftest((ROOT / "tests" / "conftest.py").read_text(encoding="utf-8"))
    pytester.makepyfile("def test_uses_live(live_settings):\n    pass\n")

    # A subprocess, because this conftest's configure hooks change the process environment.
    result = pytester.runpytest_subprocess("-p", "live_gate", "-p", "pytester")

    result.assert_outcomes(errors=1)
    result.stdout.fnmatch_lines(["*live_settings needs an integration test*"])


@pytest.fixture
def integration_suite(pytester: pytest.Pytester) -> pytest.Pytester:
    pytester.makeini(
        "[pytest]\n"
        "addopts = -p live_gate -m 'not integration' --strict-markers\n"
        "markers =\n"
        "    integration: live\n"
    )
    pytester.makepyfile(
        "import pytest\n\n"
        "@pytest.mark.integration\n"
        "def test_live():\n    pass\n\n"
        "def test_offline():\n    pass\n"
    )
    return pytester


def test_integration_tests_are_deselected_by_default(integration_suite, monkeypatch) -> None:
    monkeypatch.setenv("LEADOPS_LIVE", "1")

    integration_suite.runpytest().assert_outcomes(passed=1, deselected=1)


def test_selected_integration_tests_skip_without_live_flag(integration_suite, monkeypatch) -> None:
    monkeypatch.delenv("LEADOPS_LIVE", raising=False)

    result = integration_suite.runpytest("-m", "integration", "-rs")

    result.assert_outcomes(skipped=1, deselected=1)
    result.stdout.fnmatch_lines(["*LEADOPS_LIVE=1*"])


def test_integration_tests_run_with_marker_and_live_flag(integration_suite, monkeypatch) -> None:
    monkeypatch.setenv("LEADOPS_LIVE", "1")

    integration_suite.runpytest("-m", "integration").assert_outcomes(passed=1, deselected=1)


@pytest.mark.parametrize("script", ["smoke_gmail.py", "smoke_salesforce.py", "smoke_mcp.py"])
def test_smoke_scripts_refuse_to_run_without_live_flag(
    script: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("LEADOPS_LIVE", raising=False)
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location(
        script.removesuffix(".py"), ROOT / "scripts" / script
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert module.main() == 2
    assert "LEADOPS_LIVE=1" in capsys.readouterr().err


@pytest.mark.parametrize("value", ["", "0", "true", "yes"])
def test_only_the_exact_value_1_opts_in(value: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    import live_opt_in

    monkeypatch.setenv("LEADOPS_LIVE", value)

    assert live_opt_in.live_run_confirmed("a service") is False
