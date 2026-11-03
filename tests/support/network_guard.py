"""Block network access to anything except the loopback interface during tests.

A blocked attempt raises NetworkBlockedError. It is also appended to the file named by
LEADOPS_NETWORK_GUARD_LOG, so the test run can fail a test even when the code under test
catches the error. Child Python processes install the same guard through sitecustomize.
"""

import ipaddress
import os
import socket
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

LOG_ENV = "LEADOPS_NETWORK_GUARD_LOG"

_original: dict[str, Any] = {}
_suspended = False


class NetworkBlockedError(ConnectionRefusedError):
    pass


def _is_loopback(host: object) -> bool:
    if host is None:
        return True
    if isinstance(host, bytes):
        host = host.decode(errors="replace")
    host = str(host).strip("[]").lower()
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.split("%")[0]).is_loopback
    except ValueError:
        return False


def _block(action: str, target: object) -> None:
    if _suspended:
        return
    log_path = os.environ.get(LOG_ENV)
    if log_path:
        with open(log_path, "a", encoding="utf-8") as log:
            log.write(f"pid {os.getpid()}: {action} {target!r}\n")
    raise NetworkBlockedError(f"Network access is blocked in tests: {action} {target!r}")


def _check(sock: socket.socket, address: Any, action: str) -> None:
    if sock.family in (socket.AF_INET, socket.AF_INET6) and not _is_loopback(address[0]):
        _block(action, address)


def _connect(self: socket.socket, address: Any) -> None:
    _check(self, address, "connect")
    return _original["connect"](self, address)


def _connect_ex(self: socket.socket, address: Any) -> int:
    _check(self, address, "connect")
    return _original["connect_ex"](self, address)


def _sendto(self: socket.socket, data: bytes, *args: Any) -> int:
    _check(self, args[-1], "sendto")
    return _original["sendto"](self, data, *args)


def _getaddrinfo(host: Any, *args: Any, **kwargs: Any) -> list:
    if not _is_loopback(host):
        _block("resolve", host)
    return _original["getaddrinfo"](host, *args, **kwargs)


def install() -> None:
    """Patch the socket module. Calling it again has no effect."""
    if _original:
        return
    _original.update(
        connect=socket.socket.connect,
        connect_ex=socket.socket.connect_ex,
        sendto=socket.socket.sendto,
        getaddrinfo=socket.getaddrinfo,
    )
    socket.socket.connect = _connect
    socket.socket.connect_ex = _connect_ex
    socket.socket.sendto = _sendto
    socket.getaddrinfo = _getaddrinfo


def is_suspended() -> bool:
    return _suspended


@contextmanager
def suspended() -> Iterator[None]:
    """Allow network access in this process, for opted-in live tests only."""
    global _suspended
    _suspended = True
    try:
        yield
    finally:
        _suspended = False


def take_attempts() -> list[str]:
    """Return the blocked attempts logged so far, by any process, and clear the log."""
    log_path = os.environ.get(LOG_ENV)
    if not log_path or not os.path.exists(log_path):
        return []
    with open(log_path, "r+", encoding="utf-8") as log:
        attempts = log.read().splitlines()
        log.seek(0)
        log.truncate()
    return attempts
