"""Decisions, execution, reconciliation and retry through the application service, with
the real store, authorization, executor and CRM server gate, and a fake Salesforce."""

import sqlite3
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

import anyio
import pytest

from leadops.actions import store
from leadops.actions.authorization import Reviewer
from leadops.actions.gate import Gate
from leadops.app_service import AppService, ServiceError
from leadops.integrations.salesforce_adapter import SalesforceWriteFailed, SalesforceWriteUncertain
from leadops.mcp_servers import crm_server

from action_factories import lead_envelope, task_envelope
from fake_crm import NOW, Clock, FakeSalesforce, GateTools, Searches

TTL = timedelta(hours=24)
FAISA = Reviewer("faisa", "dashboard")
OPS = Reviewer("ops.reviewer", "dashboard")
EMAIL_SEARCH = ("email", "kari@fjordbakeri.no")


@dataclass
class World:
    db_path: Path
    conn: sqlite3.Connection
    clock: Clock = field(default_factory=Clock)
    sf: FakeSalesforce = field(default_factory=FakeSalesforce)
    searches: Searches = field(default_factory=Searches)
    opened: int = 0
    tool_calls: list[str] = field(default_factory=list)

    @property
    def app(self) -> AppService:
        return AppService(self.conn, ttl=TTL, clock=self.clock)

    @asynccontextmanager
    async def open_tools(self) -> AsyncIterator[Any]:
        self.opened += 1
        readonly, consumer = crm_server.open_store(self.db_path)
        try:
            tools = GateTools(Gate(readonly, consumer, lambda: self.sf, self.searches, self.clock))
            tools.calls = self.tool_calls
            yield tools
        finally:
            readonly.close()
            consumer.close()

    def digest(self, row_id: int) -> str:
        return store.get_action(self.conn, row_id).payload_hash

    def status(self, row_id: int) -> str:
        return store.get_action(self.conn, row_id).status

    def count(self, table: str) -> int:
        return self.conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]

    def execute(self, row_id: int, reviewer: Reviewer = FAISA, digest: str | None = None) -> Any:
        digest = self.digest(row_id) if digest is None else digest
        return anyio.run(self.app.execute, row_id, digest, reviewer, self.open_tools)

    def reconcile(self, row_id: int, digest: str | None = None) -> Any:
        digest = self.digest(row_id) if digest is None else digest
        return anyio.run(self.app.reconcile, row_id, digest, self.open_tools)

    def retry(self, row_id: int, reviewer: Reviewer = FAISA, digest: str | None = None) -> Any:
        digest = self.digest(row_id) if digest is None else digest
        return anyio.run(self.app.retry, row_id, digest, reviewer, self.open_tools)

    def approve(self, row_id: int) -> None:
        self.app.approve(row_id, self.digest(row_id), FAISA)


@pytest.fixture
def world(tmp_path: Path) -> Iterator[World]:
    path = tmp_path / "leadops.db"
    connection = store.connect(path)
    yield World(path, connection)
    connection.close()


def proposed(world: World, **payload: Any) -> int:
    return store.insert_proposal(world.conn, lead_envelope(**payload), actor="p", now=NOW)


def approved(world: World) -> int:
    row_id = proposed(world)
    world.approve(row_id)
    return row_id


def tamper(db_path: Path) -> None:
    raw = sqlite3.connect(db_path)
    raw.execute("DROP TRIGGER actions_immutable")
    raw.execute("UPDATE actions SET canonical_payload = replace(canonical_payload, 'Kari', 'Kira')")
    raw.commit()
    raw.close()


def refused(call: Any, *args: Any) -> ServiceError:
    with pytest.raises(ServiceError) as raised:
        call(*args)
    return raised.value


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


# Decisions


