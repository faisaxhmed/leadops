import sqlite3
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from leadops.actions import store
from leadops.actions.envelope import (
    LeadAction,
    TaskAction,
    canonical_json,
    lead_key,
    parse_canonical,
    payload_hash,
)

from action_factories import ENQUIRY_ID, lead_envelope, reply_envelope, task_envelope

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
TTL = timedelta(hours=24)
REVIEWER = "faisa"


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "leadops.sqlite"


@pytest.fixture
def conn(db_path: Path) -> Iterator[sqlite3.Connection]:
    connection = store.connect(db_path)
    yield connection
    connection.close()


@pytest.fixture
def consumer(db_path: Path, conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    connection = store.open_consumer(db_path)
    yield connection
    connection.close()


def propose(conn: sqlite3.Connection, envelope: LeadAction | TaskAction | None = None) -> int:
    return store.insert_proposal(conn, envelope or lead_envelope(), actor="proposer", now=NOW)


def approve(conn: sqlite3.Connection, row_id: int, now: datetime = NOW) -> int:
    action = store.get_action(conn, row_id)
    return store.grant(
        conn,
        row_id,
        action.payload_hash,
        authorizer_id=REVIEWER,
        interface="cli",
        now=now,
        ttl=TTL,
    )


def approved_action(conn: sqlite3.Connection) -> int:
    row_id = propose(conn)
    approve(conn, row_id)
    return row_id


def statuses(conn: sqlite3.Connection, row_id: int) -> list[tuple[str | None, str, str]]:
    return list(
        conn.execute(
            "SELECT from_status, to_status, actor FROM action_events "
            "WHERE action_row = ? ORDER BY event_id",
            (row_id,),
        )
    )


def run_concurrently(count: int, task: Callable[[int], Any]) -> list[Any]:
    """Run task(i) in count threads released together; return results or exceptions."""
    barrier = threading.Barrier(count)
    results: list[Any] = [None] * count

    def worker(index: int) -> None:
        barrier.wait()
        try:
            results[index] = task(index)
        except Exception as exc:
            results[index] = exc

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    return results


# Schema and migrations


def test_connect_migrates_once_and_is_idempotent(db_path: Path) -> None:
    first = store.connect(db_path)
    assert first.execute("PRAGMA user_version").fetchone()[0] == len(store.MIGRATIONS)
    first.close()
    second = store.connect(db_path)
    assert second.execute("PRAGMA user_version").fetchone()[0] == len(store.MIGRATIONS)
    tables = {
        name for (name,) in second.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert {"actions", "authorizations", "executions", "action_events"} <= tables
    second.close()


def test_newer_schema_is_refused(db_path: Path) -> None:
    store.connect(db_path).close()
    raw = sqlite3.connect(db_path)
    raw.execute(f"PRAGMA user_version = {len(store.MIGRATIONS) + 1}")
    raw.close()
    with pytest.raises(RuntimeError, match="newer"):
        store.connect(db_path)


def test_transition_table_matches_the_code(conn: sqlite3.Connection) -> None:
    stored = set(conn.execute("SELECT from_status, to_status FROM status_transitions"))
    assert stored == set(store.TRANSITIONS)


def test_timestamps_must_be_timezone_aware() -> None:
    with pytest.raises(ValueError):
        store.timestamp(datetime(2026, 11, 20, 12, 0))
    assert store.timestamp(NOW) == "2026-11-20T12:00:00.000000Z"


# Proposals and versions


def test_proposal_stores_canonical_text_and_hash(conn: sqlite3.Connection) -> None:
    envelope = lead_envelope()
    row_id = propose(conn, envelope)
    action = store.get_action(conn, row_id)
    assert action.status == "proposed"
    assert action.canonical_payload == canonical_json(envelope)
    assert action.payload_hash == payload_hash(envelope)
    assert action.idempotency_key == lead_key(ENQUIRY_ID)
    assert parse_canonical(action.canonical_payload) == envelope
    assert statuses(conn, row_id) == [(None, "proposed", "proposer")]


def test_same_action_version_cannot_be_stored_twice(conn: sqlite3.Connection) -> None:
    envelope = lead_envelope()
    propose(conn, envelope)
    with pytest.raises(sqlite3.IntegrityError):
        propose(conn, envelope)


def test_only_one_live_version_per_action(conn: sqlite3.Connection) -> None:
    action_id = uuid4()
    propose(conn, lead_envelope(action_id))
    with pytest.raises(sqlite3.IntegrityError):
        propose(conn, lead_envelope(action_id, version=2))


def test_only_one_live_action_per_idempotency_key(conn: sqlite3.Connection) -> None:
    first = propose(conn)
    with pytest.raises(sqlite3.IntegrityError):
        propose(conn, lead_envelope())
    action = store.get_action(conn, first)
    store.deny(conn, first, action.payload_hash, authorizer_id=REVIEWER, interface="cli", now=NOW)
    propose(conn, lead_envelope())


def test_a_succeeded_lead_keeps_its_key(conn: sqlite3.Connection, consumer: Any) -> None:
    row_id = approved_action(conn)
    store.claim(conn, row_id, now=NOW)
    store.transition(conn, row_id, ("executing",), "succeeded", actor="executor", now=NOW)
    with pytest.raises(sqlite3.IntegrityError):
        propose(conn, lead_envelope())


def test_supersede_needs_fresh_approval(conn: sqlite3.Connection) -> None:
    action_id = uuid4()
    old = propose(conn, lead_envelope(action_id))
    approve(conn, old)
    new = store.supersede(
        conn,
        old,
        lead_envelope(action_id, version=2, company="Fjord Bakeri AS"),
        actor="human:faisa",
        now=NOW,
    )
    assert store.get_action(conn, old).status == "superseded"
    assert store.get_action(conn, new).status == "proposed"
    with pytest.raises(store.StateConflict):
        store.claim(conn, new, now=NOW)
    with pytest.raises(store.StateConflict):
        store.claim(conn, old, now=NOW)
    # The old grant cannot be attached to the new version's hash.
    with pytest.raises(sqlite3.IntegrityError):
        store.grant(
            conn,
            new,
            store.get_action(conn, old).payload_hash,
            authorizer_id=REVIEWER,
            interface="cli",
            now=NOW,
            ttl=TTL,
        )


def test_supersede_rules(conn: sqlite3.Connection) -> None:
    action_id = uuid4()
    row_id = propose(conn, lead_envelope(action_id))
    with pytest.raises(ValueError):
        store.supersede(conn, row_id, lead_envelope(action_id, version=3), actor="x", now=NOW)
    with pytest.raises(ValueError):
        store.supersede(conn, row_id, lead_envelope(uuid4(), version=2), actor="x", now=NOW)
    approve(conn, row_id)
    store.claim(conn, row_id, now=NOW)
    with pytest.raises(store.StateConflict):
        store.supersede(conn, row_id, lead_envelope(action_id, version=2), actor="x", now=NOW)
    assert store.get_action(conn, row_id).status == "executing"
    assert conn.execute("SELECT count(*) FROM actions").fetchone()[0] == 1


def test_supersede_cannot_change_the_kind(conn: sqlite3.Connection) -> None:
    action_id = uuid4()
    row_id = propose(conn, lead_envelope(action_id))
    with pytest.raises(ValueError):
        store.supersede(conn, row_id, task_envelope(action_id, version=2), actor="x", now=NOW)


def test_action_content_is_immutable_and_never_deleted(conn: sqlite3.Connection) -> None:
    row_id = propose(conn)
    for column, value in [
        ("canonical_payload", "{}"),
        ("payload_hash", "0" * 64),
        ("kind", "crm.create_followup_task"),
        ("idempotency_key", "gmail:other"),
        ("version", 9),
    ]:
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute(f"UPDATE actions SET {column} = ? WHERE row_id = ?", (value, row_id))
    with pytest.raises(sqlite3.IntegrityError, match="never deleted"):
        conn.execute("DELETE FROM actions WHERE row_id = ?", (row_id,))


def test_actions_cannot_be_inserted_in_a_later_state(conn: sqlite3.Connection) -> None:
    envelope = lead_envelope()
    with pytest.raises(sqlite3.IntegrityError, match="start as proposed"):
        conn.execute(
            """INSERT INTO actions (action_id, version, enquiry_id, kind, idempotency_key,
                   canonical_payload, payload_hash, status, last_actor, created_at,
                   updated_at)
               VALUES (?, 1, ?, 'crm.create_lead', ?, ?, ?, 'approved', 'x', 't', 't')""",
            (
                str(envelope.action_id),
                ENQUIRY_ID,
                lead_key(ENQUIRY_ID),
                canonical_json(envelope),
                payload_hash(envelope),
            ),
        )


def test_dependencies_are_limited_to_the_same_enquirys_lead(conn: sqlite3.Connection) -> None:
    lead = propose(conn)
    store.insert_proposal(conn, task_envelope(), actor="proposer", now=NOW, depends_on=lead)
    with pytest.raises(ValueError):
        store.insert_proposal(
            conn,
            lead_envelope(enquiry_id="other-enquiry"),
            actor="proposer",
            now=NOW,
            depends_on=lead,
        )


# Status transitions


def test_disallowed_transitions_are_refused_by_the_database(conn: sqlite3.Connection) -> None:
    row_id = propose(conn)
    for target in ("executing", "succeeded", "needs_review", "retry_allowed"):
        with pytest.raises(sqlite3.IntegrityError, match="transition not allowed"):
            conn.execute("UPDATE actions SET status = ? WHERE row_id = ?", (target, row_id))
    assert store.get_action(conn, row_id).status == "proposed"


def test_the_trigger_accepts_exactly_the_listed_transitions(conn: sqlite3.Connection) -> None:
    # Each pair is checked inside a rolled-back transaction: the trigger is dropped to
    # place the row in from_status, re-created, and the change to to_status attempted.
    row_id = propose(conn)
    (trigger,) = [
        statement
        for statement in store._statements(store.MIGRATIONS[0])
        if statement.startswith("CREATE TRIGGER actions_transition")
    ]
    all_statuses = sorted({status for pair in store.TRANSITIONS for status in pair})
    for from_status in all_statuses:
        for to_status in all_statuses:
            if from_status == to_status:
                continue
            conn.execute("BEGIN")
            conn.execute("DROP TRIGGER actions_transition")
            conn.execute("UPDATE actions SET status = ? WHERE row_id = ?", (from_status, row_id))
            conn.execute(trigger)
            try:
                conn.execute("UPDATE actions SET status = ? WHERE row_id = ?", (to_status, row_id))
                accepted = True
            except sqlite3.IntegrityError:
                accepted = False
            conn.execute("ROLLBACK")
            assert accepted == ((from_status, to_status) in store.TRANSITIONS), (
                from_status,
                to_status,
            )
    assert store.get_action(conn, row_id).status == "proposed"


def test_transition_is_compare_and_set(conn: sqlite3.Connection) -> None:
    row_id = approved_action(conn)
    store.claim(conn, row_id, now=NOW)
    with pytest.raises(store.StateConflict):
        store.transition(conn, row_id, ("outcome_unknown",), "succeeded", actor="e", now=NOW)
    store.transition(conn, row_id, ("executing",), "outcome_unknown", actor="e", now=NOW)
    with pytest.raises(store.StateConflict):
        store.transition(conn, row_id, ("executing",), "succeeded", actor="e", now=NOW)
    assert store.get_action(conn, row_id).status == "outcome_unknown"


@pytest.mark.parametrize("target", ["approved", "executing", "rejected", "expired", "superseded"])
def test_transition_cannot_set_authorization_states(conn: sqlite3.Connection, target: str) -> None:
    row_id = propose(conn)
    with pytest.raises(ValueError):
        store.transition(conn, row_id, ("proposed",), target, actor="e", now=NOW)  # type: ignore[arg-type]
    assert store.get_action(conn, row_id).status == "proposed"


# Authorizations


def test_grant_binds_the_shown_hash(conn: sqlite3.Connection) -> None:
    row_id = propose(conn)
    with pytest.raises(sqlite3.IntegrityError, match="hash does not match"):
        store.grant(
            conn, row_id, "f" * 64, authorizer_id=REVIEWER, interface="cli", now=NOW, ttl=TTL
        )
    assert store.get_action(conn, row_id).status == "proposed"
    approve(conn, row_id)
    assert store.get_action(conn, row_id).status == "approved"
    expires = conn.execute("SELECT expires_at FROM authorizations").fetchone()[0]
    assert expires == store.timestamp(NOW + TTL)
    assert statuses(conn, row_id)[-1] == ("proposed", "approved", "human:faisa")


@pytest.mark.parametrize("authorizer_type", ["policy", "model", "system", "Human"])
def test_non_human_authorizations_are_rejected_by_the_schema(
    conn: sqlite3.Connection, authorizer_type: str
) -> None:
    row_id = propose(conn)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            """INSERT INTO authorizations (action_row, payload_hash, decision,
                   authorizer_type, authorizer_id, interface, created_at, expires_at)
               VALUES (?, ?, 'grant', ?, 'p', 'cli', ?, ?)""",
            (
                row_id,
                store.get_action(conn, row_id).payload_hash,
                authorizer_type,
                store.timestamp(NOW),
                store.timestamp(NOW + TTL),
            ),
        )


def test_a_non_human_grant_cannot_be_claimed_even_if_stored(conn: sqlite3.Connection) -> None:
    row_id = propose(conn)
    action = store.get_action(conn, row_id)
    # Simulate a row that bypassed the schema check.
    conn.execute("PRAGMA ignore_check_constraints = ON")
    conn.execute(
        """INSERT INTO authorizations (action_row, payload_hash, decision, authorizer_type,
               authorizer_id, interface, created_at, expires_at)
           VALUES (?, ?, 'grant', 'policy', 'rule@1', 'cli', ?, ?)""",
        (row_id, action.payload_hash, store.timestamp(NOW), store.timestamp(NOW + TTL)),
    )
    conn.execute("PRAGMA ignore_check_constraints = OFF")
    conn.execute(
        "UPDATE actions SET status = 'approved', last_actor = 'x' WHERE row_id = ?", (row_id,)
    )
    with pytest.raises(store.StateConflict):
        store.claim(conn, row_id, now=NOW)


def test_authorizations_are_append_only(conn: sqlite3.Connection) -> None:
    approved_action(conn)
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE authorizations SET expires_at = '9999'")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM authorizations")


