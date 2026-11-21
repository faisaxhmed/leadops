"""Sync now through the web API: a background run in the application, one at a time,
records enquiries and proposed actions only, and leaves the API responsive."""

import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from leadops.actions import store
from leadops.api.app import Services, create_app
from leadops.api.security import REQUEST_HEADER, local_hosts
from leadops.integrations.gmail_adapter import RawEmail
from leadops.pipeline import EnquiryResult, process_enquiry

from fake_crm import Clock
from fake_pipeline import PROFILE, FakeCrm, FakeDrafting, FakeExtraction, message

BASE = "http://127.0.0.1:8000"
PEER = ("127.0.0.1", 50000)
HEADERS = {REQUEST_HEADER: "1"}


@dataclass
class Mailbox:
    ids: list[str] = field(default_factory=list)
    gate: threading.Event | None = None
    entered: threading.Event = field(default_factory=threading.Event)
    processed: list[str] = field(default_factory=list)
    threads: set[int] = field(default_factory=set)
    built: int = 0
    tools_opened: int = 0
    build_error: Exception | None = None

    async def inbox(self, limit: int) -> list[str]:
        return list(self.ids)[:limit]

    def processor(self) -> Any:
        self.built += 1
        if self.build_error is not None:
            raise self.build_error
        return self.process

    async def process(self, gmail_id: str) -> tuple[EnquiryResult, RawEmail]:
        self.threads.add(threading.get_ident())
        self.entered.set()
        if self.gate is not None:
            self.gate.wait(10)  # a blocking Claude call holds the worker thread like this
        self.processed.append(gmail_id)
        raw = message().model_copy(update={"gmail_id": gmail_id, "subject": f"Quote {gmail_id}"})
        result = await process_enquiry(
            raw,
            extraction_model=FakeExtraction(),
            drafting_model=FakeDrafting(),
            profile=PROFILE,
            crm_session=FakeCrm(),
        )
        return result, raw

    def open_tools(self) -> Any:
        self.tools_opened += 1
        raise AssertionError("sync must never open a write session")


@pytest.fixture
def mailbox() -> Mailbox:
    return Mailbox(ids=["m1", "m2", "m3"])


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "leadops.db"


def app_for(db_path: Path, mailbox: Mailbox, max_messages: int = 2) -> Any:
    store.connect(db_path).close()
    services = Services(
        db_path=db_path,
        ttl=timedelta(hours=24),
        open_tools=mailbox.open_tools,
        inbox=mailbox.inbox,
        processor=mailbox.processor,
        max_messages=max_messages,
        list_limit=10,
        clock=Clock(),
    )
    return create_app(services, hosts=local_hosts(8000))


@pytest.fixture
def client(db_path: Path, mailbox: Mailbox) -> Iterator[TestClient]:
    with TestClient(
        app_for(db_path, mailbox), base_url=BASE, client=PEER, headers=HEADERS
    ) as test_client:
        yield test_client


def start(client: TestClient, requested_by: str = "faisa") -> Any:
    return client.post("/api/sync", json={"requested_by": requested_by})


def finished(client: TestClient, run_id: int) -> dict[str, Any]:
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        run = client.get(f"/api/sync/runs/{run_id}").json()
        if run["status"] != "running":
            return run
        time.sleep(0.02)
    raise AssertionError("the sync run did not finish")


def test_sync_now_runs_in_the_background_and_records_enquiries_and_proposals(
    client: TestClient, mailbox: Mailbox, db_path: Path
) -> None:
    response = start(client)

    assert response.status_code == 202
    assert response.json()["status"] == "running"
    run = finished(client, response.json()["run_id"])
    assert (run["status"], run["listed"], run["processed"], run["deferred"]) == (
        "completed",
        3,
        2,
        1,
    )
    assert run["requested_by"] == "faisa"
    enquiries = client.get("/api/enquiries").json()
    assert sorted(e["gmail_id"] for e in enquiries) == ["m1", "m2"]
    assert all(e["processing_status"] == "processed" for e in enquiries)
    actions = [a for e in enquiries for a in e["actions"]]
    assert actions and {a["status"] for a in actions} == {"proposed"}
    assert client.get("/api/enquiries/m1").json()["subject"] == "Quote m1"
    assert mailbox.tools_opened == 0
    conn = store.connect(db_path)
    assert conn.execute("SELECT count(*) FROM authorizations").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM executions").fetchone()[0] == 0
    conn.close()


