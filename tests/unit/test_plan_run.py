"""One explicit request approves and executes one enquiry's plan."""

import json
import sqlite3
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from leadops import enquiries
from leadops.actions import store
from leadops.actions.authorization import Reviewer
from leadops.actions.executor import Report
from leadops.actions.gate import Gate
from leadops.api.app import Services, create_app
from leadops.api.security import REQUEST_HEADER, local_hosts
from leadops.app_service import PLAN_STALE_AFTER, AppService
from leadops.integrations.salesforce_adapter import SalesforceWriteFailed, SalesforceWriteUncertain
from leadops.live import WriteSessionUnavailable
from leadops.mcp_servers import crm_server

from fake_crm import NOW, Clock, FakeSalesforce, GateTools, Searches
from fake_pipeline import GMAIL_ID, message, processed

BASE = "http://127.0.0.1:8000"
PEER = ("127.0.0.1", 50000)
HEADERS = {REQUEST_HEADER: "1"}


@dataclass
class World:
    db_path: Path
    conn: sqlite3.Connection
    clock: Clock = field(default_factory=Clock)
    sf: FakeSalesforce = field(default_factory=FakeSalesforce)
    searches: Searches = field(default_factory=Searches)
    opened: int = 0
    open_error: Exception | None = None

    @asynccontextmanager
    async def open_tools(self) -> AsyncIterator[Any]:
        self.opened += 1
        if self.open_error is not None:
            raise self.open_error
        readonly, consumer = crm_server.open_store(self.db_path)
        try:
            yield GateTools(Gate(readonly, consumer, lambda: self.sf, self.searches, self.clock))
        finally:
            readonly.close()
            consumer.close()

    def app(self) -> Any:
        async def inbox(limit: int) -> list[str]:
            raise AssertionError("no sync here")

        services = Services(
            db_path=self.db_path,
            ttl=timedelta(hours=24),
            open_tools=self.open_tools,
            inbox=inbox,
            processor=lambda: None,  # type: ignore[arg-type,return-value]
            max_messages=1,
            list_limit=1,
            clock=self.clock,
        )
        return create_app(services, hosts=local_hosts(8000))

    def rows(self) -> tuple[int, int]:
        lead, task = (
            row
            for (row,) in self.conn.execute(
                "SELECT row_id FROM actions WHERE kind LIKE 'crm.%' ORDER BY row_id"
            )
        )
        return lead, task

    def status(self, row_id: int) -> str:
        return store.get_action(self.conn, row_id).status

    def grants(self, row_id: int) -> list[tuple[str, str, str]]:
        return self.conn.execute(
            """SELECT decision, authorizer_id, interface FROM authorizations
               WHERE action_row = ? ORDER BY authorization_id""",
            (row_id,),
        ).fetchall()

    def plan(self, *rows: int) -> list[dict[str, Any]]:
        return [
            {"row_id": row, "payload_hash": store.get_action(self.conn, row).payload_hash}
            for row in rows
        ]

    def dump(self) -> list[Any]:
        return [
            self.conn.execute(f"SELECT * FROM {table} ORDER BY 1").fetchall()
            for table in ("actions", "authorizations", "executions", "action_events", "plan_runs")
        ]


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    path = tmp_path / "leadops.db"
    conn = store.connect(path)
    raw = message()
    enquiries.process_and_record(conn, processed(raw=raw), raw, now=NOW)
    yield World(path, conn)
    conn.close()


@pytest.fixture
def client(world: World) -> Iterator[TestClient]:
    with TestClient(world.app(), base_url=BASE, client=PEER, headers=HEADERS) as test_client:
        yield test_client


def run(client: TestClient, world: World, actions: list[dict[str, Any]] | None = None) -> Any:
    body = {
        "reviewer_id": "faisa",
        "actions": actions if actions is not None else world.plan(*world.rows()),
    }
    return client.post(f"/api/enquiries/{GMAIL_ID}/plan/run", json=body)


def test_the_fixture_is_a_lead_and_its_dependent_task(world: World) -> None:
    lead, task = world.rows()
    assert store.get_action(world.conn, lead).kind == "crm.create_lead"
    assert store.get_action(world.conn, task).depends_on == lead
    assert world.status(lead) == world.status(task) == "proposed"