def test_grant_needs_a_positive_ttl(conn: sqlite3.Connection) -> None:
    row_id = propose(conn)
    with pytest.raises(ValueError):
        store.grant(
            conn,
            row_id,
            store.get_action(conn, row_id).payload_hash,
            authorizer_id=REVIEWER,
            interface="cli",
            now=NOW,
            ttl=timedelta(0),
        )


def test_deny_rejects_a_proposal_and_only_a_proposal(conn: sqlite3.Connection) -> None:
    row_id = propose(conn)
    action = store.get_action(conn, row_id)
    store.deny(conn, row_id, action.payload_hash, authorizer_id=REVIEWER, interface="cli", now=NOW)
    assert store.get_action(conn, row_id).status == "rejected"
    other = approved_action(conn)
    before = conn.execute("SELECT count(*) FROM authorizations").fetchone()[0]
    with pytest.raises(store.StateConflict):
        store.deny(
            conn,
            other,
            store.get_action(conn, other).payload_hash,
            authorizer_id=REVIEWER,
            interface="cli",
            now=NOW,
        )
    assert conn.execute("SELECT count(*) FROM authorizations").fetchone()[0] == before


def test_revoked_approval_cannot_be_claimed(conn: sqlite3.Connection) -> None:
    row_id = approved_action(conn)
    store.revoke(
        conn,
        row_id,
        store.get_action(conn, row_id).payload_hash,
        authorizer_id=REVIEWER,
        interface="cli",
        now=NOW,
    )
    assert store.get_action(conn, row_id).status == "rejected"
    with pytest.raises(store.StateConflict):
        store.claim(conn, row_id, now=NOW)


