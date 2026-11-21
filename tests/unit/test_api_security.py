"""Request protections of the web API: loopback peers and host names only, no
cross-site or cross-origin use, JSON with the custom header for every request that can
change state, and nothing read or changed by a refused request."""

import sqlite3
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from leadops.actions import store
from leadops.api import __main__ as api_main
from leadops.api.app import Services, create_app
from leadops.api.security import MAX_BODY_BYTES, REQUEST_HEADER, local_hosts
from leadops.config import ApiSettings

from action_factories import lead_envelope
from fake_crm import NOW, Clock

BASE = "http://127.0.0.1:8000"
PEER = ("127.0.0.1", 50000)


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "leadops.db"
    conn = store.connect(path)
    store.insert_proposal(conn, lead_envelope(), actor="p", now=NOW)
    conn.close()
    return path


@pytest.fixture
def app(db_path: Path) -> Any:
    async def inbox(limit: int) -> list[str]:
        raise AssertionError("not used")

    def no_tools() -> Any:
        raise AssertionError("no write session may be opened")

    services = Services(
        db_path=db_path,
        ttl=timedelta(hours=24),
        open_tools=no_tools,
        inbox=inbox,
        processor=no_tools,
        max_messages=1,
        list_limit=1,
        clock=Clock(),
    )
    return create_app(services, hosts=local_hosts(8000))


@pytest.fixture
def client(app: Any) -> Iterator[TestClient]:
    with TestClient(app, base_url=BASE, client=PEER) as test_client:
        yield test_client


def snapshot(db_path: Path) -> list[str]:
    conn = sqlite3.connect(db_path)
    try:
        return list(conn.iterdump())
    finally:
        conn.close()


def approval(db_path: Path) -> tuple[str, dict[str, Any]]:
    conn = sqlite3.connect(db_path)
    digest = conn.execute("SELECT payload_hash FROM actions WHERE row_id = 1").fetchone()[0]
    conn.close()
    return "/api/actions/1/approve", {"payload_hash": digest, "reviewer_id": "faisa"}


def code(response: Any) -> str:
    return response.json()["error"]["code"]


def test_a_valid_request_is_accepted(client: TestClient, db_path: Path) -> None:
    path, body = approval(db_path)
    response = client.post(path, json=body, headers={REQUEST_HEADER: "1"})
    assert response.status_code == 200


def test_requests_from_other_machines_are_refused(app: Any, db_path: Path) -> None:
    before = snapshot(db_path)
    path, body = approval(db_path)
    for peer in (("192.168.1.20", 50000), ("10.0.0.5", 1), ("testclient", 50000)):
        with TestClient(app, base_url=BASE, client=peer) as client:
            assert code(client.get("/api/actions")) == "not_local"
            response = client.post(path, json=body, headers={REQUEST_HEADER: "1"})
            assert (response.status_code, code(response)) == (403, "not_local")
    assert snapshot(db_path) == before


def test_ipv6_loopback_is_local(app: Any) -> None:
    with TestClient(app, base_url=BASE, client=("::1", 50000)) as client:
        assert client.get("/api/actions").status_code == 200


@pytest.mark.parametrize(
    "host", ["evil.example:8000", "127.0.0.1:9000", "127.0.0.1", "0.0.0.0:8000", "", "LEADOPS"]
)
def test_other_host_names_are_refused(client: TestClient, db_path: Path, host: str) -> None:
    before = snapshot(db_path)
    path, body = approval(db_path)

    read = client.get("/api/actions", headers={"host": host})
    write = client.post(path, json=body, headers={"host": host, REQUEST_HEADER: "1"})

    assert (read.status_code, code(read)) == (403, "unknown_host")
    assert (write.status_code, code(write)) == (403, "unknown_host")
    assert snapshot(db_path) == before


def test_localhost_is_accepted(app: Any) -> None:
    with TestClient(app, base_url="http://localhost:8000", client=PEER) as client:
        assert client.get("/api/overview").status_code == 200


@pytest.mark.parametrize("site", ["cross-site", "same-site"])
def test_cross_site_requests_are_refused(client: TestClient, db_path: Path, site: str) -> None:
    before = snapshot(db_path)
    path, body = approval(db_path)
    headers = {"sec-fetch-site": site, REQUEST_HEADER: "1"}

    assert code(client.get("/api/actions", headers=headers)) == "cross_site_request"
    assert code(client.post(path, json=body, headers=headers)) == "cross_site_request"
    assert snapshot(db_path) == before


@pytest.mark.parametrize("site", ["same-origin", "none"])
def test_same_origin_and_direct_requests_are_accepted(client: TestClient, site: str) -> None:
    assert client.get("/api/actions", headers={"sec-fetch-site": site}).status_code == 200


