"""The web API's reads, decisions and attempts, through the real application service,
store, authorization, executor and CRM server gate, with a fake Salesforce."""

import sqlite3
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import anyio
import httpx
import pytest
from fastapi.testclient import TestClient

from leadops.actions import store
from leadops.actions.gate import Gate
from leadops.api.app import Services, create_app
from leadops.api.security import REQUEST_HEADER, local_hosts
from leadops.integrations.salesforce_adapter import SalesforceWriteUncertain
from leadops.live import WriteSessionUnavailable
from leadops.mcp_servers import crm_server

from action_factories import ENQUIRY_ID, lead_envelope, task_envelope
from fake_crm import NOW, Clock, FakeSalesforce, GateTools, Searches

TTL = timedelta(hours=24)
BASE = "http://127.0.0.1:8000"
PEER = ("127.0.0.1", 50000)
HEADERS = {REQUEST_HEADER: "1"}
EMAIL_SEARCH = ("email", "kari@fjordbakeri.no")


@dataclass
class World:
    db_path: Path
    conn: sqlite3.Connection
    clock: Clock = field(default_factory=Clock)
    sf: FakeSalesforce = field(default_factory=FakeSalesforce)
    searches: Searches = field(default_factory=Searches)
    opened: int = 0
    open_error: Exception | None = None
    tool_calls: list[str] = field(default_factory=list)
    before_call: Any = None

    @asynccontextmanager
    async def open_tools(self) -> AsyncIterator[Any]:
        self.opened += 1
        if self.open_error is not None:
            raise self.open_error
        readonly, consumer = crm_server.open_store(self.db_path)
        try:
            tools = GateTools(Gate(readonly, consumer, lambda: self.sf, self.searches, self.clock))
            tools.calls = self.tool_calls
            world = self

            class Tools:
                async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
                    if world.before_call is not None:
                        await world.before_call()
                    return await tools.call(name, arguments)

            yield Tools()
        finally:
            readonly.close()
            consumer.close()

    def services(self) -> Services:
        async def inbox(limit: int) -> list[str]:
            raise AssertionError("no sync in these tests")

        return Services(
            db_path=self.db_path,
            ttl=TTL,
            open_tools=self.open_tools,
            inbox=inbox,
            processor=lambda: None,  # type: ignore[arg-type,return-value]
            max_messages=1,
            list_limit=1,
            clock=self.clock,
        )

    def app(self) -> Any:
        return create_app(self.services(), hosts=local_hosts(8000))

    def digest(self, row_id: int) -> str:
        return store.get_action(self.conn, row_id).payload_hash

    def status(self, row_id: int) -> str:
        return store.get_action(self.conn, row_id).status

    def dump(self) -> list[str]:
        return list(self.conn.iterdump())


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    path = tmp_path / "leadops.db"
    connection = store.connect(path)
    yield World(path, connection)
    connection.close()


@pytest.fixture
def client(world: World) -> Iterator[TestClient]:
    with TestClient(world.app(), base_url=BASE, client=PEER, headers=HEADERS) as test_client:
        yield test_client


OTHER_ENQUIRY = "18c2f0a9b7d3e1f5"


def proposed(world: World, enquiry_id: str = ENQUIRY_ID, **payload: Any) -> int:
    world.searches.results[EMAIL_SEARCH] = []
    envelope = lead_envelope(enquiry_id=enquiry_id, **payload)
    return store.insert_proposal(world.conn, envelope, actor="p", now=NOW)


def decide(client: TestClient, world: World, verb: str, row_id: int, **body: Any) -> Any:
    payload = {"payload_hash": world.digest(row_id), "reviewer_id": "faisa", **body}
    return client.post(f"/api/actions/{row_id}/{verb}", json=payload)


def approved(client: TestClient, world: World) -> int:
    row_id = proposed(world)
    assert decide(client, world, "approve", row_id).status_code == 200
    return row_id