def test_grant_is_refused_while_executing(conn: sqlite3.Connection) -> None:
    row_id = approved_action(conn)
    store.claim(conn, row_id, now=NOW)
    with pytest.raises(store.StateConflict):
        approve(conn, row_id)
    with pytest.raises(store.StateConflict):
        store.revoke(
            conn,
            row_id,
            store.get_action(conn, row_id).payload_hash,
            authorizer_id=REVIEWER,
            interface="cli",
            now=NOW,
        )


# Expiration


def test_claim_is_refused_at_and_after_expiry(conn: sqlite3.Connection) -> None:
    row_id = approved_action(conn)
    for moment in (NOW + TTL, NOW + TTL + timedelta(seconds=1)):
        with pytest.raises(store.StateConflict):
            store.claim(conn, row_id, now=moment)
    assert store.get_action(conn, row_id).status == "approved"
    assert conn.execute("SELECT count(*) FROM executions").fetchone()[0] == 0
    store.claim(conn, row_id, now=NOW + TTL - timedelta(microseconds=1))


def test_expired_approvals_need_a_fresh_grant(conn: sqlite3.Connection) -> None:
    row_id = approved_action(conn)
    fresh = propose(conn, lead_envelope(enquiry_id="another-enquiry"))
    approve(conn, fresh, now=NOW + timedelta(hours=20))
    later = NOW + TTL + timedelta(minutes=1)
    assert store.expire_approvals(conn, now=later) == [row_id]
    assert store.get_action(conn, row_id).status == "expired"
    assert store.get_action(conn, fresh).status == "approved"
    with pytest.raises(store.StateConflict):
        store.claim(conn, row_id, now=later)
    approve(conn, row_id, now=later)
    assert store.get_action(conn, row_id).status == "approved"
    store.claim(conn, row_id, now=later)


