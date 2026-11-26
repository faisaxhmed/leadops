"""Screen data through the web API: enquiry stages, stage counts, action timestamps,
per-enquiry activity and serving the built frontend."""

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from leadops import enquiries
from leadops.actions import store
from leadops.api.app import Services, create_app
from leadops.api.security import REQUEST_HEADER, local_hosts

from action_factories import lead_envelope
from fake_crm import NOW, Clock
from fake_pipeline import message, processed

BASE = "http://127.0.0.1:8000"
PEER = ("127.0.0.1", 50000)
HEADERS = {REQUEST_HEADER: "1"}


def services(db_path: Path) -> Services:
    async def inbox(limit: int) -> list[str]:
        raise AssertionError("not used")

    def unused() -> Any:
        raise AssertionError("not used")

    return Services(
        db_path=db_path,
        ttl=timedelta(hours=24),
        open_tools=unused,
        inbox=inbox,
        processor=unused,
        max_messages=1,
        list_limit=1,
        clock=Clock(),
    )


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    path = tmp_path / "leadops.db"
    conn = store.connect(path)
    raw = message()
    enquiries.process_and_record(conn, processed(raw=raw), raw, now=NOW)
    enquiries.record_failure(conn, "failed1", "TimeoutError", now=NOW)
    # An action without an enquiry record (from before enquiry records existed).
    store.insert_proposal(conn, lead_envelope(enquiry_id="orphan1"), actor="p", now=NOW)
    conn.close()
    return path


@pytest.fixture
def client(db_path: Path) -> Iterator[TestClient]:
    app = create_app(services(db_path), hosts=local_hosts(8000))
    with TestClient(app, base_url=BASE, client=PEER, headers=HEADERS) as test_client:
        yield test_client


def test_enquiries_carry_their_stage_and_next_step(client: TestClient) -> None:
    listed = {e["gmail_id"]: e for e in client.get("/api/enquiries").json()}

    assert set(listed) == {message().gmail_id, "failed1"}  # no record is made up for orphan1
    first = listed[message().gmail_id]
    lead = next(a for a in first["actions"] if a["kind"] == "crm.create_lead")
    assert (first["stage"], first["next_step"], first["next_row_id"], first["resolution"]) == (
        "to_decide",
        "approve",
        lead["row_id"],
        None,
    )
    failed = listed["failed1"]
    assert (failed["stage"], failed["next_step"], failed["next_row_id"]) == (
        "needs_attention",
        "processing_retrying",
        None,
    )
    assert client.get(f"/api/enquiries/{message().gmail_id}").json()["stage"] == "to_decide"


def test_action_summaries_carry_their_timestamps(client: TestClient) -> None:
    for action in client.get("/api/actions").json():
        assert action["created_at"].endswith("Z") and action["updated_at"] >= action["created_at"]


def test_the_overview_counts_enquiries_by_stage(client: TestClient) -> None:
    by_stage = {
        s["stage"]: s["count"] for s in client.get("/api/overview").json()["enquiries_by_stage"]
    }
    assert by_stage == {"to_decide": 1, "needs_attention": 1, "done": 0}


def test_the_stage_follows_a_decision(client: TestClient) -> None:
    enquiry = client.get(f"/api/enquiries/{message().gmail_id}").json()
    for action in (a for a in enquiry["actions"] if a["kind"].startswith("crm.")):
        detail = client.get(f"/api/actions/{action['row_id']}").json()
        response = client.post(
            f"/api/actions/{action['row_id']}/reject",
            json={"payload_hash": detail["payload_hash"], "reviewer_id": "faisa"},
        )
        assert response.status_code == 200

    # The CRM decisions are made; the customer reply is still to decide on its own.
    middle = client.get(f"/api/enquiries/{message().gmail_id}").json()
    reply = next(a for a in middle["actions"] if a["kind"] == "mail.create_reply_draft")
    assert (middle["stage"], middle["next_step"], middle["next_row_id"]) == (
        "to_decide",
        "review_reply",
        reply["row_id"],
    )
    response = client.post(
        f"/api/actions/{reply['row_id']}/reject",
        json={"payload_hash": reply["payload_hash"], "reviewer_id": "faisa"},
    )
    assert response.status_code == 200

    after = client.get(f"/api/enquiries/{message().gmail_id}").json()
    assert (after["stage"], after["next_step"], after["resolution"]) == ("done", None, "declined")


def test_an_enquiry_has_its_own_activity(client: TestClient) -> None:
    gmail_id = message().gmail_id
    rows = {a["row_id"] for a in client.get(f"/api/enquiries/{gmail_id}").json()["actions"]}

    events = client.get(f"/api/enquiries/{gmail_id}/activity").json()

    assert events and {e["row_id"] for e in events} == rows
    assert all(e["enquiry_id"] == gmail_id for e in events)
    assert [e["event_id"] for e in events] == sorted((e["event_id"] for e in events), reverse=True)
    assert client.get("/api/enquiries/failed1/activity").json() == []
    assert client.get("/api/enquiries/orphan1/activity").status_code == 404
    assert client.get("/api/enquiries/nothing1/activity").json() == {"error": {"code": "not_found"}}
    assert client.get("/api/enquiries/a-b/activity").status_code == 422


# Serving the built frontend