def error(response: Any) -> dict[str, Any]:
    return response.json()["error"]


def tamper(db_path: Path) -> None:
    raw = sqlite3.connect(db_path)
    raw.execute("DROP TRIGGER actions_immutable")
    raw.execute("UPDATE actions SET canonical_payload = replace(canonical_payload, 'Kari', 'Kira')")
    raw.commit()
    raw.close()


def bad_hashes(digest: str, other: str) -> list[str]:
    return [
        digest[:12],
        digest[:63],
        digest.upper(),
        f" {digest}",
        f"{digest}\n",
        "",
        "0" * 64,
        other,
        digest[:-1] + ("0" if digest[-1] != "0" else "1"),
    ]


# Reads


def test_overview_counts_actions_and_reads_state_brought_up_to_date(
    client: TestClient, world: World
) -> None:
    first = approved(client, world)
    proposed(world, OTHER_ENQUIRY)
    world.clock.now = NOW + TTL  # the approval has expired

    body = client.get("/api/overview").json()

    assert {item["status"]: item["count"] for item in body["actions_by_status"]} == {
        "expired": 1,
        "proposed": 1,
    }
    assert world.status(first) == "expired"
    assert body["latest_sync"] is None and body["sync_running"] is False
    assert body["enquiries_processed"] == 0


def test_actions_list_hides_closed_actions_unless_asked(client: TestClient, world: World) -> None:
    open_row = proposed(world)
    closed = proposed(world, OTHER_ENQUIRY)
    decide(client, world, "reject", closed)

    listed = [row["row_id"] for row in client.get("/api/actions").json()]
    everything = client.get("/api/actions", params={"include_closed": "true"}).json()

    assert listed == [open_row]
    assert [row["row_id"] for row in everything] == [open_row, closed]
    assert everything[0]["payload_hash"] == world.digest(open_row)


def test_action_detail_shows_the_exact_fields_full_hash_evidence_and_history(
    client: TestClient, world: World
) -> None:
    row_id = proposed(world)

    body = client.get(f"/api/actions/{row_id}").json()

    assert body["payload_hash"] == world.digest(row_id) and len(body["payload_hash"]) == 64
    assert body["sobject"] == "Lead" and body["key_field"] == "LeadOps_Key__c"
    fields = {item["name"]: item["value"] for item in body["fields"]}
    assert fields["Email"] == "kari@fjordbakeri.no" and fields["Company"] == "Fjord Bakeri"
    assert body["duplicate_status"] == "no_match"
    assert body["searches"] == [{"criterion": "email", "value": "kari@fjordbakeri.no"}]
    assert body["allow_duplicate_save"] is False
    assert body["grant"] is None
    assert [event["to_status"] for event in body["history"]] == ["proposed"]


def test_task_detail_names_the_lead_it_waits_for(client: TestClient, world: World) -> None:
    lead = proposed(world)
    lead_action = store.get_action(world.conn, lead)
    task = store.insert_proposal(world.conn, task_envelope(), actor="p", now=NOW, depends_on=lead)

    body = client.get(f"/api/actions/{task}").json()

    assert body["sobject"] == "Task"
    assert body["who"] == {
        "record_id": None,
        "lead_key": lead_action.idempotency_key,
        "lead_action_row": lead,
    }
    assert body["dependency"]["row_id"] == lead


def test_activity_lists_status_changes_newest_first(client: TestClient, world: World) -> None:
    row_id = approved(client, world)

    events = client.get("/api/activity").json()["events"]

    assert [(e["row_id"], e["to_status"]) for e in events] == [
        (row_id, "approved"),
        (row_id, "proposed"),
    ]
    assert "faisa" in events[0]["actor"]


def test_unknown_items_are_not_found(client: TestClient, world: World) -> None:
    assert error(client.get("/api/actions/99")) == {"code": "not_found", "row_id": 99}
    assert error(client.get("/api/enquiries/abc123")) == {"code": "not_found"}
    assert error(client.get("/api/sync/runs/5")) == {"code": "not_found"}
    assert client.get("/api/nothing").status_code == 404
    assert client.get("/docs").status_code == 404