def test_retry_after_expiry_needs_a_fresh_grant_of_the_same_hash(
    conn: sqlite3.Connection,
) -> None:
    row_id = approved_action(conn)
    store.claim(conn, row_id, now=NOW)
    store.transition(conn, row_id, ("executing",), "outcome_unknown", actor="e", now=NOW)
    store.transition(conn, row_id, ("outcome_unknown",), "retry_allowed", actor="e", now=NOW)
    later = NOW + TTL + timedelta(hours=1)
    with pytest.raises(store.StateConflict):
        store.claim(conn, row_id, now=later)
    approve(conn, row_id, now=later)
    assert store.get_action(conn, row_id).status == "retry_allowed"
    assert store.claim(conn, row_id, now=later).attempt == 2


# Claims


def test_claim_records_an_execution_without_the_token(conn: sqlite3.Connection) -> None:
    row_id = approved_action(conn)
    claim = store.claim(conn, row_id, now=NOW)
    action = store.get_action(conn, row_id)
    assert (action.status, action.attempts, claim.attempt) == ("executing", 1, 1)
    row = conn.execute(
        "SELECT claim_token_sha256, consumed_at, voided_at FROM executions"
    ).fetchone()
    assert row == (store.token_hash(claim.token), None, None)
    dump = "\n".join(conn.iterdump())
    assert claim.token not in dump


def test_claim_needs_an_approval(conn: sqlite3.Connection) -> None:
    row_id = propose(conn)
    with pytest.raises(store.StateConflict):
        store.claim(conn, row_id, now=NOW)


def test_second_claim_is_refused(conn: sqlite3.Connection) -> None:
    row_id = approved_action(conn)
    store.claim(conn, row_id, now=NOW)
    with pytest.raises(store.StateConflict):
        store.claim(conn, row_id, now=NOW)
    assert conn.execute("SELECT count(*) FROM executions").fetchone()[0] == 1


def test_concurrent_claims_result_in_exactly_one_execution(db_path: Path) -> None:
    setup = store.connect(db_path)
    row_id = approved_action(setup)

    def attempt(_: int) -> store.Claim:
        connection = store.connect(db_path)
        try:
            return store.claim(connection, row_id, now=NOW)
        finally:
            connection.close()

    results = run_concurrently(8, attempt)
    claims = [result for result in results if isinstance(result, store.Claim)]
    conflicts = [result for result in results if isinstance(result, store.StateConflict)]
    assert len(claims) == 1
    assert len(conflicts) == 7
    assert setup.execute("SELECT count(*) FROM executions").fetchone()[0] == 1
    assert store.get_action(setup, row_id).attempts == 1
    setup.close()


def test_attempts_stop_at_the_cap(conn: sqlite3.Connection) -> None:
    row_id = approved_action(conn)
    for attempt in range(1, store.MAX_ATTEMPTS + 1):
        assert store.claim(conn, row_id, now=NOW).attempt == attempt
        store.transition(conn, row_id, ("executing",), "outcome_unknown", actor="e", now=NOW)
        store.transition(conn, row_id, ("outcome_unknown",), "retry_allowed", actor="e", now=NOW)
    with pytest.raises(store.StateConflict):
        store.claim(conn, row_id, now=NOW)
    assert store.get_action(conn, row_id).attempts == store.MAX_ATTEMPTS


def test_outcome_unknown_cannot_be_claimed_directly(conn: sqlite3.Connection) -> None:
    row_id = approved_action(conn)
    store.claim(conn, row_id, now=NOW)
    store.transition(conn, row_id, ("executing",), "outcome_unknown", actor="e", now=NOW)
    with pytest.raises(store.StateConflict):
        store.claim(conn, row_id, now=NOW)


def test_dependent_task_waits_for_its_lead(conn: sqlite3.Connection) -> None:
    lead = approved_action(conn)
    task = store.insert_proposal(conn, task_envelope(), actor="proposer", now=NOW, depends_on=lead)
    approve(conn, task)
    with pytest.raises(store.StateConflict):
        store.claim(conn, task, now=NOW)
    store.claim(conn, lead, now=NOW)
    store.transition(conn, lead, ("executing",), "succeeded", actor="e", now=NOW)
    assert store.claim(conn, task, now=NOW).attempt == 1


# Consumption


def test_consume_succeeds_once_and_replays_are_refused(
    conn: sqlite3.Connection, consumer: sqlite3.Connection
) -> None:
    claim = store.claim(conn, approved_action(conn), now=NOW)
    assert store.consume(consumer, claim.execution_id, claim.token, now=NOW)
    assert not store.consume(consumer, claim.execution_id, claim.token, now=NOW)
    assert not store.void(conn, claim.execution_id, now=NOW)


def test_consume_needs_the_right_token_and_execution(
    conn: sqlite3.Connection, consumer: sqlite3.Connection
) -> None:
    claim = store.claim(conn, approved_action(conn), now=NOW)
    assert not store.consume(consumer, claim.execution_id, "wrong-token", now=NOW)
    assert not store.consume(consumer, "0" * 32, claim.token, now=NOW)
    assert store.consume(consumer, claim.execution_id, claim.token, now=NOW)