def test_the_next_sync_skips_what_was_processed(client: TestClient, mailbox: Mailbox) -> None:
    finished(client, start(client).json()["run_id"])
    second = finished(client, start(client).json()["run_id"])

    assert (second["skipped"], second["processed"], second["deferred"]) == (2, 1, 0)
    assert mailbox.processed == ["m1", "m2", "m3"]
    overview = client.get("/api/overview").json()
    assert overview["enquiries_processed"] == 3
    assert overview["latest_sync"]["run_id"] == second["run_id"]


def test_only_one_sync_runs_at_a_time(client: TestClient, mailbox: Mailbox) -> None:
    mailbox.gate = threading.Event()
    first = start(client).json()
    assert mailbox.entered.wait(5)

    second = start(client)

    assert (second.status_code, second.json()) == (409, {"error": {"code": "sync_running"}})
    assert client.get("/api/overview").json()["sync_running"] is True
    mailbox.gate.set()
    assert finished(client, first["run_id"])["status"] == "completed"
    assert len(client.get("/api/sync/runs").json()) == 1


def test_the_api_stays_responsive_while_a_message_is_processed(
    client: TestClient, mailbox: Mailbox
) -> None:
    mailbox.gate = threading.Event()
    run_id = start(client).json()["run_id"]
    assert mailbox.entered.wait(5)

    started = time.monotonic()
    for _ in range(5):
        assert client.get("/api/overview").status_code == 200
        assert client.get("/api/actions").status_code == 200
    took = time.monotonic() - started

    mailbox.gate.set()
    finished(client, run_id)
    assert took < 2
    assert threading.get_ident() not in mailbox.threads


def test_a_sync_that_cannot_be_configured_records_nothing(
    client: TestClient, mailbox: Mailbox
) -> None:
    mailbox.build_error = ValueError("ANTHROPIC_API_KEY is missing: sk-secret")

    response = start(client)

    assert response.status_code == 503
    assert response.json() == {"error": {"code": "sync_not_configured"}}
    assert client.get("/api/sync/runs").json() == []
    assert mailbox.processed == []


@pytest.mark.parametrize("requested_by", ["", "two words", "x" * 65])
def test_the_requester_must_be_a_valid_reviewer_id(
    client: TestClient, mailbox: Mailbox, requested_by: str
) -> None:
    response = start(client, requested_by)

    assert response.status_code == 422
    assert client.get("/api/sync/runs").json() == []
    assert mailbox.built == 0


def test_shutting_down_interrupts_a_running_sync_after_its_current_message(
    db_path: Path, mailbox: Mailbox
) -> None:
    mailbox.gate = threading.Event()
    with TestClient(
        app_for(db_path, mailbox), base_url=BASE, client=PEER, headers=HEADERS
    ) as client:
        run_id = start(client).json()["run_id"]
        assert mailbox.entered.wait(5)
        threading.Timer(0.3, mailbox.gate.set).start()
    # Leaving the client shuts the application down.

    with TestClient(
        app_for(db_path, mailbox), base_url=BASE, client=PEER, headers=HEADERS
    ) as client:
        run = client.get(f"/api/sync/runs/{run_id}").json()
        assert (run["status"], run["error_code"], run["processed"]) == (
            "interrupted",
            "interrupted",
            1,
        )
        assert mailbox.processed == ["m1"]
        assert start(client).status_code == 202