def test_invalid_parameters_are_refused_without_echoing_them(client: TestClient) -> None:
    for path in ("/api/actions/0", "/api/actions/abc", "/api/enquiries/a%27b", "/api/activity"):
        response = client.get(path, params={"limit": "9999"} if "activity" in path else None)
        assert response.status_code == 422, path
        assert error(response)["code"] == "invalid_request"
        assert "9999" not in response.text and "a'b" not in response.text


# Decisions


def test_approval_binds_the_full_hash_records_the_dashboard_and_executes_nothing(
    client: TestClient, world: World
) -> None:
    row_id = proposed(world)

    response = decide(client, world, "approve", row_id)

    assert response.status_code == 200
    grant = response.json()["grant"]
    assert (grant["authorizer_id"], grant["interface"]) == ("faisa", "dashboard")
    assert response.json()["status"] == world.status(row_id) == "approved"
    assert world.opened == 0 and world.sf.posts == []
    assert world.conn.execute("SELECT count(*) FROM executions").fetchone()[0] == 0


def test_reject_and_revoke_record_the_person(client: TestClient, world: World) -> None:
    rejected = proposed(world, OTHER_ENQUIRY)
    revoked = approved(client, world)

    assert decide(client, world, "reject", rejected).json() == {
        "row_id": rejected,
        "status": "rejected",
    }
    assert decide(client, world, "revoke", revoked).json()["status"] == "rejected"
    actors = {
        row: world.conn.execute(
            "SELECT actor FROM action_events WHERE action_row = ? ORDER BY event_id DESC",
            (row,),
        ).fetchone()[0]
        for row in (rejected, revoked)
    }
    assert all("faisa" in actor for actor in actors.values())


@pytest.mark.parametrize("verb", ["approve", "reject", "revoke", "execute", "reconcile", "retry"])
def test_every_hash_but_the_exact_stored_one_is_refused_with_nothing_recorded(
    client: TestClient, world: World, verb: str
) -> None:
    row_id = proposed(world)
    other = proposed(world, OTHER_ENQUIRY)
    if verb in ("execute", "revoke", "retry", "reconcile"):
        decide(client, world, "approve", row_id)
    before = world.dump()

    for digest in bad_hashes(world.digest(row_id), world.digest(other)):
        body: dict[str, Any] = {"payload_hash": digest}
        if verb != "reconcile":
            body["reviewer_id"] = "faisa"
        response = client.post(f"/api/actions/{row_id}/{verb}", json=body)
        assert response.status_code in (409, 422), digest
        code = error(response)["code"]
        assert code in ("hash_mismatch", "invalid_request"), digest

    assert world.dump() == before
    assert world.opened == 0 and world.sf.posts == []


def test_requests_with_extra_fields_or_wrong_types_are_refused(
    client: TestClient, world: World
) -> None:
    row_id = proposed(world)
    digest = world.digest(row_id)
    before = world.dump()

    for body in (
        {"payload_hash": digest, "reviewer_id": "faisa", "row_ids": [row_id]},
        {"payload_hash": digest, "reviewer_id": "faisa", "execute": True},
        {"payload_hash": digest},
        {"payload_hash": digest, "reviewer_id": 7},
        [{"payload_hash": digest, "reviewer_id": "faisa"}],
        {"payload_hash": [digest], "reviewer_id": "faisa"},
    ):
        response = client.post(f"/api/actions/{row_id}/approve", json=body)
        assert response.status_code == 422, body
        assert digest not in response.text

    response = client.post(
        f"/api/actions/{row_id}/approve",
        content=b"{not json",
        headers={"content-type": "application/json"},
    )
    assert response.status_code == 422
    for reviewer in ("", "fa isa", "x" * 65, "faisa;drop"):
        response = decide(client, world, "approve", row_id, reviewer_id=reviewer)
        assert response.status_code == 422 and reviewer not in error(response).values()
    assert world.dump() == before