def test_approval_binds_the_full_hash_and_records_the_interface(world: World) -> None:
    row_id = proposed(world)
    grant = world.app.approve(row_id, world.digest(row_id), FAISA)
    assert (grant.authorizer_id, grant.interface, grant.authorizer_type) == (
        "faisa",
        "dashboard",
        "human",
    )
    assert grant.expires_at == store.timestamp(NOW + TTL)
    assert world.status(row_id) == "approved"
    stored = world.conn.execute(
        "SELECT payload_hash, interface FROM authorizations WHERE action_row = ?", (row_id,)
    ).fetchall()
    assert stored == [(world.digest(row_id), "dashboard")]
    assert world.opened == 0 and world.sf.posts == []


@pytest.mark.parametrize("operation", ["approve", "reject", "revoke"])
def test_a_decision_with_anything_but_the_exact_hash_is_refused(
    world: World, operation: str
) -> None:
    row_id = proposed(world)
    other = proposed(world, enquiry_id="other")
    if operation == "revoke":
        world.approve(row_id)
    before = (world.count("authorizations"), world.count("action_events"), world.status(row_id))
    for presented in bad_hashes(world.digest(row_id), world.digest(other)):
        error = refused(getattr(world.app, operation), row_id, presented, FAISA)
        assert (error.code, error.row_id) == ("hash_mismatch", row_id)
    after = (world.count("authorizations"), world.count("action_events"), world.status(row_id))
    assert after == before


def test_a_superseded_version_cannot_be_decided_and_its_hash_does_not_approve_the_new_one(
    world: World,
) -> None:
    first = lead_envelope()
    old = store.insert_proposal(world.conn, first, actor="p", now=NOW)
    old_hash = world.digest(old)
    second = type(first).model_validate(
        {
            **first.model_dump(),
            "version": 2,
            "payload": {**first.payload.model_dump(), "company": "Fjord Bakeri AS"},
        }
    )
    new = store.supersede(world.conn, old, second, actor="p", now=NOW)
    assert refused(world.app.approve, old, old_hash, FAISA).code == "wrong_status"
    assert refused(world.app.approve, new, old_hash, FAISA).code == "hash_mismatch"
    assert world.count("authorizations") == 0
    world.app.approve(new, world.digest(new), FAISA)
    assert world.status(new) == "approved"


@pytest.mark.parametrize(
    ("setup", "operation", "code"),
    [
        ("approved", "approve", "wrong_status"),
        ("approved", "reject", "wrong_status"),
        ("proposed", "revoke", "wrong_status"),
        ("rejected", "approve", "wrong_status"),
        ("rejected", "revoke", "wrong_status"),
        ("succeeded", "approve", "wrong_status"),
        ("succeeded", "reject", "wrong_status"),
        ("succeeded", "revoke", "wrong_status"),
    ],
)
def test_decisions_in_the_wrong_status_change_nothing(
    world: World, setup: str, operation: str, code: str
) -> None:
    row_id = proposed(world)
    if setup in ("approved", "succeeded"):
        world.approve(row_id)
    if setup == "rejected":
        world.app.reject(row_id, world.digest(row_id), FAISA)
    if setup == "succeeded":
        assert world.execute(row_id).status == "succeeded"
    before = (world.count("authorizations"), world.count("action_events"), world.status(row_id))
    error = refused(getattr(world.app, operation), row_id, world.digest(row_id), FAISA)
    assert error.code == code
    assert (
        world.count("authorizations"),
        world.count("action_events"),
        world.status(row_id),
    ) == before


def test_reject_and_revoke_record_the_person(world: World) -> None:
    rejected = proposed(world)
    world.app.reject(rejected, world.digest(rejected), OPS)
    revoked = proposed(world, enquiry_id="second")
    world.approve(revoked)
    world.app.revoke(revoked, world.digest(revoked), OPS)
    assert world.status(rejected) == "rejected" and world.status(revoked) == "rejected"
    decisions = world.conn.execute(
        "SELECT action_row, decision, authorizer_id FROM authorizations ORDER BY authorization_id"
    ).fetchall()
    assert decisions == [
        (rejected, "deny", "ops.reviewer"),
        (revoked, "grant", "faisa"),
        (revoked, "revoke", "ops.reviewer"),
    ]