def test_consume_is_refused_after_the_grant_expires(
    conn: sqlite3.Connection, consumer: sqlite3.Connection
) -> None:
    claim = store.claim(conn, approved_action(conn), now=NOW + TTL - timedelta(seconds=1))
    assert not store.consume(consumer, claim.execution_id, claim.token, now=NOW + TTL)


def test_consume_is_refused_when_the_action_left_executing(
    conn: sqlite3.Connection, consumer: sqlite3.Connection
) -> None:
    row_id = approved_action(conn)
    claim = store.claim(conn, row_id, now=NOW)
    store.transition(conn, row_id, ("executing",), "outcome_unknown", actor="e", now=NOW)
    assert not store.consume(consumer, claim.execution_id, claim.token, now=NOW)


def test_an_old_attempts_token_cannot_be_replayed_in_a_new_attempt(
    conn: sqlite3.Connection, consumer: sqlite3.Connection
) -> None:
    row_id = approved_action(conn)
    first = store.claim(conn, row_id, now=NOW)
    store.transition(conn, row_id, ("executing",), "outcome_unknown", actor="e", now=NOW)
    store.transition(conn, row_id, ("outcome_unknown",), "retry_allowed", actor="e", now=NOW)
    second = store.claim(conn, row_id, now=NOW)
    assert not store.consume(consumer, first.execution_id, first.token, now=NOW)
    assert not store.consume(consumer, first.execution_id, second.token, now=NOW)
    assert store.consume(consumer, second.execution_id, second.token, now=NOW)


def test_concurrent_consumes_succeed_exactly_once(db_path: Path) -> None:
    setup = store.connect(db_path)
    claim = store.claim(setup, approved_action(setup), now=NOW)

    def attempt(_: int) -> bool:
        connection = store.open_consumer(db_path)
        try:
            return store.consume(connection, claim.execution_id, claim.token, now=NOW)
        finally:
            connection.close()

    results = run_concurrently(8, attempt)
    assert results.count(True) == 1
    assert results.count(False) == 7
    setup.close()


def test_void_and_consume_race_has_exactly_one_winner(db_path: Path) -> None:
    setup = store.connect(db_path)
    for round_number in range(15):
        row_id = propose(setup, lead_envelope(enquiry_id=f"race-{round_number}"))
        approve(setup, row_id)
        claim = store.claim(setup, row_id, now=NOW)

        def act(index: int, claim: store.Claim = claim) -> tuple[str, bool]:
            if index == 0:
                connection = store.open_consumer(db_path)
                try:
                    return "consume", store.consume(
                        connection, claim.execution_id, claim.token, now=NOW
                    )
                finally:
                    connection.close()
            connection = store.connect(db_path)
            try:
                return "void", store.void(connection, claim.execution_id, now=NOW)
            finally:
                connection.close()

        results = dict(run_concurrently(2, act))
        assert results["consume"] != results["void"], results
        consumed_at, voided_at = setup.execute(
            "SELECT consumed_at, voided_at FROM executions WHERE execution_id = ?",
            (claim.execution_id,),
        ).fetchone()
        status = store.get_action(setup, row_id).status
        if results["consume"]:
            assert (consumed_at is not None, voided_at, status) == (True, None, "executing")
        else:
            assert (consumed_at, voided_at is not None, status) == (None, True, "approved")
    setup.close()


def test_void_closes_the_gate_and_returns_the_action(
    conn: sqlite3.Connection, consumer: sqlite3.Connection
) -> None:
    row_id = approved_action(conn)
    first = store.claim(conn, row_id, now=NOW)
    assert store.void(conn, first.execution_id, now=NOW)
    assert not store.void(conn, first.execution_id, now=NOW)
    assert not store.consume(consumer, first.execution_id, first.token, now=NOW)
    action = store.get_action(conn, row_id)
    assert (action.status, action.attempts, action.error_code) == ("approved", 1, "claim_voided")
    second = store.claim(conn, row_id, now=NOW)
    assert second.attempt == 2
    assert store.void(conn, second.execution_id, now=NOW)
    assert store.get_action(conn, row_id).status == "retry_allowed"


def test_outcome_is_recorded_once_and_only_after_consumption(
    conn: sqlite3.Connection, consumer: sqlite3.Connection
) -> None:
    claim = store.claim(conn, approved_action(conn), now=NOW)
    assert not store.record_outcome(consumer, claim.execution_id, "succeeded", now=NOW)
    assert store.consume(consumer, claim.execution_id, claim.token, now=NOW)
    assert store.record_outcome(
        consumer, claim.execution_id, "succeeded", now=NOW, sf_record_id="00QjV0000067B1hUAE"
    )
    assert not store.record_outcome(consumer, claim.execution_id, "failed", now=NOW)
    row = conn.execute("SELECT outcome, sf_record_id FROM executions").fetchone()
    assert row == ("succeeded", "00QjV0000067B1hUAE")


def test_execution_rows_are_write_once(conn: sqlite3.Connection) -> None:
    claim = store.claim(conn, approved_action(conn), now=NOW)
    conn.execute(
        "UPDATE executions SET consumed_at = 'x' WHERE execution_id = ?", (claim.execution_id,)
    )
    for statement, message in [
        ("UPDATE executions SET consumed_at = 'y'", "already consumed"),
        ("UPDATE executions SET voided_at = 'y'", "constraint failed|CHECK"),
        ("UPDATE executions SET attempt = 2", "immutable"),
        ("UPDATE executions SET claim_token_sha256 = '" + "0" * 64 + "'", "immutable"),
        ("DELETE FROM executions", "never deleted"),
    ]:
        with pytest.raises(sqlite3.IntegrityError, match=message):
            conn.execute(statement)