def test_metrics_report_both_windows_and_change_nothing(client: TestClient, world: World) -> None:
    proposed(world)
    before = world.dump()

    response = client.get("/api/metrics")

    assert response.status_code == 200
    body = response.json()
    assert set(body) == {"generated_at", "price_basis", "all_time", "last_30_days"}
    assert "checked" in body["price_basis"]
    for window in (body["all_time"], body["last_30_days"]):
        assert set(window) == {
            "since", "processed", "retrying", "given_up", "latency", "cost", "actions",
            "extraction_blocked", "ai_drafts_blocked",
        }  # fmt: skip
        assert [item["kind"] for item in window["actions"]] == [
            "crm.create_lead",
            "crm.create_followup_task",
            "mail.create_reply_draft",
        ]
        assert window["cost"]["estimated_cost_usd"] is None  # nothing measured yet
    assert body["all_time"]["since"] is None
    lead = body["all_time"]["actions"][0]
    assert (lead["pending"], lead["succeeded"]) == (1, 0)
    assert world.dump() == before


def test_only_actions_plans_replies_and_sync_change_state(world: World) -> None:
    routes = {
        (method, route.path)
        for route in world.app().routes
        for method in getattr(route, "methods", ()) or ()
        if route.path.startswith("/api")
    }
    changing = sorted(path for method, path in routes if method not in ("GET", "HEAD"))
    assert changing == [
        "/api/actions/{row_id}/approve",
        "/api/actions/{row_id}/execute",
        "/api/actions/{row_id}/reconcile",
        "/api/actions/{row_id}/reject",
        "/api/actions/{row_id}/retry",
        "/api/actions/{row_id}/revoke",
        "/api/enquiries/{gmail_id}/plan/run",
        "/api/enquiries/{gmail_id}/reply/compose",
        "/api/enquiries/{gmail_id}/reply/revise",
        "/api/enquiries/{gmail_id}/reply/save",
        "/api/sync",
    ]


def test_a_superseded_version_and_its_hash_are_refused(client: TestClient, world: World) -> None:
    old = proposed(world)
    old_hash = world.digest(old)
    new = store.supersede(
        world.conn,
        old,
        lead_envelope(
            action_id=UUID(store.get_action(world.conn, old).action_id),
            version=2,
            company="Fjord AS",
        ),
        actor="p",
        now=NOW,
    )
    before = world.dump()

    stale = client.post(
        f"/api/actions/{old}/approve", json={"payload_hash": old_hash, "reviewer_id": "faisa"}
    )
    old_hash_on_new = client.post(
        f"/api/actions/{new}/approve", json={"payload_hash": old_hash, "reviewer_id": "faisa"}
    )

    assert stale.status_code == 409 and error(stale)["code"] == "wrong_status"
    assert old_hash_on_new.status_code == 409 and error(old_hash_on_new)["code"] == "hash_mismatch"
    assert world.dump() == before


def test_an_action_failing_its_integrity_check_is_neither_shown_nor_used(
    client: TestClient, world: World
) -> None:
    row_id = approved(client, world)
    digest = world.digest(row_id)
    tamper(world.db_path)
    body = {"payload_hash": digest, "reviewer_id": "faisa"}

    responses = [
        client.get(f"/api/actions/{row_id}"),
        client.post(f"/api/actions/{row_id}/revoke", json=body),
        client.post(f"/api/actions/{row_id}/execute", json=body),
        client.post(f"/api/actions/{row_id}/retry", json=body),
    ]

    for response in responses:
        assert response.status_code == 409
        assert error(response) == {"code": "integrity_failure", "row_id": row_id}
        assert "Kira" not in response.text
    assert world.opened == 0 and world.sf.posts == []


# Attempts