def test_one_request_approves_and_runs_the_plan_in_dependency_order(
    client: TestClient, world: World
) -> None:
    lead, task = world.rows()

    response = run(client, world)

    assert response.status_code == 200
    body = response.json()
    assert body["outcome"] == "completed" and body["not_attempted"] == []
    assert [(r["row_id"], r["status"], r["attempt"]) for r in body["reports"]] == [
        (lead, "succeeded", 1),
        (task, "succeeded", 1),
    ]
    assert [sobject for sobject, _, _ in world.sf.posts] == ["Lead", "Task"]
    for row in (lead, task):
        assert world.status(row) == "succeeded"
        assert world.grants(row) == [("grant", "faisa", "dashboard")]
        actors = [
            a
            for (a,) in world.conn.execute(
                "SELECT actor FROM action_events WHERE action_row = ? ORDER BY event_id", (row,)
            )
        ]
        assert "human:faisa" in actors
    assert world.conn.execute("SELECT status, outcome, reviewer_id FROM plan_runs").fetchall() == [
        ("finished", "completed", "faisa")
    ]
    assert world.opened == 1


@pytest.mark.parametrize(
    "variant",
    ["only_lead", "only_task", "extra_row", "empty", "repeated", "wrong_hash", "short_hash"],
)
def test_a_plan_that_is_not_exactly_what_was_shown_is_refused_with_nothing_recorded(
    client: TestClient, world: World, variant: str
) -> None:
    lead, task = world.rows()
    full = world.plan(lead, task)
    actions = {
        "only_lead": full[:1],
        "only_task": full[1:],
        "extra_row": [*full, {"row_id": 999, "payload_hash": "0" * 64}],
        "empty": [],
        "repeated": [full[0], full[0]],
        "wrong_hash": [full[0], {**full[1], "payload_hash": full[0]["payload_hash"]}],
        "short_hash": [full[0], {**full[1], "payload_hash": full[1]["payload_hash"][:12]}],
    }[variant]
    before = world.dump()

    response = run(client, world, actions)

    assert response.status_code in (409, 422)
    assert world.dump() == before
    assert world.opened == 0 and world.sf.posts == []


def test_a_failed_lead_stops_the_plan_and_the_task_is_never_granted(
    client: TestClient, world: World
) -> None:
    lead, task = world.rows()
    world.sf.create_effects = [SalesforceWriteFailed(400, "REQUIRED_FIELD_MISSING", "missing")]

    body = run(client, world).json()

    assert body["outcome"] == "stopped" and body["not_attempted"] == [task]
    assert world.status(lead) == "failed"
    assert world.status(task) == "proposed" and world.grants(task) == []
    assert [sobject for sobject, _, _ in world.sf.posts] == ["Lead"]
    assert world.conn.execute("SELECT outcome FROM plan_runs").fetchone() == ("stopped",)


def test_an_uncertain_lead_outcome_is_not_retried_and_the_task_waits(
    client: TestClient, world: World
) -> None:
    lead, task = world.rows()
    world.sf.create_effects = [SalesforceWriteUncertain(None, "TIMEOUT", "timed out")]

    body = run(client, world).json()

    assert body["outcome"] == "stopped"
    assert world.status(lead) == "outcome_unknown"
    assert world.status(task) == "proposed" and world.grants(task) == []
    assert len(world.sf.posts) == 1


def test_a_failed_task_after_an_added_lead_is_reported_as_a_partial_outcome(
    client: TestClient, world: World
) -> None:
    lead, task = world.rows()
    world.sf.create_effects = [None, SalesforceWriteUncertain(None, "TIMEOUT", "timed out")]

    body = run(client, world).json()

    assert body["outcome"] == "stopped" and body["not_attempted"] == []
    assert [(r["row_id"], r["status"]) for r in body["reports"]] == [
        (lead, "succeeded"),
        (task, "outcome_unknown"),
    ]
    assert len(world.sf.posts) == 2


def test_no_write_session_means_nothing_is_granted(client: TestClient, world: World) -> None:
    lead, task = world.rows()
    world.open_error = WriteSessionUnavailable("down")

    response = run(client, world)

    assert response.status_code == 503 and response.json()["error"]["code"] == "crm_unavailable"
    assert world.grants(lead) == world.grants(task) == []
    assert world.status(lead) == world.status(task) == "proposed"
    assert world.conn.execute("SELECT status, outcome FROM plan_runs").fetchall() == [
        ("finished", "not_started")
    ]


def test_only_one_plan_run_per_enquiry_at_a_time(client: TestClient, world: World) -> None:
    lead, task = world.rows()
    store.start_plan_run(
        world.conn,
        GMAIL_ID,
        "other",
        [lead, task],
        now=NOW,
    )
    before = world.dump()

    response = run(client, world)

    assert response.status_code == 409 and response.json()["error"]["code"] == "plan_running"
    assert world.dump() == before and world.opened == 0


