"""Request protections of the local web API.

The application listens on 127.0.0.1 only. On top of that, every request is checked
before it reaches a route, and a refused request reaches no route, so it reads and
changes nothing:
- the peer address must be a loopback address;
- the Host header must name the application's own address and port (127.0.0.1 or
  localhost), which stops DNS-rebinding pages from talking to it under another name;
- Sec-Fetch-Site, when the browser sends it, must be same-origin or none (typed or
  bookmarked), and Origin, when sent, must be this application's own origin, so pages
  on other sites cannot use it;
- a request that can change state (any method other than GET and HEAD) must also be
  JSON (Content-Type application/json), carry the application's custom header
  REQUEST_HEADER with the value "1", and declare a body of at most MAX_BODY_BYTES. A
  page on another site cannot add a custom header without a CORS preflight, and the
  application answers no preflight with permission (it sends no CORS headers).
Every response also gets headers that keep it out of caches and frames.
"""

import ipaddress
import json
from collections.abc import Iterable

from starlette.types import ASGIApp, Message, Receive, Scope, Send

REQUEST_HEADER = "x-leadops-request"
MAX_BODY_BYTES = 16 * 1024
_SAFE_METHODS = frozenset({"GET", "HEAD"})
_SAME_SITE = frozenset({"same-origin", "none"})
_RESPONSE_HEADERS = [
    (b"cache-control", b"no-store"),
    (b"x-content-type-options", b"nosniff"),
    (b"x-frame-options", b"DENY"),
    (b"referrer-policy", b"no-referrer"),
    (b"content-security-policy", b"default-src 'self'; frame-ancestors 'none'"),
]


def local_hosts(port: int) -> frozenset[str]:
    """The Host header values accepted for an application listening on port."""
    return frozenset({f"127.0.0.1:{port}", f"localhost:{port}"})


def _is_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class RequestGuard:
    """ASGI middleware applying the checks in the module docstring."""

    def __init__(self, app: ASGIApp, *, hosts: Iterable[str], is_local_peer=_is_loopback) -> None:
        self._app = app
        self._hosts = frozenset(host.lower() for host in hosts)
        self._is_local_peer = is_local_peer

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "websocket":
            await self._refuse_websocket(send)
            return
        if scope["type"] != "http":
            await self._app(scope, receive, send)
            return
        refusal = self._refusal(scope)
        if refusal is not None:
            status, code = refusal
            await _error(send, status, code)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                message["headers"] = list(message.get("headers", [])) + _RESPONSE_HEADERS
            await send(message)

        await self._app(scope, receive, send_with_headers)

    def _refusal(self, scope: Scope) -> tuple[int, str] | None:
        headers = _headers(scope)
        client = scope.get("client")
        if client is None or not self._is_local_peer(client[0]):
            return 403, "not_local"
        host = headers.get("host", "").lower()
        if host not in self._hosts:
            return 403, "unknown_host"
        site = headers.get("sec-fetch-site")
        if site is not None and site.lower() not in _SAME_SITE:
            return 403, "cross_site_request"
        origin = headers.get("origin")
        if origin is not None and origin.lower() != f"http://{host}":
            return 403, "cross_origin_request"
        if scope["method"] in _SAFE_METHODS:
            return None
        if headers.get(REQUEST_HEADER) != "1":
            return 403, "missing_request_header"
        media_type = headers.get("content-type", "").split(";")[0].strip().lower()
        if media_type != "application/json":
            return 415, "json_required"
        length = headers.get("content-length")
        if length is None or not length.isdigit():
            return 411, "length_required"
        if int(length) > MAX_BODY_BYTES:
            return 413, "body_too_large"
        return None

    @staticmethod
    async def _refuse_websocket(send: Send) -> None:
        await send({"type": "websocket.close", "code": 1008})


def _headers(scope: Scope) -> dict[str, str]:
    """Request headers by lowercase name; a repeated header keeps its first value, except
    that a repeated Host or Origin makes the value unusable (empty)."""
    found: dict[str, str] = {}
    for raw_name, raw_value in scope.get("headers", []):
        name = raw_name.decode("latin-1").lower()
        value = raw_value.decode("latin-1")
        if name in found and name in ("host", "origin"):
            found[name] = "\x00"
            continue
        found.setdefault(name, value)
    return found


async def _error(send: Send, status: int, code: str) -> None:
    body = json.dumps({"error": {"code": code}}).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode()),
                *_RESPONSE_HEADERS,
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})