def test_execution_is_its_own_request_after_approval(client: TestClient, world: World) -> None:
    row_id = approved(client, world)
    assert world.sf.posts == []

    response = decide(client, world, "execute", row_id)

    assert response.status_code == 200
    report = response.json()
    assert report["status"] == "succeeded" and report["record_id"].startswith("00Q")
    assert report["attempt"] == 1
    assert len(world.sf.posts) == 1 and world.opened == 1
    claimed_by = world.conn.execute(
        "SELECT actor FROM action_events WHERE to_status = 'executing'"
    ).fetchone()[0]
    assert "faisa" in claimed_by


def test_an_unapproved_action_is_refused_before_anything_is_sent(
    client: TestClient, world: World
) -> None:
    row_id = proposed(world)

    response = decide(client, world, "execute", row_id)

    assert response.status_code == 409
    assert error(response) == {"code": "not_claimable", "row_id": row_id, "status": "proposed"}
    assert world.sf.posts == [] and world.status(row_id) == "proposed"


def test_executing_twice_writes_once(client: TestClient, world: World) -> None:
    row_id = approved(client, world)

    first = decide(client, world, "execute", row_id)
    second = decide(client, world, "execute", row_id)

    assert first.status_code == 200
    assert second.status_code == 409 and error(second)["status"] == "succeeded"
    assert len(world.sf.posts) == 1


def test_concurrent_execute_requests_write_once(world: World) -> None:
    row_id = proposed(world)
    world.conn.execute("SELECT 1")
    store.grant(
        world.conn,
        row_id,
        world.digest(row_id),
        authorizer_id="faisa",
        interface="dashboard",
        now=NOW,
        ttl=TTL,
    )

    async def slow() -> None:
        await anyio.sleep(0.05)

    world.before_call = slow
    body = {"payload_hash": world.digest(row_id), "reviewer_id": "faisa"}

    async def run() -> list[int]:
        transport = httpx.ASGITransport(app=world.app(), client=PEER)
        async with httpx.AsyncClient(transport=transport, base_url=BASE, headers=HEADERS) as http:
            statuses: list[int] = []

            async def one() -> None:
                response = await http.post(f"/api/actions/{row_id}/execute", json=body)
                statuses.append(response.status_code)

            async with anyio.create_task_group() as group:
                for _ in range(5):
                    group.start_soon(one)
            return sorted(statuses)

    assert anyio.run(run) == [200, 409, 409, 409, 409]
    assert len(world.sf.posts) == 1
    assert world.status(row_id) == "succeeded"


def test_a_server_refusal_is_reported_as_the_attempts_outcome(
    client: TestClient, world: World
) -> None:
    row_id = approved(client, world)
    world.sf.unique["Lead"] = False

    response = decide(client, world, "execute", row_id)

    assert response.status_code == 200
    assert response.json()["code"] == "key_field_not_unique"
    assert response.json()["status"] == "approved"
    assert world.sf.posts == []


def test_an_uncertain_outcome_must_be_reconciled_before_a_retry(
    client: TestClient, world: World
) -> None:
    row_id = approved(client, world)
    world.sf.create_effects.append(SalesforceWriteUncertain(None, "TIMEOUT", "timed out"))

    first = decide(client, world, "execute", row_id)
    early_retry = decide(client, world, "retry", row_id)
    reconciled = client.post(
        f"/api/actions/{row_id}/reconcile", json={"payload_hash": world.digest(row_id)}
    )
    retried = decide(client, world, "retry", row_id)

    assert first.json()["status"] == "outcome_unknown"
    assert early_retry.status_code == 409
    assert error(early_retry) == {
        "code": "reconcile_first",
        "row_id": row_id,
        "status": "outcome_unknown",
        "error_code": first.json()["code"],
    }
    assert reconciled.json()["status"] == "retry_allowed"
    assert retried.status_code == 200
    assert retried.json() == {
        "allowed_now": False,
        "report": {
            "row_id": row_id,
            "status": "succeeded",
            "code": None,
            "record_id": retried.json()["report"]["record_id"],
            "attempt": 2,
        },
    }
    assert len(world.sf.posts) == 2