@pytest.mark.parametrize("operation", ["approve", "reject", "revoke"])
def test_decisions_on_unknown_or_tampered_actions_are_refused(world: World, operation: str) -> None:
    assert refused(getattr(world.app, operation), 42, "0" * 64, FAISA).code == "not_found"
    row_id = proposed(world)
    digest = world.digest(row_id)
    tamper(world.db_path)
    error = refused(getattr(world.app, operation), row_id, digest, FAISA)
    assert error.code == "integrity_failure"
    assert world.count("authorizations") == 0


# Execution


def test_execute_runs_one_attempt_through_the_gate(world: World) -> None:
    row_id = approved(world)
    report = world.execute(row_id)
    assert (report.status, report.attempt) == ("succeeded", 1)
    assert report.record_id and report.record_id.startswith("00Q")
    assert world.status(row_id) == "succeeded"
    assert world.opened == 1 and world.tool_calls == ["create_lead"]
    assert len(world.sf.posts) == 1
    events = world.conn.execute(
        "SELECT to_status, actor FROM action_events WHERE action_row = ? ORDER BY event_id",
        (row_id,),
    ).fetchall()
    assert ("executing", "human:faisa") in events


def test_execute_with_a_stale_or_wrong_hash_opens_nothing_and_claims_nothing(
    world: World,
) -> None:
    row_id = approved(world)
    other = proposed(world, enquiry_id="other")
    for presented in bad_hashes(world.digest(row_id), world.digest(other)):
        with pytest.raises(ServiceError) as raised:
            world.execute(row_id, digest=presented)
        assert raised.value.code == "hash_mismatch"
    assert world.opened == 0
    assert world.count("executions") == 0 and world.sf.posts == []
    assert world.status(row_id) == "approved"


def test_execute_of_an_unknown_or_tampered_action_opens_nothing(world: World) -> None:
    with pytest.raises(ServiceError) as raised:
        world.execute(42, digest="0" * 64)
    assert raised.value.code == "not_found"
    row_id = approved(world)
    digest = world.digest(row_id)
    tamper(world.db_path)
    with pytest.raises(ServiceError) as raised:
        world.execute(row_id, digest=digest)
    assert raised.value.code == "integrity_failure"
    assert world.opened == 0 and world.count("executions") == 0 and world.sf.posts == []


@pytest.mark.parametrize("setup", ["proposed", "revoked", "rejected", "expired", "succeeded"])
def test_execute_without_a_valid_approval_is_not_claimable(world: World, setup: str) -> None:
    row_id = proposed(world)
    if setup in ("revoked", "expired", "succeeded"):
        world.approve(row_id)
    if setup == "revoked":
        world.app.revoke(row_id, world.digest(row_id), FAISA)
    if setup == "rejected":
        world.app.reject(row_id, world.digest(row_id), FAISA)
    if setup == "expired":
        world.clock.now = NOW + TTL
    if setup == "succeeded":
        world.execute(row_id)
    posts = len(world.sf.posts)
    report = world.execute(row_id)
    assert report.code == "not_claimable"
    assert len(world.sf.posts) == posts


def test_a_task_waits_for_its_lead(world: World) -> None:
    lead_row = proposed(world)
    task_row = store.insert_proposal(
        world.conn, task_envelope(), actor="p", now=NOW, depends_on=lead_row
    )
    world.approve(lead_row)
    world.approve(task_row)
    assert world.execute(task_row).code == "not_claimable"
    assert world.execute(lead_row).status == "succeeded"
    assert world.execute(task_row).status == "succeeded"
    assert [post[0] for post in world.sf.posts] == ["Lead", "Task"]


# Uncertain outcomes and reconciliation