def test_the_database_allows_one_running_run_per_enquiry_across_connections(world: World) -> None:
    other = store.connect(world.db_path)
    try:
        store.start_plan_run(
            world.conn,
            GMAIL_ID,
            "faisa",
            [1],
            now=NOW,
        )
        with pytest.raises(store.PlanRunActive):
            store.start_plan_run(
                other,
                GMAIL_ID,
                "faisa",
                [1],
                now=NOW,
            )
        store.start_plan_run(
            other,
            "otherenquiry1",
            "faisa",
            [1],
            now=NOW,
        )
    finally:
        other.close()


def test_a_stale_run_is_interrupted_and_its_unclaimed_approval_expired(
    client: TestClient, world: World
) -> None:
    lead, task = world.rows()
    store.start_plan_run(
        world.conn,
        GMAIL_ID,
        "faisa",
        [lead, task],
        now=NOW,
    )
    service = AppService(world.conn, ttl=timedelta(hours=24), clock=world.clock)
    service.approve(lead, world.plan(lead)[0]["payload_hash"], Reviewer("faisa", "dashboard"))
    world.clock.now = NOW + PLAN_STALE_AFTER + timedelta(seconds=1)

    response = run(client, world, world.plan(task))  # the lead is no longer open

    assert world.status(lead) == "expired"
    assert response.status_code == 409
    statuses = [s for (s,) in world.conn.execute("SELECT status FROM plan_runs ORDER BY run_id")]
    assert statuses == ["interrupted"]


def test_a_grant_whose_claim_was_refused_is_withdrawn(
    client: TestClient, world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    lead, task = world.rows()

    async def refused(self: AppService, row_id: int, *args: Any) -> Report:
        return Report(row_id, "approved", "not_claimable")

    monkeypatch.setattr(AppService, "execute", refused)

    body = run(client, world).json()

    assert body["outcome"] == "stopped"
    assert world.status(lead) == "expired"  # its grant can no longer be used
    assert world.status(task) == "proposed" and world.grants(task) == []
    assert world.sf.posts == []


def test_a_completed_plan_cannot_run_again(client: TestClient, world: World) -> None:
    plan = world.plan(*world.rows())
    assert run(client, world, plan).status_code == 200

    again = run(client, world, plan)

    assert again.status_code == 409
    assert len(world.sf.posts) == 2


def test_a_declined_lead_means_the_task_cannot_be_run(client: TestClient, world: World) -> None:
    lead, task = world.rows()
    reject = {"payload_hash": world.plan(lead)[0]["payload_hash"], "reviewer_id": "faisa"}
    assert client.post(f"/api/actions/{lead}/reject", json=reject).status_code == 200

    response = run(client, world, world.plan(task))

    assert response.status_code == 409 and response.json()["error"]["code"] == "plan_not_ready"
    assert world.grants(task) == [] and world.sf.posts == []


def test_a_plan_waits_while_another_action_is_unfinished(client: TestClient, world: World) -> None:
    lead, task = world.rows()
    approve = {"payload_hash": world.plan(lead)[0]["payload_hash"], "reviewer_id": "faisa"}
    assert client.post(f"/api/actions/{lead}/approve", json=approve).status_code == 200

    response = run(client, world, world.plan(task))

    assert response.json()["error"]["code"] == "plan_not_ready"


def test_after_the_lead_was_added_the_task_is_a_plan_of_its_own(
    client: TestClient, world: World
) -> None:
    lead, task = world.rows()
    world.sf.create_effects = [None, SalesforceWriteFailed(400, "REQUIRED_FIELD_MISSING", "x")]
    assert run(client, world).json()["outcome"] == "stopped"
    assert world.status(lead) == "succeeded" and world.status(task) == "failed"
    # A failed task is not open: retrying it is a separate, explicit decision.
    assert run(client, world, world.plan(task)).json()["error"]["code"] == "plan_not_ready"


def test_finished_plan_runs_cannot_be_changed_or_deleted(client: TestClient, world: World) -> None:
    run(client, world)
    with pytest.raises(sqlite3.DatabaseError):
        world.conn.execute("UPDATE plan_runs SET outcome = 'stopped'")
    with pytest.raises(sqlite3.DatabaseError):
        world.conn.execute("DELETE FROM plan_runs")
    rows = json.loads(world.conn.execute("SELECT action_rows FROM plan_runs").fetchone()[0])
    assert rows == list(world.rows())