def test_reconcile_and_retry_are_refused_where_they_do_not_apply(
    client: TestClient, world: World
) -> None:
    row_id = approved(client, world)
    decide(client, world, "execute", row_id)

    reconcile = client.post(
        f"/api/actions/{row_id}/reconcile", json={"payload_hash": world.digest(row_id)}
    )
    retry = decide(client, world, "retry", row_id)

    assert error(reconcile)["code"] == "not_reconcilable"
    assert error(retry) == {"code": "not_retryable", "row_id": row_id, "status": "succeeded"}
    assert len(world.sf.posts) == 1


def test_an_expired_approval_cannot_execute(client: TestClient, world: World) -> None:
    row_id = approved(client, world)
    world.clock.now = NOW + TTL

    response = decide(client, world, "execute", row_id)

    assert error(response) == {"code": "not_claimable", "row_id": row_id, "status": "expired"}
    assert world.sf.posts == []


def test_a_crm_server_that_cannot_start_leaves_the_action_unclaimed(
    client: TestClient, world: World
) -> None:
    row_id = approved(client, world)
    world.open_error = WriteSessionUnavailable("no server")

    response = decide(client, world, "execute", row_id)

    assert response.status_code == 503 and error(response) == {"code": "crm_unavailable"}
    action = store.get_action(world.conn, row_id)
    assert (action.status, action.attempts) == ("approved", 0)


def test_unexpected_errors_reveal_nothing(world: World) -> None:
    row_id = proposed(world)
    world.conn.execute("SELECT 1")
    store.grant(
        world.conn,
        row_id,
        world.digest(row_id),
        authorizer_id="faisa",
        interface="dashboard",
        now=NOW,
        ttl=TTL,
    )
    world.open_error = RuntimeError("secret detail kari@fjordbakeri.no")
    body = {"payload_hash": world.digest(row_id), "reviewer_id": "faisa"}

    with TestClient(
        world.app(), base_url=BASE, client=PEER, headers=HEADERS, raise_server_exceptions=False
    ) as client:
        response = client.post(f"/api/actions/{row_id}/execute", json=body)

    assert response.status_code == 500
    assert response.json() == {"error": {"code": "internal_error"}}
    assert world.status(row_id) == "approved"


def test_an_attempt_finishes_and_is_settled_when_the_client_goes_away(world: World) -> None:
    row_id = proposed(world)
    store.grant(
        world.conn,
        row_id,
        world.digest(row_id),
        authorizer_id="faisa",
        interface="dashboard",
        now=NOW,
        ttl=TTL,
    )
    in_call = anyio.Event()
    release = anyio.Event()

    async def wait_for_release() -> None:
        in_call.set()
        await release.wait()

    world.before_call = wait_for_release
    body = {"payload_hash": world.digest(row_id), "reviewer_id": "faisa"}
    outcome: dict[str, Any] = {}

    async def run() -> None:
        transport = httpx.ASGITransport(app=world.app(), client=PEER)
        async with httpx.AsyncClient(transport=transport, base_url=BASE, headers=HEADERS) as http:
            async with anyio.create_task_group() as group:

                async def request() -> None:
                    with anyio.CancelScope() as scope:
                        outcome["scope"] = scope
                        await http.post(f"/api/actions/{row_id}/execute", json=body)
                        outcome["answered"] = True

                group.start_soon(request)
                await in_call.wait()
                outcome["scope"].cancel()  # the browser disconnected mid-attempt
                await anyio.sleep(0.05)
                outcome["status_while_cancelled"] = world.status(row_id)
                release.set()

    anyio.run(run)

    assert outcome["status_while_cancelled"] == "executing"
    assert "answered" not in outcome
    assert world.status(row_id) == "succeeded"
    assert len(world.sf.posts) == 1