def test_an_uncertain_outcome_must_be_reconciled_before_any_retry(world: World) -> None:
    row_id = approved(world)
    world.sf.create_effects.append(SalesforceWriteUncertain(None, "TIMEOUT", "x"))
    assert world.execute(row_id).status == "outcome_unknown"
    events = world.count("action_events")
    error = refused(world.app.allow_retry, row_id, world.digest(row_id), FAISA)
    assert (error.code, error.status, error.error_code) == (
        "reconcile_first",
        "outcome_unknown",
        "TIMEOUT",
    )
    with pytest.raises(ServiceError) as raised:
        world.retry(row_id)
    assert raised.value.code == "reconcile_first"
    assert world.execute(row_id).code == "not_claimable"
    assert world.count("action_events") == events and len(world.sf.posts) == 1
    report = world.reconcile(row_id)
    assert (report.status, report.code) == ("retry_allowed", "record_absent")
    result = world.retry(row_id)
    assert result.allowed_now is False
    assert (result.report.status, result.report.attempt) == ("succeeded", 2)
    assert len(world.sf.posts) == 2


def test_an_uncertain_write_that_happened_is_reconciled_as_succeeded(world: World) -> None:
    row_id = approved(world)
    world.sf.create_effects.append("store_then_timeout")
    assert world.execute(row_id).status == "outcome_unknown"
    report = world.reconcile(row_id)
    assert report.status == "succeeded"
    assert report.record_id == world.sf.records["Lead"][0]["Id"]
    error = refused(world.app.allow_retry, row_id, world.digest(row_id), FAISA)
    assert (error.code, error.status) == ("not_retryable", "succeeded")
    assert len(world.sf.posts) == 1


def test_reconcile_with_a_wrong_hash_opens_nothing(world: World) -> None:
    row_id = approved(world)
    world.sf.create_effects.append(SalesforceWriteUncertain(None, "TIMEOUT", "x"))
    world.execute(row_id)
    opened = world.opened
    with pytest.raises(ServiceError) as raised:
        world.reconcile(row_id, digest=world.digest(row_id)[:12])
    assert raised.value.code == "hash_mismatch"
    assert world.opened == opened and world.status(row_id) == "outcome_unknown"


def test_reconcile_is_only_for_uncertain_or_key_conflict_outcomes(world: World) -> None:
    row_id = approved(world)
    assert world.reconcile(row_id).code == "not_reconcilable"
    world.execute(row_id)
    assert world.reconcile(row_id).code == "not_reconcilable"
    assert world.status(row_id) == "succeeded"


def test_a_key_conflict_is_reconciled(world: World) -> None:
    row_id = approved(world)
    world.sf.create_effects.append(SalesforceWriteFailed(400, "DUPLICATE_VALUE", "x"))
    report = world.execute(row_id)
    assert (report.status, report.code) == ("failed", "DUPLICATE_VALUE")
    error = refused(world.app.allow_retry, row_id, world.digest(row_id), FAISA)
    assert (error.code, error.error_code) == ("retry_refused", "DUPLICATE_VALUE")
    assert world.reconcile(row_id).code == "key_not_found"
    assert world.status(row_id) == "needs_review"


# Retry


def test_not_sent_is_retried_only_when_a_person_allows_it(world: World) -> None:
    row_id = approved(world)
    world.searches.results[EMAIL_SEARCH] = None
    assert world.execute(row_id).status == "not_sent"
    world.searches.results.clear()
    result = world.retry(row_id, reviewer=OPS)
    assert result.allowed_now is True
    assert (result.report.status, result.report.attempt) == ("succeeded", 2)
    events = world.conn.execute(
        "SELECT from_status, to_status, actor FROM action_events WHERE action_row = ? "
        "ORDER BY event_id",
        (row_id,),
    ).fetchall()
    assert ("not_sent", "retry_allowed", "human:ops.reviewer") in events


def test_allow_retry_alone_does_not_execute(world: World) -> None:
    row_id = approved(world)
    world.searches.results[EMAIL_SEARCH] = None
    world.execute(row_id)
    opened, posts = world.opened, len(world.sf.posts)
    assert world.app.allow_retry(row_id, world.digest(row_id), OPS) is True
    assert world.status(row_id) == "retry_allowed"
    assert world.opened == opened and len(world.sf.posts) == posts
    assert world.app.allow_retry(row_id, world.digest(row_id), OPS) is False