# Restricted connections


@pytest.mark.parametrize(
    "statement",
    [
        "INSERT INTO authorizations (action_row, payload_hash, decision, authorizer_type, "
        "authorizer_id, interface, created_at, expires_at) "
        "VALUES (1, 'x', 'grant', 'human', 'a', 'cli', 'a', 'b')",
        "UPDATE actions SET status = 'approved'",
        "UPDATE actions SET last_actor = 'crm_server'",
        "UPDATE executions SET voided_at = 'x'",
        "UPDATE executions SET claim_token_sha256 = 'x'",
        "DELETE FROM executions",
        "INSERT INTO action_events (action_row, to_status, actor, attempt, at) "
        "VALUES (1, 'x', 'x', 0, 'x')",
        "INSERT INTO executions (execution_id, action_row, authorization_id, attempt, "
        "claim_token_sha256, claimed_at) VALUES ('e', 1, 1, 1, 'x', 'x')",
        "CREATE TABLE extra (x)",
        "DROP TRIGGER executions_consume_once",
        "ATTACH DATABASE ':memory:' AS other",
        "PRAGMA user_version = 99",
        "PRAGMA ignore_check_constraints = ON",
        "SELECT * FROM status_transitions",
        "SELECT * FROM action_events",
    ],
)
def test_consumer_connection_is_limited_to_consumption(
    conn: sqlite3.Connection, consumer: sqlite3.Connection, statement: str
) -> None:
    approved_action(conn)
    with pytest.raises(sqlite3.DatabaseError, match="not authorized|prohibited"):
        consumer.execute(statement)


def test_readonly_connection_cannot_write(db_path: Path, conn: sqlite3.Connection) -> None:
    row_id = approved_action(conn)
    readonly = store.open_readonly(db_path)
    assert store.get_action(readonly, row_id).status == "approved"
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        readonly.execute("UPDATE actions SET last_actor = 'x'")
    readonly.close()


def test_consumer_cannot_create_a_database(tmp_path: Path) -> None:
    with pytest.raises(sqlite3.OperationalError):
        store.open_consumer(tmp_path / "missing.sqlite").execute("SELECT 1 FROM actions")


# Audit events


def test_every_status_change_is_recorded(
    conn: sqlite3.Connection, consumer: sqlite3.Connection
) -> None:
    row_id = approved_action(conn)
    first = store.claim(conn, row_id, now=NOW)
    store.void(conn, first.execution_id, now=NOW)
    second = store.claim(conn, row_id, now=NOW)
    store.consume(consumer, second.execution_id, second.token, now=NOW)
    store.transition(
        conn,
        row_id,
        ("executing",),
        "outcome_unknown",
        actor="executor",
        now=NOW,
        error_code="TIMEOUT",
    )
    store.transition(conn, row_id, ("outcome_unknown",), "succeeded", actor="executor", now=NOW)
    assert statuses(conn, row_id) == [
        (None, "proposed", "proposer"),
        ("proposed", "approved", "human:faisa"),
        ("approved", "executing", "executor"),
        ("executing", "approved", "executor"),
        ("approved", "executing", "executor"),
        ("executing", "outcome_unknown", "executor"),
        ("outcome_unknown", "succeeded", "executor"),
    ]
    codes = [
        code
        for (code,) in conn.execute(
            "SELECT error_code FROM action_events WHERE action_row = ? ORDER BY event_id",
            (row_id,),
        )
    ]
    assert codes == [None, None, None, "claim_voided", None, "TIMEOUT", None]


def test_events_hold_no_customer_data_and_are_append_only(conn: sqlite3.Connection) -> None:
    row_id = approved_action(conn)
    store.claim(conn, row_id, now=NOW)
    rows = "\n".join(str(row) for row in conn.execute("SELECT * FROM action_events"))
    rows += "\n".join(str(row) for row in conn.execute("SELECT * FROM executions"))
    for text in ("@", "Fjord", "Kari", "Nordmann"):
        assert text not in rows
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE action_events SET actor = 'x'")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("DELETE FROM action_events")


def test_failed_transaction_leaves_no_partial_state(conn: sqlite3.Connection) -> None:
    row_id = approved_action(conn)
    events_before = conn.execute("SELECT count(*) FROM action_events").fetchone()[0]
    with pytest.raises(store.StateConflict):
        store.deny(
            conn,
            row_id,
            store.get_action(conn, row_id).payload_hash,
            authorizer_id=REVIEWER,
            interface="cli",
            now=NOW,
        )
    assert conn.execute("SELECT count(*) FROM action_events").fetchone()[0] == events_before
    assert not conn.in_transaction


def database_at_version(db_path: Path, version: int) -> None:
    """A database built by the first `version` migrations only, as older code left it."""
    raw = sqlite3.connect(db_path, isolation_level=None)
    raw.execute("BEGIN")
    for number in range(version):
        for statement in store._statements(store.MIGRATIONS[number]):
            raw.execute(statement)
        if number == 0:
            version_1 = sorted(pair for pair in store.TRANSITIONS if "not_sent" not in pair)
            raw.executemany("INSERT INTO status_transitions VALUES (?, ?)", version_1)
    raw.execute(f"PRAGMA user_version = {version}")
    raw.execute("COMMIT")
    raw.close()


def test_a_version_1_database_is_upgraded_with_the_not_sent_transitions(db_path: Path) -> None:
    database_at_version(db_path, 1)
    upgraded = store.connect(db_path)
    assert upgraded.execute("PRAGMA user_version").fetchone()[0] == len(store.MIGRATIONS)
    stored = set(upgraded.execute("SELECT from_status, to_status FROM status_transitions"))
    assert stored == set(store.TRANSITIONS)
    upgraded.close()