@pytest.fixture
def frontend(tmp_path: Path) -> Path:
    root = tmp_path / "dist"
    (root / "assets").mkdir(parents=True)
    (root / "index.html").write_text("<!doctype html><title>LeadOps</title>", encoding="utf-8")
    (root / "assets" / "app-1a2b.js").write_text("console.log('app')", encoding="utf-8")
    (root / "assets" / "app-1a2b.css").write_text("body{}", encoding="utf-8")
    (root / "assets" / "font.woff2").write_bytes(b"wOF2")
    (root / "assets" / "notes.py").write_text("secret = 1", encoding="utf-8")
    (tmp_path / "outside.txt").write_text("outside the frontend", encoding="utf-8")
    return root


@pytest.fixture
def web(db_path: Path, frontend: Path) -> Iterator[TestClient]:
    app = create_app(services(db_path), hosts=local_hosts(8000), frontend_dir=frontend)
    with TestClient(app, base_url=BASE, client=PEER, headers=HEADERS) as test_client:
        yield test_client


@pytest.mark.parametrize("path", ["/", "/enquiries", "/enquiries/18c2f0a9b7d3e1f4", "/setup"])
def test_page_routes_serve_the_frontend(web: TestClient, path: str) -> None:
    response = web.get(path)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert "<title>LeadOps</title>" in response.text
    assert response.headers["cache-control"] == "no-store"
    assert "frame-ancestors 'none'" in response.headers["content-security-policy"]


@pytest.mark.parametrize(
    ("path", "media_type"),
    [
        ("/assets/app-1a2b.js", "text/javascript"),
        ("/assets/app-1a2b.css", "text/css"),
        ("/assets/font.woff2", "font/woff2"),
    ],
)
def test_built_files_are_served_with_their_type(
    web: TestClient, path: str, media_type: str
) -> None:
    response = web.get(path)
    assert response.status_code == 200
    assert response.headers["content-type"].startswith(media_type)


@pytest.mark.parametrize(
    "path",
    [
        "/assets/missing.js",
        "/assets/notes.py",
        "/../outside.txt",
        "/assets/..%2F..%2Foutside.txt",
        "/%2e%2e/outside.txt",
        "/assets/..\\..\\outside.txt",
    ],
)
def test_nothing_else_is_served(web: TestClient, path: str) -> None:
    response = web.get(path)
    assert response.status_code == 404
    assert "outside the frontend" not in response.text and "secret" not in response.text


def test_the_api_is_unchanged_next_to_the_frontend(web: TestClient) -> None:
    assert web.get("/api/overview").status_code == 200
    assert web.get("/api/nothing").json() == {"error": {"code": "not_found"}}
    assert web.get("/api").json() == {"error": {"code": "not_found"}}
    assert web.post("/enquiries", json={}).status_code == 405


def test_the_frontend_is_protected_like_the_api(web: TestClient) -> None:
    assert web.get("/", headers={"host": "evil.example:8000"}).status_code == 403
    assert web.get("/", headers={"sec-fetch-site": "cross-site"}).status_code == 403
    assert (
        web.get("/assets/app-1a2b.js", headers={"origin": "http://evil.example"}).status_code == 403
    )


def test_without_a_built_frontend_only_the_api_is_served(db_path: Path, tmp_path: Path) -> None:
    app = create_app(services(db_path), hosts=local_hosts(8000), frontend_dir=tmp_path / "none")
    with TestClient(app, base_url=BASE, client=PEER) as client:
        assert client.get("/").json() == {"error": {"code": "not_found"}}
        assert client.get("/api/overview").status_code == 200


def test_reads_do_housekeeping_without_opening_a_write_session(tmp_path: Path) -> None:
    path = tmp_path / "leadops.db"
    conn = store.connect(path)
    raw = message()
    stored = enquiries.process_and_record(conn, processed(raw=raw), raw, now=NOW).stored
    lead_row = stored.lead_row
    digest = store.get_action(conn, lead_row).payload_hash
    store.grant(
        conn,
        lead_row,
        digest,
        authorizer_id="faisa",
        interface="dashboard",
        now=NOW,
        ttl=timedelta(hours=1),
    )
    other = store.insert_proposal(conn, lead_envelope(enquiry_id="other1"), actor="p", now=NOW)
    store.grant(
        conn,
        other,
        store.get_action(conn, other).payload_hash,
        authorizer_id="faisa",
        interface="dashboard",
        now=NOW,
        ttl=timedelta(hours=24),
    )
    store.claim(conn, other, now=NOW, actor="human:faisa")  # never consumed by a server
    conn.close()
    opened: list[str] = []

    def open_tools() -> Any:
        opened.append("write session")
        raise AssertionError("a read opened a write session")

    clock = Clock(NOW + timedelta(hours=2))
    app = create_app(
        Services(
            db_path=path,
            ttl=timedelta(hours=24),
            open_tools=open_tools,
            inbox=services(path).inbox,
            processor=services(path).processor,
            max_messages=1,
            list_limit=1,
            clock=clock,
        ),
        hosts=local_hosts(8000),
    )
    with TestClient(app, base_url=BASE, client=PEER) as client:
        for path_ in (
            "/api/overview",
            "/api/enquiries",
            f"/api/enquiries/{raw.gmail_id}",
            "/api/actions",
            f"/api/actions/{lead_row}",
        ):
            assert client.get(path_).status_code == 200, path_
        enquiry = client.get(f"/api/enquiries/{raw.gmail_id}").json()

    conn = store.connect(path)
    assert store.get_action(conn, lead_row).status == "expired"
    assert store.get_action(conn, other).status == "approved"  # stale claim voided locally
    conn.close()
    assert enquiry["next_step"] == "approve_again"
    assert opened == []
