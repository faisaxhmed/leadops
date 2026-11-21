"""The web API smoke script: opt-in, and its protection checks against a server."""

import importlib.util
import subprocess
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def smoke(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location("smoke_api", ROOT / "scripts" / "smoke_api.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_it_does_nothing_without_the_opt_in(smoke: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LEADOPS_LIVE", raising=False)
    monkeypatch.setattr("sys.argv", ["smoke_api.py", "--sync"])
    started: list[Any] = []
    monkeypatch.setattr(subprocess, "Popen", lambda *args, **kwargs: started.append(args))

    assert smoke.main() == 2
    assert started == []


def test_the_free_port_is_on_loopback_and_unused(smoke: Any) -> None:
    import socket

    port = smoke.free_port()
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", port))
    assert 0 < port < 65536