def test_a_temporary_failure_may_be_retried(world: World) -> None:
    row_id = approved(world)
    world.sf.create_effects.append(SalesforceWriteFailed(400, "REQUEST_LIMIT_EXCEEDED", "x"))
    assert world.execute(row_id).status == "failed"
    result = world.retry(row_id)
    assert result.allowed_now and result.report.status == "succeeded"


@pytest.mark.parametrize("code", ["DUPLICATES_DETECTED", "INVALID_EMAIL_ADDRESS", "UNKNOWN"])
def test_a_permanent_failure_is_never_retried(world: World, code: str) -> None:
    row_id = approved(world)
    world.sf.create_effects.append(SalesforceWriteFailed(400, code, "x"))
    world.execute(row_id)
    events, opened = world.count("action_events"), world.opened
    with pytest.raises(ServiceError) as raised:
        world.retry(row_id)
    assert (raised.value.code, raised.value.status, raised.value.error_code) == (
        "retry_refused",
        "failed",
        code,
    )
    assert world.count("action_events") == events and world.opened == opened
    assert len(world.sf.posts) == 1


def test_retries_stop_after_three_attempts(world: World) -> None:
    row_id = approved(world)
    world.searches.results[EMAIL_SEARCH] = None
    assert world.execute(row_id).status == "not_sent"
    for _ in range(2):
        assert world.retry(row_id).report.status == "not_sent"
    assert store.get_action(world.conn, row_id).attempts == 3
    error = refused(world.app.allow_retry, row_id, world.digest(row_id), FAISA)
    assert (error.code, error.status) == ("retry_refused", "not_sent")
    assert world.sf.posts == []


@pytest.mark.parametrize("setup", ["proposed", "approved", "rejected", "succeeded", "needs_review"])
def test_retry_is_refused_outside_the_retry_statuses(world: World, setup: str) -> None:
    row_id = proposed(world)
    if setup != "proposed" and setup != "rejected":
        world.approve(row_id)
    if setup == "rejected":
        world.app.reject(row_id, world.digest(row_id), FAISA)
    if setup == "succeeded":
        world.execute(row_id)
    if setup == "needs_review":
        world.searches.results[EMAIL_SEARCH] = ["00QjV0000000000777"]
        world.execute(row_id)
    assert world.status(row_id) == setup
    events = world.count("action_events")
    error = refused(world.app.allow_retry, row_id, world.digest(row_id), FAISA)
    assert (error.code, error.status) == ("not_retryable", setup)
    assert world.count("action_events") == events


def test_retry_with_a_wrong_hash_changes_nothing(world: World) -> None:
    row_id = approved(world)
    world.searches.results[EMAIL_SEARCH] = None
    world.execute(row_id)
    world.searches.results.clear()
    for presented in bad_hashes(world.digest(row_id), "f" * 64):
        error = refused(world.app.allow_retry, row_id, presented, FAISA)
        assert error.code == "hash_mismatch"
    assert world.status(row_id) == "not_sent"


def test_a_retry_after_the_approval_expired_needs_a_fresh_approval(world: World) -> None:
    row_id = approved(world)
    world.searches.results[EMAIL_SEARCH] = None
    world.execute(row_id)
    world.searches.results.clear()
    world.clock.now = NOW + TTL
    result = world.retry(row_id)
    assert result.allowed_now and result.report.code == "not_claimable"
    assert world.sf.posts == []
    world.app.prepare()
    world.app.approve(row_id, world.digest(row_id), FAISA)
    assert world.execute(row_id).status == "succeeded"


# Repeated requests (a double click); truly concurrent claims are covered by the
# executor and gate tests with separate threads and connections.


def test_a_repeated_execute_request_writes_once(world: World) -> None:
    row_id = approved(world)
    digest = world.digest(row_id)
    first = world.execute(row_id, digest=digest)
    second = world.execute(row_id, digest=digest)
    assert first.status == "succeeded"
    assert (second.status, second.code) == ("succeeded", "not_claimable")
    assert len(world.sf.posts) == 1
    assert world.count("executions") == 1
