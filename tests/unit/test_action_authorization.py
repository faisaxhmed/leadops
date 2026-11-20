import hashlib
import sqlite3
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest
from pydantic import ValidationError

from leadops.actions import store
from leadops.actions.authorization import (
    MAX_APPROVAL_TTL,
    AuthorizationError,
    AuthorizationService,
    Reviewer,
    verify_grant,
)
from leadops.actions.envelope import canonical_json, payload_hash
from leadops.config import ApprovalSettings

from action_factories import lead_envelope, task_envelope

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
TTL = timedelta(hours=24)
FAISA = Reviewer("faisa", "cli")
OTHER = Reviewer("ops.reviewer", "dashboard")


class Clock:
    def __init__(self, now: datetime = NOW) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "leadops.sqlite"


@pytest.fixture
def conn(db_path: Path) -> Iterator[sqlite3.Connection]:
    connection = store.connect(db_path)
    yield connection
    connection.close()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def service(conn: sqlite3.Connection, clock: Clock) -> AuthorizationService:
    return AuthorizationService(conn, ttl=TTL, clock=clock)


def propose(conn: sqlite3.Connection, envelope: Any = None) -> int:
    return store.insert_proposal(conn, envelope or lead_envelope(), actor="proposer", now=NOW)


def stored_hash(conn: sqlite3.Connection, row_id: int) -> str:
    return store.get_action(conn, row_id).payload_hash