@pytest.mark.parametrize(
    "origin",
    [
        "http://evil.example",
        "null",
        "https://127.0.0.1:8000",
        "http://127.0.0.1:9000",
        "http://localhost:8000",  # another origin than the one the request names
    ],
)
def test_other_origins_are_refused(client: TestClient, db_path: Path, origin: str) -> None:
    before = snapshot(db_path)
    path, body = approval(db_path)
    headers = {"origin": origin, REQUEST_HEADER: "1"}

    read = client.get("/api/actions", headers=headers)
    write = client.post(path, json=body, headers=headers)

    assert (read.status_code, code(read)) == (403, "cross_origin_request")
    assert (write.status_code, code(write)) == (403, "cross_origin_request")
    assert "access-control-allow-origin" not in write.headers
    assert snapshot(db_path) == before


def test_the_own_origin_is_accepted(client: TestClient, db_path: Path) -> None:
    path, body = approval(db_path)
    headers = {"origin": BASE, REQUEST_HEADER: "1", "sec-fetch-site": "same-origin"}
    assert client.post(path, json=body, headers=headers).status_code == 200


def test_a_cors_preflight_gets_no_permission(client: TestClient) -> None:
    response = client.options(
        "/api/actions/1/approve",
        headers={
            "origin": "http://evil.example",
            "access-control-request-method": "POST",
            "access-control-request-headers": REQUEST_HEADER,
        },
    )
    assert response.status_code == 403
    assert not any(name.startswith("access-control-") for name in response.headers)


@pytest.mark.parametrize("value", [None, "0", "true", ""])
def test_changes_need_the_custom_header(
    client: TestClient, db_path: Path, value: str | None
) -> None:
    before = snapshot(db_path)
    path, body = approval(db_path)
    headers = {} if value is None else {REQUEST_HEADER: value}

    response = client.post(path, json=body, headers=headers)

    assert (response.status_code, code(response)) == (403, "missing_request_header")
    assert snapshot(db_path) == before


@pytest.mark.parametrize(
    "content_type",
    ["text/plain", "application/x-www-form-urlencoded", "multipart/form-data", None],
)
def test_changes_must_be_json(client: TestClient, db_path: Path, content_type: str | None) -> None:
    import json

    before = snapshot(db_path)
    path, body = approval(db_path)
    headers = {REQUEST_HEADER: "1"}
    if content_type is not None:
        headers["content-type"] = content_type

    response = client.post(path, content=json.dumps(body).encode(), headers=headers)

    assert (response.status_code, code(response)) == (415, "json_required")
    assert snapshot(db_path) == before


def test_json_with_a_charset_is_accepted(client: TestClient, db_path: Path) -> None:
    import json

    path, body = approval(db_path)
    headers = {REQUEST_HEADER: "1", "content-type": "application/json; charset=utf-8"}
    assert client.post(path, content=json.dumps(body), headers=headers).status_code == 200


def test_large_or_unsized_bodies_are_refused(client: TestClient, db_path: Path) -> None:
    before = snapshot(db_path)
    path, body = approval(db_path)
    headers = {REQUEST_HEADER: "1", "content-type": "application/json"}
    padded = {**body, "padding": "x" * MAX_BODY_BYTES}

    too_large = client.post(path, json=padded, headers={REQUEST_HEADER: "1"})

    def chunks() -> Iterator[bytes]:
        yield b'{"payload_hash": "'
        yield b'"}'

    unsized = client.post(path, content=chunks(), headers=headers)

    assert (too_large.status_code, code(too_large)) == (413, "body_too_large")
    assert (unsized.status_code, code(unsized)) == (411, "length_required")
    assert snapshot(db_path) == before


def test_every_response_is_kept_out_of_caches_and_frames(client: TestClient) -> None:
    for response in (
        client.get("/api/overview"),
        client.get("/api/actions/42"),
        client.get("/api/overview", headers={"host": "evil.example:8000"}),
    ):
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["x-frame-options"] == "DENY"
        assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
        assert "access-control-allow-origin" not in response.headers


def test_websockets_are_refused(client: TestClient) -> None:
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/api/overview"):
            pass


def test_the_server_listens_on_127_0_0_1_only(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    started: dict[str, Any] = {}
    monkeypatch.setenv("LEADOPS_DB_PATH", str(tmp_path / "api.db"))
    monkeypatch.setenv("LEADOPS_API_PORT", "8123")
    monkeypatch.setattr(api_main.uvicorn, "run", lambda app, **options: started.update(options))

    api_main.main()

    assert started["host"] == "127.0.0.1"
    assert started["port"] == 8123
    assert started["proxy_headers"] is False
    assert (tmp_path / "api.db").exists()


@pytest.mark.parametrize("port", ["80", "0", "70000", "http"])
def test_the_port_setting_is_validated(monkeypatch: pytest.MonkeyPatch, port: str) -> None:
    monkeypatch.setenv("LEADOPS_API_PORT", port)
    with pytest.raises(ValueError):
        ApiSettings(_env_file=None)