def test_a_version_2_database_with_actions_gains_enquiries_and_sync_runs(db_path: Path) -> None:
    database_at_version(db_path, 2)
    envelope = lead_envelope()
    v2 = sqlite3.connect(db_path, isolation_level=None)
    tables_before = {r[0] for r in v2.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    v2.close()
    assert "enquiries" not in tables_before and "sync_runs" not in tables_before
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(store, "MIGRATIONS", store.MIGRATIONS[:2])
        conn = store.connect(db_path)
        row_id = store.insert_proposal(conn, envelope, actor="proposer", now=NOW)
        store.grant(
            conn,
            row_id,
            store.get_action(conn, row_id).payload_hash,
            authorizer_id=REVIEWER,
            interface="cli",
            now=NOW,
            ttl=TTL,
        )
        conn.close()
    dump_before = _dump(db_path, ("actions", "authorizations", "action_events"))
    upgraded = store.connect(db_path)
    assert upgraded.execute("PRAGMA user_version").fetchone()[0] == len(store.MIGRATIONS)
    tables = {r[0] for r in upgraded.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert {"enquiries", "sync_runs"} <= tables
    assert _dump(db_path, ("actions", "authorizations", "action_events")) == dump_before
    assert store.get_action(upgraded, row_id).status == "approved"
    assert upgraded.execute("SELECT count(*) FROM enquiries").fetchone()[0] == 0
    upgraded.close()
    again = store.connect(db_path)
    assert again.execute("PRAGMA user_version").fetchone()[0] == len(store.MIGRATIONS)
    again.close()


def _dump(db_path: Path, tables: tuple[str, ...]) -> list:
    raw = sqlite3.connect(db_path)
    try:
        return [raw.execute(f"SELECT * FROM {table} ORDER BY rowid").fetchall() for table in tables]
    finally:
        raw.close()


# Nested transactions


def _notes(conn: sqlite3.Connection) -> list[str]:
    return [row[0] for row in conn.execute("SELECT note FROM notes ORDER BY rowid")]


@pytest.fixture
def notes(conn: sqlite3.Connection) -> sqlite3.Connection:
    conn.execute("CREATE TEMP TABLE notes (note TEXT)")
    return conn


def test_a_nested_transaction_commits_with_the_outer_one(notes: sqlite3.Connection) -> None:
    with store.transaction(notes):
        notes.execute("INSERT INTO notes VALUES ('outer')")
        with store.transaction(notes):
            notes.execute("INSERT INTO notes VALUES ('inner')")
        assert notes.in_transaction
    assert not notes.in_transaction
    assert _notes(notes) == ["outer", "inner"]


def test_a_failed_nested_transaction_rolls_back_only_itself(notes: sqlite3.Connection) -> None:
    with store.transaction(notes):
        notes.execute("INSERT INTO notes VALUES ('kept')")
        with pytest.raises(ValueError), store.transaction(notes):
            notes.execute("INSERT INTO notes VALUES ('dropped')")
            raise ValueError
        notes.execute("INSERT INTO notes VALUES ('after')")
    assert _notes(notes) == ["kept", "after"]


def test_a_failed_outer_transaction_rolls_back_the_nested_ones(
    notes: sqlite3.Connection,
) -> None:
    with pytest.raises(ValueError), store.transaction(notes):
        with store.transaction(notes):
            with store.transaction(notes):
                notes.execute("INSERT INTO notes VALUES ('deep')")
            notes.execute("INSERT INTO notes VALUES ('middle')")
        raise ValueError
    assert _notes(notes) == [] and not notes.in_transaction


def test_store_operations_inside_an_outer_transaction_are_undone_with_it(
    conn: sqlite3.Connection,
) -> None:
    with pytest.raises(ValueError), store.transaction(conn):
        store.insert_proposals(conn, lead_envelope(), None, actor="proposer", now=NOW)
        assert conn.execute("SELECT count(*) FROM actions").fetchone()[0] == 1
        raise ValueError
    assert conn.execute("SELECT count(*) FROM actions").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM action_events").fetchone()[0] == 0


def test_a_version_3_database_keeps_its_enquiries_and_gains_the_priority_reason(
    db_path: Path,
) -> None:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(store, "MIGRATIONS", store.MIGRATIONS[:3])
        conn = store.connect(db_path)
        conn.execute(
            """INSERT INTO enquiries (gmail_id, processing_status, attempts, priority,
                   first_seen_at, processed_at)
               VALUES ('old1', 'processed', 1, 'high', 'x', 'x')"""
        )
        conn.close()
    before = _dump(db_path, ("enquiries",))

    upgraded = store.connect(db_path)
    row = upgraded.execute(
        """SELECT priority, priority_reason, service_fit, urgency_reason, urgency_phrase,
                  urgency_days FROM enquiries WHERE gmail_id = 'old1'"""
    ).fetchone()
    upgraded.close()

    assert row == ("high", None, None, None, None, None)
    assert len(before) == 1
    again = store.connect(db_path)
    assert again.execute("PRAGMA user_version").fetchone()[0] == len(store.MIGRATIONS)
    again.close()


def test_a_version_4_database_gains_plan_runs_and_keeps_its_actions(db_path: Path) -> None:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(store, "MIGRATIONS", store.MIGRATIONS[:4])
        conn = store.connect(db_path)
        store.insert_proposal(conn, lead_envelope(), actor="p", now=NOW)
        conn.close()
    before = _dump(db_path, ("actions", "action_events", "authorizations"))

    upgraded = store.connect(db_path)
    version = upgraded.execute("PRAGMA user_version").fetchone()[0]
    store.start_plan_run(upgraded, "e1", "faisa", [1], now=NOW)
    with pytest.raises(store.PlanRunActive):
        store.start_plan_run(upgraded, "e1", "faisa", [1], now=NOW)
    upgraded.close()

    assert version == len(store.MIGRATIONS)
    assert _dump(db_path, ("actions", "action_events", "authorizations")) == before


# --- Version 6: reply drafts ---------------------------------------------------------


def test_a_version_5_database_accepts_reply_actions_and_keeps_its_rows(db_path: Path) -> None:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(store, "MIGRATIONS", store.MIGRATIONS[:5])
        conn = store.connect(db_path)
        store.insert_proposal(conn, lead_envelope(), actor="p", now=NOW)
        conn.close()
    before = _dump(db_path, ("actions", "action_events", "authorizations"))

    upgraded = store.connect(db_path)
    assert upgraded.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert upgraded.execute("PRAGMA foreign_key_check").fetchall() == []
    upgraded.close()
    assert _dump(db_path, ("actions", "action_events", "authorizations")) == before

    again = store.connect(db_path)
    row = store.insert_proposal(again, reply_envelope(), actor="p", now=NOW)
    assert store.get_action(again, row).kind == "mail.create_reply_draft"
    with pytest.raises(sqlite3.IntegrityError):
        again.execute(
            """INSERT INTO actions (action_id, version, enquiry_id, kind, idempotency_key,
                   canonical_payload, payload_hash, status, last_actor, created_at, updated_at)
               VALUES ('x', 1, 'e', 'mail.send', 'k', '{}', ?, 'proposed', 'p', 't', 't')""",
            ("0" * 64,),
        )
    with pytest.raises(sqlite3.DatabaseError, match="never deleted"):
        again.execute("DELETE FROM actions WHERE row_id = ?", (row,))
    again.close()


def test_a_version_6_database_keeps_its_enquiries_as_unmeasured(db_path: Path) -> None:
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(store, "MIGRATIONS", store.MIGRATIONS[:6])
        conn = store.connect(db_path)
        conn.execute(
            """INSERT INTO enquiries (gmail_id, processing_status, attempts, priority,
                   first_seen_at, processed_at)
               VALUES ('old1', 'processed', 2, 'high', 'x', 'x')"""
        )
        store.insert_proposal(conn, lead_envelope(), actor="p", now=NOW)
        conn.close()
    before = _dump(db_path, ("actions", "action_events"))

    upgraded = store.connect(db_path)
    row = upgraded.execute(
        """SELECT attempts, priority, processing_ms, measured_attempts,
                  extraction_input_tokens, drafting_output_tokens, untracked_calls,
                  extraction_model FROM enquiries WHERE gmail_id = 'old1'"""
    ).fetchone()
    version = upgraded.execute("PRAGMA user_version").fetchone()[0]
    assert upgraded.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    upgraded.close()

    # No processing time and no measured attempt: read as unmeasured, never as zero cost.
    assert row == (2, "high", None, 0, 0, 0, 0, None)
    assert version == 7 == len(store.MIGRATIONS)
    assert _dump(db_path, ("actions", "action_events")) == before


def test_the_kind_constraint_is_widened_exactly_once(db_path: Path) -> None:
    conn = store.connect(db_path)
    (sql,) = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'actions'"
    ).fetchone()
    assert sql.count("mail.create_reply_draft") == 1
    assert "send" not in sql.replace("not_sent", "")
    conn.close()


def test_reply_contexts_cannot_be_changed_or_deleted(conn: sqlite3.Connection) -> None:
    conn.execute(
        """INSERT INTO reply_contexts (enquiry_id, thread_id, subject, recipient,
               recipient_source, stated_email_differs, draft_kind, draft_request,
               ai_draft_status, ai_violations, created_at)
           VALUES ('e1', 't1', 'Re: Hi', 'a@b.no', 'sender', 0, 'reply', '{}', 'ok', '[]', 't')"""
    )
    with pytest.raises(sqlite3.DatabaseError, match="cannot be changed"):
        conn.execute("UPDATE reply_contexts SET recipient = 'c@d.no'")
    with pytest.raises(sqlite3.DatabaseError, match="cannot be deleted"):
        conn.execute("DELETE FROM reply_contexts")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            """INSERT INTO reply_contexts (enquiry_id, thread_id, subject, recipient,
                   stated_email_differs, draft_kind, draft_request, ai_draft_status,
                   ai_violations, created_at)
               VALUES ('e2', 't', 'Re', 'a@b.no', 0, 'reply', '{}', 'ok', '[]', 't')"""
        )