def authorization_rows(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT count(*) FROM authorizations").fetchone()[0]


def to_retry_allowed(conn: sqlite3.Connection, row_id: int, now: datetime = NOW) -> None:
    store.claim(conn, row_id, now=now)
    store.transition(conn, row_id, ("executing",), "outcome_unknown", actor="executor", now=now)
    store.transition(conn, row_id, ("outcome_unknown",), "retry_allowed", actor="executor", now=now)


def store_condition_holds(conn: sqlite3.Connection, row_id: int, now: datetime) -> bool:
    """The valid-grant condition the store uses inside claim and consume."""
    return (
        conn.execute(
            f"""SELECT 1 FROM actions a JOIN authorizations g ON {store._valid_grant("a", "g")}
                WHERE a.row_id = :row_id""",
            {"row_id": row_id, "now": store.timestamp(now)},
        ).fetchone()
        is not None
    )


def raw_update(db_path: Path, sql: str, params: tuple) -> None:
    """Change a row behind the application's back, as tampering with the file would."""
    raw = sqlite3.connect(db_path)
    raw.execute("DROP TRIGGER actions_immutable")
    raw.execute(sql, params)
    raw.commit()
    raw.close()


def run_concurrently(count: int, task: Callable[[int], Any]) -> list[Any]:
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


def refused(code: str) -> Any:
    return pytest.raises(AuthorizationError, match=f": {code}$")


# Configuration and inputs


def test_ttl_is_positive_and_at_most_24_hours(conn: sqlite3.Connection) -> None:
    assert MAX_APPROVAL_TTL == timedelta(hours=24)
    AuthorizationService(conn, ttl=timedelta(hours=24))
    for ttl in (timedelta(0), timedelta(seconds=-1), timedelta(hours=24, seconds=1)):
        with pytest.raises(ValueError):
            AuthorizationService(conn, ttl=ttl)


def test_ttl_comes_from_settings(conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch) -> None:
    assert ApprovalSettings().approval_ttl_hours == 24
    monkeypatch.setenv("LEADOPS_APPROVAL_TTL_HOURS", "6")
    service = AuthorizationService.from_settings(conn, ApprovalSettings())
    row_id = propose(conn)
    grant = service.grant(row_id, stored_hash(conn, row_id), FAISA)
    created = datetime.fromisoformat(grant.created_at)
    assert datetime.fromisoformat(grant.expires_at) - created == timedelta(hours=6)


@pytest.mark.parametrize("value", ["0", "25", "-1", "abc"])
def test_settings_reject_a_ttl_outside_1_to_24_hours(
    monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    monkeypatch.setenv("LEADOPS_APPROVAL_TTL_HOURS", value)
    with pytest.raises(ValidationError):
        ApprovalSettings()


@pytest.mark.parametrize(
    ("reviewer_id", "interface"),
    [
        ("faisa@example.com", "cli"),
        ("", "cli"),
        ("two words", "cli"),
        ("x" * 65, "cli"),
        ("policy:rule", "cli"),
        ("faisa", "api"),
        ("faisa", "policy"),
    ],
)
def test_reviewer_must_be_a_named_person_on_a_known_interface(
    reviewer_id: str, interface: str
) -> None:
    with pytest.raises(ValueError):
        Reviewer(reviewer_id, interface)  # type: ignore[arg-type]


def test_the_service_has_no_way_to_record_a_non_human_decision(
    service: AuthorizationService,
) -> None:
    public = {name for name in dir(service) if not name.startswith("_")}
    assert public == {"from_settings", "review", "grant", "deny", "revoke"}


# Review


def test_review_shows_the_exact_stored_text_and_hash(
    conn: sqlite3.Connection, service: AuthorizationService
) -> None:
    envelope = lead_envelope()
    row_id = propose(conn, envelope)
    item = service.review(row_id)
    assert item.action.canonical_payload == canonical_json(envelope)
    assert item.action.payload_hash == payload_hash(envelope)
    assert item.envelope == envelope
    assert item.grant is None
    service.grant(row_id, item.action.payload_hash, FAISA)
    assert service.review(row_id).grant is not None


def test_review_of_a_missing_action(service: AuthorizationService) -> None:
    with refused("not_found"):
        service.review(999)


# Grants bound to the stored hash


def test_grant_binds_the_exact_hash_and_expires_after_24_hours(
    conn: sqlite3.Connection, service: AuthorizationService
) -> None:
    row_id = propose(conn)
    digest = stored_hash(conn, row_id)
    grant = service.grant(row_id, digest, FAISA)
    assert (grant.authorizer_type, grant.authorizer_id, grant.interface) == (
        "human",
        "faisa",
        "cli",
    )
    assert grant.expires_at == store.timestamp(NOW + TTL)
    assert store.get_action(conn, row_id).status == "approved"
    assert verify_grant(conn, row_id, digest, now=NOW) == grant


@pytest.mark.parametrize(
    "presented",
    [
        lambda digest: digest[:12],
        lambda digest: digest.upper(),
        lambda digest: digest[:-1] + ("0" if digest[-1] != "0" else "1"),
        lambda digest: "",
        lambda digest: " " + digest,
        lambda digest: hashlib.sha256(b"something else").hexdigest(),
    ],
    ids=["prefix", "uppercase", "one-character", "empty", "padded", "other"],
)
def test_grant_refuses_any_hash_but_the_stored_one(
    conn: sqlite3.Connection, service: AuthorizationService, presented: Callable[[str], str]
) -> None:
    row_id = propose(conn)
    with refused("hash_mismatch"):
        service.grant(row_id, presented(stored_hash(conn, row_id)), FAISA)
    assert store.get_action(conn, row_id).status == "proposed"
    assert authorization_rows(conn) == 0


def test_another_versions_hash_cannot_authorize_this_version(
    conn: sqlite3.Connection, service: AuthorizationService
) -> None:
    action_id = uuid4()
    old = propose(conn, lead_envelope(action_id))
    old_hash = stored_hash(conn, old)
    new = store.supersede(
        conn,
        old,
        lead_envelope(action_id, version=2, company="Fjord Bakeri AS"),
        actor="human:faisa",
        now=NOW,
    )
    with refused("hash_mismatch"):
        service.grant(new, old_hash, FAISA)
    with refused("wrong_status"):
        service.grant(old, old_hash, FAISA)
    assert authorization_rows(conn) == 0


def test_a_reviewer_who_saw_an_old_version_cannot_approve_after_an_edit(
    conn: sqlite3.Connection, service: AuthorizationService
) -> None:
    action_id = uuid4()
    old = propose(conn, lead_envelope(action_id))
    shown = service.review(old).action.payload_hash
    service.grant(old, shown, FAISA)
    new = store.supersede(
        conn, old, lead_envelope(action_id, version=2), actor="human:faisa", now=NOW
    )
    with refused("hash_mismatch"):
        verify_grant(conn, new, shown, now=NOW)
    with refused("no_grant"):
        verify_grant(conn, new, stored_hash(conn, new), now=NOW)


# Tampering with stored rows


def test_tampered_canonical_text_is_detected(
    db_path: Path, conn: sqlite3.Connection, service: AuthorizationService
) -> None:
    row_id = propose(conn)
    digest = stored_hash(conn, row_id)
    service.grant(row_id, digest, FAISA)
    text = store.get_action(conn, row_id).canonical_payload
    raw_update(
        db_path,
        "UPDATE actions SET canonical_payload = ? WHERE row_id = ?",
        (text.replace("Fjord Bakeri", "Other Company"), row_id),
    )
    for check in (
        lambda: service.review(row_id),
        lambda: verify_grant(conn, row_id, digest, now=NOW),
        lambda: service.revoke(row_id, digest, FAISA),
    ):
        with refused("integrity_failure"):
            check()


def test_consistently_rewritten_text_and_hash_lose_their_grant(
    db_path: Path, conn: sqlite3.Connection, service: AuthorizationService
) -> None:
    action_id = uuid4()
    row_id = propose(conn, lead_envelope(action_id))
    service.grant(row_id, stored_hash(conn, row_id), FAISA)
    forged = lead_envelope(action_id, allow_duplicate_save=True)
    raw_update(
        db_path,
        "UPDATE actions SET canonical_payload = ?, payload_hash = ? WHERE row_id = ?",
        (canonical_json(forged), payload_hash(forged), row_id),
    )
    with refused("hash_mismatch"):
        verify_grant(conn, row_id, payload_hash(forged), now=NOW)
    assert not store_condition_holds(conn, row_id, NOW)
    with pytest.raises(store.StateConflict):
        store.claim(conn, row_id, now=NOW)


def test_text_of_another_action_is_detected(
    db_path: Path, conn: sqlite3.Connection, service: AuthorizationService
) -> None:
    row_id = propose(conn)
    other = lead_envelope()
    raw_update(
        db_path,
        "UPDATE actions SET canonical_payload = ?, payload_hash = ? WHERE row_id = ?",
        (canonical_json(other), payload_hash(other), row_id),
    )
    with refused("integrity_failure"):
        service.grant(row_id, payload_hash(other), FAISA)


def test_non_canonical_stored_text_is_detected(
    db_path: Path, conn: sqlite3.Connection, service: AuthorizationService
) -> None:
    row_id = propose(conn)
    text = store.get_action(conn, row_id).canonical_payload + " "
    raw_update(
        db_path,
        "UPDATE actions SET canonical_payload = ?, payload_hash = ? WHERE row_id = ?",
        (text, hashlib.sha256(text.encode()).hexdigest(), row_id),
    )
    with refused("integrity_failure"):
        service.review(row_id)


# Status rules


def test_second_grant_is_refused(conn: sqlite3.Connection, service: AuthorizationService) -> None:
    row_id = propose(conn)
    service.grant(row_id, stored_hash(conn, row_id), FAISA)
    with refused("wrong_status"):
        service.grant(row_id, stored_hash(conn, row_id), OTHER)
    assert authorization_rows(conn) == 1


@pytest.mark.parametrize("status", ["executing", "succeeded", "outcome_unknown", "needs_review"])
def test_grant_is_refused_once_execution_started(
    conn: sqlite3.Connection, service: AuthorizationService, status: str
) -> None:
    row_id = propose(conn)
    service.grant(row_id, stored_hash(conn, row_id), FAISA)
    store.claim(conn, row_id, now=NOW)
    if status != "executing":
        store.transition(conn, row_id, ("executing",), status, actor="executor", now=NOW)  # type: ignore[arg-type]
    rows = authorization_rows(conn)
    with refused("wrong_status"):
        service.grant(row_id, stored_hash(conn, row_id), FAISA)
    with refused("wrong_status"):
        service.revoke(row_id, stored_hash(conn, row_id), FAISA)
    with refused("wrong_status"):
        service.deny(row_id, stored_hash(conn, row_id), FAISA)
    assert authorization_rows(conn) == rows


def test_deny_rejects_a_proposal(conn: sqlite3.Connection, service: AuthorizationService) -> None:
    row_id = propose(conn)
    digest = stored_hash(conn, row_id)
    service.deny(row_id, digest, FAISA)
    assert store.get_action(conn, row_id).status == "rejected"
    with refused("denied"):
        verify_grant(conn, row_id, digest, now=NOW)
    with refused("wrong_status"):
        service.grant(row_id, digest, FAISA)
    with refused("wrong_status"):
        service.deny(row_id, digest, FAISA)
    assert authorization_rows(conn) == 1


def test_deny_needs_the_shown_hash(conn: sqlite3.Connection, service: AuthorizationService) -> None:
    row_id = propose(conn)
    with refused("hash_mismatch"):
        service.deny(row_id, "0" * 64, FAISA)
    assert store.get_action(conn, row_id).status == "proposed"


def test_an_approval_is_withdrawn_by_revoke_not_deny(
    conn: sqlite3.Connection, service: AuthorizationService
) -> None:
    row_id = propose(conn)
    digest = stored_hash(conn, row_id)
    service.grant(row_id, digest, FAISA)
    with refused("wrong_status"):
        service.deny(row_id, digest, FAISA)
    service.revoke(row_id, digest, OTHER)
    assert store.get_action(conn, row_id).status == "rejected"
    with refused("revoked"):
        verify_grant(conn, row_id, digest, now=NOW)
    with pytest.raises(store.StateConflict):
        store.claim(conn, row_id, now=NOW)
    with refused("wrong_status"):
        service.revoke(row_id, digest, OTHER)


def test_revoke_of_an_action_allowed_to_retry(
    conn: sqlite3.Connection, service: AuthorizationService
) -> None:
    row_id = propose(conn)
    digest = stored_hash(conn, row_id)
    service.grant(row_id, digest, FAISA)
    to_retry_allowed(conn, row_id)
    service.revoke(row_id, digest, FAISA)
    assert store.get_action(conn, row_id).status == "rejected"
    with pytest.raises(store.StateConflict):
        store.claim(conn, row_id, now=NOW)


def test_revoke_needs_the_shown_hash(
    conn: sqlite3.Connection, service: AuthorizationService
) -> None:
    row_id = propose(conn)
    service.grant(row_id, stored_hash(conn, row_id), FAISA)
    with refused("hash_mismatch"):
        service.revoke(row_id, "f" * 64, FAISA)
    assert store.get_action(conn, row_id).status == "approved"


# Expiry (G27)


def test_grant_expires_after_the_ttl(
    conn: sqlite3.Connection, service: AuthorizationService
) -> None:
    row_id = propose(conn)
    digest = stored_hash(conn, row_id)
    service.grant(row_id, digest, FAISA)
    verify_grant(conn, row_id, digest, now=NOW + TTL - timedelta(microseconds=1))
    for moment in (NOW + TTL, NOW + TTL + timedelta(days=3)):
        with refused("expired"):
            verify_grant(conn, row_id, digest, now=moment)
        with pytest.raises(store.StateConflict):
            store.claim(conn, row_id, now=moment)


def test_an_expired_approval_can_be_granted_again(
    conn: sqlite3.Connection, service: AuthorizationService, clock: Clock
) -> None:
    row_id = propose(conn)
    digest = stored_hash(conn, row_id)
    service.grant(row_id, digest, FAISA)
    clock.now = NOW + TTL + timedelta(hours=1)
    assert store.expire_approvals(conn, now=clock.now) == [row_id]
    grant = service.grant(row_id, digest, FAISA)
    assert grant.expires_at == store.timestamp(clock.now + TTL)
    assert store.get_action(conn, row_id).status == "approved"
    store.claim(conn, row_id, now=clock.now)


def test_a_retry_needs_a_fresh_grant_only_after_expiry(
    conn: sqlite3.Connection, service: AuthorizationService, clock: Clock
) -> None:
    row_id = propose(conn)
    digest = stored_hash(conn, row_id)
    service.grant(row_id, digest, FAISA)
    to_retry_allowed(conn, row_id)
    with refused("already_granted"):
        service.grant(row_id, digest, FAISA)
    clock.now = NOW + TTL + timedelta(minutes=5)
    with pytest.raises(store.StateConflict):
        store.claim(conn, row_id, now=clock.now)
    service.grant(row_id, digest, FAISA)
    assert store.get_action(conn, row_id).status == "retry_allowed"
    assert store.claim(conn, row_id, now=clock.now).attempt == 2


# Verification


def test_verify_grant_reasons(conn: sqlite3.Connection, service: AuthorizationService) -> None:
    row_id = propose(conn)
    digest = stored_hash(conn, row_id)
    with refused("no_grant"):
        verify_grant(conn, row_id, digest, now=NOW)
    with refused("not_found"):
        verify_grant(conn, 999, digest, now=NOW)
    service.grant(row_id, digest, FAISA)
    with refused("hash_mismatch"):
        verify_grant(conn, row_id, "0" * 64, now=NOW)


def test_verify_grant_works_on_a_read_only_connection(
    db_path: Path, conn: sqlite3.Connection, service: AuthorizationService
) -> None:
    row_id = propose(conn)
    digest = stored_hash(conn, row_id)
    grant = service.grant(row_id, digest, FAISA)
    readonly = store.open_readonly(db_path)
    try:
        assert verify_grant(readonly, row_id, digest, now=NOW) == grant
    finally:
        readonly.close()


def test_a_non_human_grant_is_refused_by_verification(
    conn: sqlite3.Connection,
) -> None:
    row_id = propose(conn)
    digest = stored_hash(conn, row_id)
    conn.execute("PRAGMA ignore_check_constraints = ON")
    conn.execute(
        """INSERT INTO authorizations (action_row, payload_hash, decision, authorizer_type,
               authorizer_id, interface, created_at, expires_at)
           VALUES (?, ?, 'grant', 'policy', 'rule-1', 'cli', ?, ?)""",
        (row_id, digest, store.timestamp(NOW), store.timestamp(NOW + TTL)),
    )
    conn.execute("PRAGMA ignore_check_constraints = OFF")
    with refused("authorizer_type_disabled"):
        verify_grant(conn, row_id, digest, now=NOW)
    assert not store_condition_holds(conn, row_id, NOW)


def test_verification_agrees_with_the_store_condition(
    conn: sqlite3.Connection, service: AuthorizationService, clock: Clock
) -> None:
    rows: list[int] = []
    for index in range(7):
        row_id = propose(conn, lead_envelope(enquiry_id=f"enquiry-{index}"))
        rows.append(row_id)
    digests = [stored_hash(conn, row_id) for row_id in rows]
    # 0 proposed; 1 approved; 2 denied; 3 revoked; 4 approved then retry_allowed;
    # 5 retry_allowed and granted again after expiry; 6 approved late in the window.
    service.grant(rows[1], digests[1], FAISA)
    service.deny(rows[2], digests[2], FAISA)
    service.grant(rows[3], digests[3], FAISA)
    service.revoke(rows[3], digests[3], FAISA)
    service.grant(rows[4], digests[4], FAISA)
    to_retry_allowed(conn, rows[4])
    service.grant(rows[5], digests[5], FAISA)
    to_retry_allowed(conn, rows[5])
    clock.now = NOW + timedelta(hours=20)
    service.grant(rows[6], digests[6], FAISA)
    clock.now = NOW + TTL + timedelta(hours=1)
    service.grant(rows[5], digests[5], FAISA)
    for moment in (NOW, NOW + timedelta(hours=23), NOW + TTL, NOW + TTL + timedelta(hours=2)):
        for row_id, digest in zip(rows, digests, strict=True):
            try:
                verify_grant(conn, row_id, digest, now=moment)
                verified = True
            except AuthorizationError:
                verified = False
            assert verified == store_condition_holds(conn, row_id, moment), (row_id, moment)


# Concurrency


def test_concurrent_grants_record_exactly_one(db_path: Path) -> None:
    setup = store.connect(db_path)
    row_id = propose(setup)
    digest = stored_hash(setup, row_id)

    def attempt(index: int) -> Any:
        connection = store.connect(db_path)
        try:
            service = AuthorizationService(connection, ttl=TTL, clock=Clock())
            return service.grant(row_id, digest, Reviewer(f"reviewer-{index}", "cli"))
        finally:
            connection.close()

    results = run_concurrently(6, attempt)
    errors = [result for result in results if isinstance(result, AuthorizationError)]
    assert len(errors) == 5
    assert {error.code for error in errors} == {"wrong_status"}
    assert authorization_rows(setup) == 1
    setup.close()


def test_concurrent_grant_and_deny_record_exactly_one_decision(db_path: Path) -> None:
    setup = store.connect(db_path)
    for round_number in range(10):
        row_id = propose(setup, lead_envelope(enquiry_id=f"race-{round_number}"))
        digest = stored_hash(setup, row_id)

        def act(index: int, row_id: int = row_id, digest: str = digest) -> str:
            connection = store.connect(db_path)
            try:
                service = AuthorizationService(connection, ttl=TTL, clock=Clock())
                if index == 0:
                    service.grant(row_id, digest, FAISA)
                    return "grant"
                service.deny(row_id, digest, OTHER)
                return "deny"
            finally:
                connection.close()

        results = run_concurrently(2, act)
        winners = [result for result in results if isinstance(result, str)]
        assert len(winners) == 1, results
        decisions = [
            decision
            for (decision,) in setup.execute(
                "SELECT decision FROM authorizations WHERE action_row = ?", (row_id,)
            )
        ]
        assert decisions == winners
        expected = "approved" if winners == ["grant"] else "rejected"
        assert store.get_action(setup, row_id).status == expected
    setup.close()


def test_concurrent_retry_grants_record_exactly_one(db_path: Path) -> None:
    setup = store.connect(db_path)
    row_id = propose(setup)
    digest = stored_hash(setup, row_id)
    AuthorizationService(setup, ttl=TTL, clock=Clock()).grant(row_id, digest, FAISA)
    to_retry_allowed(setup, row_id)
    later = NOW + TTL + timedelta(hours=1)

    def attempt(index: int) -> Any:
        connection = store.connect(db_path)
        try:
            service = AuthorizationService(connection, ttl=TTL, clock=Clock(later))
            return service.grant(row_id, digest, Reviewer(f"reviewer-{index}", "cli"))
        finally:
            connection.close()

    results = run_concurrently(6, attempt)
    assert sum(not isinstance(result, Exception) for result in results) == 1
    assert authorization_rows(setup) == 2
    setup.close()


# Audit consistency


def test_every_decision_matches_its_audit_event(
    conn: sqlite3.Connection, service: AuthorizationService, clock: Clock
) -> None:
    first = propose(conn, lead_envelope(enquiry_id="audit-1"))
    second = propose(conn, lead_envelope(enquiry_id="audit-2"))
    third = propose(conn, task_envelope(enquiry_id="audit-3"))
    service.grant(first, stored_hash(conn, first), FAISA)
    service.deny(second, stored_hash(conn, second), OTHER)
    clock.now = NOW + timedelta(minutes=5)
    service.grant(third, stored_hash(conn, third), OTHER)
    service.revoke(third, stored_hash(conn, third), FAISA)
    # Failed decisions leave nothing behind.
    with pytest.raises(AuthorizationError):
        service.grant(second, stored_hash(conn, second), FAISA)
    with pytest.raises(AuthorizationError):
        service.deny(first, "0" * 64, FAISA)

    decisions = list(
        conn.execute(
            """SELECT action_row, decision, 'human:' || authorizer_id, created_at
               FROM authorizations ORDER BY authorization_id"""
        )
    )
    expected_status = {"grant": "approved", "deny": "rejected", "revoke": "rejected"}
    events = list(
        conn.execute(
            """SELECT action_row, to_status, actor, at FROM action_events
               WHERE actor LIKE 'human:%' ORDER BY event_id"""
        )
    )
    assert [
        (row_id, expected_status[decision], actor, at) for row_id, decision, actor, at in decisions
    ] == events
    assert len(decisions) == 4


def test_audit_holds_reviewer_ids_and_no_customer_data(
    conn: sqlite3.Connection, service: AuthorizationService
) -> None:
    row_id = propose(conn)
    service.grant(row_id, stored_hash(conn, row_id), FAISA)
    audit = "\n".join(str(row) for row in conn.execute("SELECT * FROM authorizations"))
    audit += "\n".join(str(row) for row in conn.execute("SELECT * FROM action_events"))
    assert "faisa" in audit
    for text in ("@", "Fjord", "Kari", "Nordmann"):
        assert text not in audit