def test_editing_a_reply_supersedes_its_approval(conn: sqlite3.Connection) -> None:
    first = reply_envelope()
    row = store.insert_proposal(conn, first, actor="p", now=NOW)
    edited = reply_envelope(first.action_id, 2, body="Hello Ingrid,\n\nThanks.", source="edited")
    new_row = store.supersede(conn, row, edited, actor="faisa", now=NOW)
    assert store.get_action(conn, row).status == "superseded"
    assert store.get_action(conn, new_row).status == "proposed"


def test_a_new_reply_may_follow_only_declined_versions(conn: sqlite3.Connection) -> None:
    first = reply_envelope()
    row = store.insert_proposal(conn, first, actor="p", now=NOW)
    manual = reply_envelope(first.action_id, 2, body="My own reply.", source="manual")
    with pytest.raises(store.StateConflict):
        store.insert_next_version(conn, manual, actor="faisa", now=NOW)
    conn.execute(
        "UPDATE actions SET status = 'rejected', last_actor = 'faisa' WHERE row_id = ?", (row,)
    )
    new_row = store.insert_next_version(conn, manual, actor="faisa", now=NOW)
    assert store.get_action(conn, new_row).version == 2
    with pytest.raises(ValueError, match="Only a reply"):
        store.insert_next_version(conn, lead_envelope(), actor="faisa", now=NOW)
