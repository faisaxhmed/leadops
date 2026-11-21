import logging
import sqlite3
import threading
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import anyio
import httpx
import pytest

from leadops.actions import gate as gate_module
from leadops.actions import store
from leadops.actions.authorization import AuthorizationService, Reviewer
from leadops.actions.envelope import (
    ENVELOPE_SCHEMA,
    BasisSearch,
    CrmBasis,
    LeadAction,
    LeadRef,
    RecordRef,
    TaskAction,
    TaskPayload,
    TaskTarget,
    canonical_json,
    lead_key,
    payload_hash,
    task_key,
)
from leadops.actions.gate import Gate, eligibility_problem, lead_fields
from leadops.config import Settings
from leadops.integrations.salesforce_adapter import (
    SalesforceAdapter,
    SalesforceAPIError,
    SalesforceWriteFailed,
    SalesforceWriteUncertain,
)
from leadops.mcp_client import discover_tools, server_parameters
from leadops.mcp_servers import crm_server

from action_factories import ENQUIRY_ID, lead_envelope, task_envelope
from fake_crm import SECRET_MESSAGE, Clock, FakeSalesforce, Searches

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
TTL = timedelta(hours=24)
REVIEWER = Reviewer("faisa", "cli")
CONTACT_ID = "003jV000004XyZaQAK"
OTHER_CONTACT_ID = "003jV000004XyZbQAK"
READ_TOOLS = {"search_crm", "get_crm_record", "get_crm_activity"}
WRITE_TOOLS = {"create_lead", "create_followup_task", "reconcile_action"}


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "leadops.db"


@pytest.fixture
def conn(db_path: Path) -> Iterator[sqlite3.Connection]:
    connection = store.connect(db_path)
    yield connection
    connection.close()


@pytest.fixture
def sf() -> FakeSalesforce:
    return FakeSalesforce()


@pytest.fixture
def searches() -> Searches:
    return Searches()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def make_gate(
    db_path: Path, conn: sqlite3.Connection, sf: FakeSalesforce, searches: Searches, clock: Clock
) -> Iterator[Callable[[], Gate]]:
    opened: list[sqlite3.Connection] = []

    def build() -> Gate:
        readonly, consumer = crm_server.open_store(db_path)
        opened.extend((readonly, consumer))
        return Gate(readonly, consumer, lambda: sf, searches, clock)

    yield build
    for connection in opened:
        connection.close()


@pytest.fixture
def gate(make_gate: Callable[[], Gate]) -> Gate:
    return make_gate()


def approve(conn: sqlite3.Connection, row_id: int, now: datetime = NOW) -> None:
    service = AuthorizationService(conn, ttl=TTL, clock=lambda: now)
    service.grant(row_id, store.get_action(conn, row_id).payload_hash, REVIEWER)


def claimed(
    conn: sqlite3.Connection, envelope: Any = None, depends_on: int | None = None
) -> tuple[int, store.Claim, str]:
    envelope = envelope or lead_envelope()
    row_id = store.insert_proposal(conn, envelope, actor="proposer", now=NOW, depends_on=depends_on)
    approve(conn, row_id)
    claim = store.claim(conn, row_id, now=NOW)
    return row_id, claim, store.get_action(conn, row_id).payload_hash


def run(gate: Gate, kind: str, claim: store.Claim, digest: str) -> gate_module.ExecutionResult:
    return gate.execute(kind, claim.execution_id, claim.token, digest)  # type: ignore[arg-type]


def execution_row(conn: sqlite3.Connection, claim: store.Claim) -> tuple:
    return conn.execute(
        "SELECT consumed_at IS NOT NULL, voided_at IS NOT NULL, outcome, sf_record_id, "
        "sf_error_code FROM executions WHERE execution_id = ?",
        (claim.execution_id,),
    ).fetchone()


def succeeded_lead(conn: sqlite3.Connection, gate: Gate) -> int:
    row_id, claim, digest = claimed(conn)
    assert run(gate, "crm.create_lead", claim, digest).status == "succeeded"
    store.transition(conn, row_id, ("executing",), "succeeded", actor="executor", now=NOW)
    return row_id


def new_lead_task() -> TaskAction:
    return task_envelope()


def exact_match_task(*candidates: str, who: str = CONTACT_ID) -> TaskAction:
    action_id = uuid4()
    return TaskAction(
        schema_version=ENVELOPE_SCHEMA,
        action_id=action_id,
        version=1,
        enquiry_id=ENQUIRY_ID,
        basis=CrmBasis(
            duplicate_status="exact_match",
            searches=(BasisSearch(criterion="email", value="kari@fjordbakeri.no"),),
            candidate_ids=candidates or (CONTACT_ID,),
        ),
        review_flags=(),
        kind="crm.create_followup_task",
        target=TaskTarget(
            sobject="Task", key_field="LeadOps_Action_Key__c", key=task_key(action_id)
        ),
        payload=TaskPayload(
            who=RecordRef(record_id=who),
            subject="Follow up: office cleaning enquiry",
            priority="High",
            status="Not Started",
        ),
    )


def tamper(db_path: Path, sql: str, params: tuple) -> None:
    raw = sqlite3.connect(db_path)
    raw.execute("DROP TRIGGER actions_immutable")
    raw.execute(sql, params)
    raw.commit()
    raw.close()


# Successful writes use only the stored payload


def test_lead_is_created_from_the_stored_envelope(
    conn: sqlite3.Connection, gate: Gate, sf: FakeSalesforce
) -> None:
    envelope = lead_envelope(first_name=None, allow_duplicate_save=True)
    row_id, claim, digest = claimed(conn, envelope)
    result = run(gate, "crm.create_lead", claim, digest)
    assert result.status == "succeeded"
    assert result.code is None
    ((sobject, fields, allow),) = sf.posts
    assert (sobject, allow) == ("Lead", True)
    assert fields == lead_fields(envelope)
    assert "FirstName" not in fields
    assert fields["LeadOps_Key__c"] == lead_key(ENQUIRY_ID)
    assert execution_row(conn, claim) == (1, 0, "succeeded", result.record_id, None)


def test_task_for_a_new_lead_resolves_who_by_the_lead_key(
    conn: sqlite3.Connection, gate: Gate, sf: FakeSalesforce
) -> None:
    lead_row = succeeded_lead(conn, gate)
    lead_id = sf.records["Lead"][0]["Id"]
    task = new_lead_task()
    _, claim, digest = claimed(conn, task, depends_on=lead_row)
    result = run(gate, "crm.create_followup_task", claim, digest)
    assert result.status == "succeeded", result
    sobject, fields, allow = sf.posts[-1]
    assert (sobject, allow, fields["WhoId"]) == ("Task", False, lead_id)
    assert fields["LeadOps_Action_Key__c"] == task_key(task.action_id)


def test_task_for_an_exact_match_targets_the_matched_contact(
    conn: sqlite3.Connection, gate: Gate, sf: FakeSalesforce, searches: Searches
) -> None:
    sf.people.add(CONTACT_ID)
    searches.results[("email", "kari@fjordbakeri.no")] = [CONTACT_ID]
    _, claim, digest = claimed(conn, exact_match_task())
    assert run(gate, "crm.create_followup_task", claim, digest).status == "succeeded"
    assert sf.posts[-1][1]["WhoId"] == CONTACT_ID


# Refusals before consumption: nothing consumed, nothing posted


def assert_refused(
    result: gate_module.ExecutionResult,
    code: str,
    sf: FakeSalesforce,
    conn: sqlite3.Connection | None = None,
    claim: store.Claim | None = None,
) -> None:
    assert (result.status, result.code) == ("refused", code)
    assert sf.posts == []
    if conn is not None and claim is not None:
        consumed, _, outcome, _, _ = execution_row(conn, claim)
        assert (consumed, outcome) == (0, None)


@pytest.mark.parametrize(
    ("execution_id", "token", "digest"),
    [
        ("not-hex", "token", "0" * 64),
        ("0" * 32, "", "0" * 64),
        ("0" * 32, "t" * 129, "0" * 64),
        ("0" * 32, "token", "0" * 63),
        ("0" * 32, "token", "G" * 64),
    ],
)
def test_malformed_arguments_are_refused(
    gate: Gate, sf: FakeSalesforce, execution_id: str, token: str, digest: str
) -> None:
    result = gate.execute("crm.create_lead", execution_id, token, digest)
    assert_refused(result, "invalid_arguments", sf)


def test_unknown_execution_is_refused(gate: Gate, sf: FakeSalesforce) -> None:
    assert_refused(
        gate.execute("crm.create_lead", "0" * 32, "t", "0" * 64), "unknown_execution", sf
    )


def test_wrong_claim_token_is_refused(conn: sqlite3.Connection, gate: Gate, sf) -> None:
    _, claim, digest = claimed(conn)
    result = gate.execute("crm.create_lead", claim.execution_id, "forged-token", digest)
    assert_refused(result, "invalid_claim", sf, conn, claim)


def test_voided_execution_is_refused(conn: sqlite3.Connection, gate: Gate, sf) -> None:
    _, claim, digest = claimed(conn)
    assert store.void(conn, claim.execution_id, now=NOW)
    assert_refused(run(gate, "crm.create_lead", claim, digest), "voided", sf)


def test_replay_after_success_is_refused(
    conn: sqlite3.Connection, gate: Gate, sf: FakeSalesforce
) -> None:
    _, claim, digest = claimed(conn)
    assert run(gate, "crm.create_lead", claim, digest).status == "succeeded"
    result = run(gate, "crm.create_lead", claim, digest)
    assert (result.status, result.code) == ("refused", "already_consumed")
    assert len(sf.posts) == 1


def test_tampered_stored_payload_is_refused(
    db_path: Path, conn: sqlite3.Connection, gate: Gate, sf
) -> None:
    row_id, claim, digest = claimed(conn)
    text = store.get_action(conn, row_id).canonical_payload
    tamper(
        db_path,
        "UPDATE actions SET canonical_payload = ? WHERE row_id = ?",
        (text.replace("Fjord Bakeri", "Evil Corp"), row_id),
    )
    assert_refused(
        run(gate, "crm.create_lead", claim, digest), "integrity_failure", sf, conn, claim
    )


def test_consistently_rewritten_payload_has_no_grant(
    db_path: Path, conn: sqlite3.Connection, gate: Gate, sf
) -> None:
    action_id = uuid4()
    row_id, claim, _ = claimed(conn, lead_envelope(action_id))
    forged = lead_envelope(action_id, allow_duplicate_save=True)
    tamper(
        db_path,
        "UPDATE actions SET canonical_payload = ?, payload_hash = ? WHERE row_id = ?",
        (canonical_json(forged), payload_hash(forged), row_id),
    )
    result = run(gate, "crm.create_lead", claim, payload_hash(forged))
    assert_refused(result, "hash_mismatch", sf, conn, claim)


def test_presented_hash_must_match(conn: sqlite3.Connection, gate: Gate, sf) -> None:
    _, claim, digest = claimed(conn)
    other = "f" * 64 if digest != "f" * 64 else "e" * 64
    assert_refused(run(gate, "crm.create_lead", claim, other), "hash_mismatch", sf, conn, claim)


def test_tool_kind_must_match_the_action(conn: sqlite3.Connection, gate: Gate, sf) -> None:
    _, claim, digest = claimed(conn)
    result = run(gate, "crm.create_followup_task", claim, digest)
    assert_refused(result, "kind_mismatch", sf, conn, claim)


def test_action_must_still_be_executing(conn: sqlite3.Connection, gate: Gate, sf) -> None:
    row_id, claim, digest = claimed(conn)
    store.transition(conn, row_id, ("executing",), "outcome_unknown", actor="executor", now=NOW)
    assert_refused(run(gate, "crm.create_lead", claim, digest), "not_executing", sf, conn, claim)


def test_an_earlier_attempts_execution_is_stale(conn: sqlite3.Connection, gate: Gate, sf) -> None:
    row_id, first, digest = claimed(conn)
    store.transition(conn, row_id, ("executing",), "outcome_unknown", actor="executor", now=NOW)
    store.transition(conn, row_id, ("outcome_unknown",), "retry_allowed", actor="e", now=NOW)
    store.claim(conn, row_id, now=NOW)
    assert_refused(run(gate, "crm.create_lead", first, digest), "stale_attempt", sf, conn, first)


def test_expired_authorization_is_refused(
    conn: sqlite3.Connection, gate: Gate, sf, clock: Clock
) -> None:
    _, claim, digest = claimed(conn)
    clock.now = NOW + TTL
    assert_refused(run(gate, "crm.create_lead", claim, digest), "expired", sf, conn, claim)


def test_revoked_authorization_is_refused(conn: sqlite3.Connection, gate: Gate, sf) -> None:
    row_id, claim, digest = claimed(conn)
    # A revocation recorded after the claim (revoke() itself refuses executing actions).
    conn.execute(
        """INSERT INTO authorizations (action_row, payload_hash, decision, authorizer_type,
               authorizer_id, interface, created_at)
           VALUES (?, ?, 'revoke', 'human', 'faisa', 'cli', ?)""",
        (row_id, digest, store.timestamp(NOW)),
    )
    assert_refused(run(gate, "crm.create_lead", claim, digest), "revoked", sf, conn, claim)


def test_task_without_its_lead_dependency_is_refused(
    conn: sqlite3.Connection, gate: Gate, sf
) -> None:
    _, claim, digest = claimed(conn, new_lead_task())
    result = run(gate, "crm.create_followup_task", claim, digest)
    assert_refused(result, "dependency_not_met", sf, conn, claim)


def test_task_writes_are_blocked_until_the_key_is_unique(
    conn: sqlite3.Connection, gate: Gate, sf: FakeSalesforce
) -> None:
    sf.unique["Task"] = False
    sf.people.add(CONTACT_ID)
    _, claim, digest = claimed(conn, exact_match_task())
    result = run(gate, "crm.create_followup_task", claim, digest)
    assert_refused(result, "key_field_not_unique", sf, conn, claim)


def test_key_check_failure_is_refused(conn: sqlite3.Connection, gate: Gate, sf) -> None:
    sf.key_check_error = SalesforceAPIError(None, "TIMEOUT", SECRET_MESSAGE)
    _, claim, digest = claimed(conn)
    assert_refused(run(gate, "crm.create_lead", claim, digest), "crm_unavailable", sf, conn, claim)


# Business eligibility is re-checked at execution, not taken from envelope validation


def _unvalidated(envelope: LeadAction | TaskAction, **changes: Any) -> Any:
    return envelope.model_construct(**{**dict(envelope), **changes})


def test_eligibility_rules_hold_without_envelope_validation(conn: sqlite3.Connection) -> None:
    lead = lead_envelope()
    row = store.get_action(conn, store.insert_proposal(conn, lead, actor="p", now=NOW))
    exact = CrmBasis.model_construct(
        duplicate_status="exact_match", searches=lead.basis.searches, candidate_ids=(CONTACT_ID,)
    )
    no_search = CrmBasis.model_construct(duplicate_status="no_match", searches=(), candidate_ids=())
    assert eligibility_problem(conn, row, lead) is None
    for changed, code in [
        (_unvalidated(lead, basis=exact), "ineligible_basis"),
        (_unvalidated(lead, basis=no_search), "ineligible_basis"),
        (
            _unvalidated(
                lead,
                target=lead.target.model_construct(
                    sobject="Lead", key_field="LeadOps_Key__c", key="gmail:other"
                ),
            ),
            "ineligible_key",
        ),
        (
            _unvalidated(
                lead, payload=lead.payload.model_construct(**{**dict(lead.payload), "company": ""})
            ),
            "ineligible_payload",
        ),
    ]:
        assert eligibility_problem(conn, row, changed) == code

    task = exact_match_task(CONTACT_ID)
    task_row = store.get_action(conn, store.insert_proposal(conn, task, actor="p", now=NOW))
    assert eligibility_problem(conn, task_row, task) is None
    for changed, code in [
        (
            _unvalidated(
                task,
                payload=task.payload.model_construct(
                    **{**dict(task.payload), "who": RecordRef(record_id=OTHER_CONTACT_ID)}
                ),
            ),
            "ineligible_target",
        ),
        (
            _unvalidated(
                task,
                payload=task.payload.model_construct(
                    **{**dict(task.payload), "who": LeadRef(lead_key=lead_key(ENQUIRY_ID))}
                ),
            ),
            "ineligible_target",
        ),
        (_unvalidated(task, review_flags=("name_split_suggested",)), "ineligible_payload"),
        (
            _unvalidated(
                task,
                target=task.target.model_construct(
                    sobject="Task", key_field="LeadOps_Action_Key__c", key="task:other"
                ),
            ),
            "ineligible_key",
        ),
    ]:
        assert eligibility_problem(conn, task_row, changed) == code


def test_ineligible_action_is_refused_before_consumption(
    conn: sqlite3.Connection, gate: Gate, sf, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, claim, digest = claimed(conn)
    monkeypatch.setattr(gate_module, "eligibility_problem", lambda *args: "ineligible_basis")
    result = run(gate, "crm.create_lead", claim, digest)
    assert_refused(result, "ineligible_basis", sf, conn, claim)


# Revalidation after consumption: consumed, not sent


def assert_not_sent(
    result: gate_module.ExecutionResult,
    code: str,
    sf: FakeSalesforce,
    conn: sqlite3.Connection,
    claim: store.Claim,
    posts: int = 0,
) -> None:
    assert (result.status, result.code) == ("not_sent", code)
    assert len(sf.posts) == posts
    assert execution_row(conn, claim)[:3] == (1, 0, "not_sent")


def test_lead_is_not_sent_when_the_key_already_exists(
    conn: sqlite3.Connection, gate: Gate, sf: FakeSalesforce
) -> None:
    sf.records["Lead"].append({"Id": "00QjV0000000000001", "LeadOps_Key__c": lead_key(ENQUIRY_ID)})
    _, claim, digest = claimed(conn)
    assert_not_sent(run(gate, "crm.create_lead", claim, digest), "key_exists", sf, conn, claim)


def test_lead_is_not_sent_when_a_duplicate_appeared(
    conn: sqlite3.Connection, gate: Gate, sf: FakeSalesforce, searches: Searches
) -> None:
    searches.results[("email", "kari@fjordbakeri.no")] = [CONTACT_ID]
    _, claim, digest = claimed(conn)
    assert_not_sent(run(gate, "crm.create_lead", claim, digest), "crm_changed", sf, conn, claim)
    assert searches.calls == [("email", "kari@fjordbakeri.no")]


def test_failed_revalidation_is_not_sent(
    conn: sqlite3.Connection, gate: Gate, sf: FakeSalesforce, searches: Searches
) -> None:
    searches.results[("email", "kari@fjordbakeri.no")] = None
    _, claim, digest = claimed(conn)
    result = run(gate, "crm.create_lead", claim, digest)
    assert_not_sent(result, "revalidation_failed", sf, conn, claim)


def test_key_lookup_failure_is_not_sent(conn: sqlite3.Connection, gate: Gate, sf) -> None:
    sf.find_error = SalesforceAPIError(None, "TIMEOUT", SECRET_MESSAGE)
    _, claim, digest = claimed(conn)
    result = run(gate, "crm.create_lead", claim, digest)
    assert_not_sent(result, "revalidation_failed", sf, conn, claim)


def test_task_is_not_sent_when_its_lead_is_missing_or_ambiguous(
    conn: sqlite3.Connection, gate: Gate, sf: FakeSalesforce
) -> None:
    lead_row = succeeded_lead(conn, gate)
    created = sf.records["Lead"].pop()
    _, claim, digest = claimed(conn, new_lead_task(), depends_on=lead_row)
    assert_not_sent(
        run(gate, "crm.create_followup_task", claim, digest), "target_missing", sf, conn, claim, 1
    )
    sf.records["Lead"].extend([created, {**created, "Id": "00QjV0000000000099"}])
    _, claim, digest = claimed(conn, new_lead_task(), depends_on=lead_row)
    assert_not_sent(
        run(gate, "crm.create_followup_task", claim, digest),
        "target_ambiguous",
        sf,
        conn,
        claim,
        1,
    )


def test_task_is_not_sent_when_the_matched_record_is_gone(
    conn: sqlite3.Connection, gate: Gate, sf: FakeSalesforce, searches: Searches
) -> None:
    searches.results[("email", "kari@fjordbakeri.no")] = [CONTACT_ID]
    _, claim, digest = claimed(conn, exact_match_task())
    result = run(gate, "crm.create_followup_task", claim, digest)
    assert_not_sent(result, "target_missing", sf, conn, claim)


def test_task_is_not_sent_when_the_matches_changed(
    conn: sqlite3.Connection, gate: Gate, sf: FakeSalesforce, searches: Searches
) -> None:
    sf.people.add(CONTACT_ID)
    searches.results[("email", "kari@fjordbakeri.no")] = [CONTACT_ID, OTHER_CONTACT_ID]
    _, claim, digest = claimed(conn, exact_match_task())
    result = run(gate, "crm.create_followup_task", claim, digest)
    assert_not_sent(result, "crm_changed", sf, conn, claim)


def test_new_lead_task_is_not_sent_when_another_record_appeared(
    conn: sqlite3.Connection, gate: Gate, sf: FakeSalesforce, searches: Searches
) -> None:
    lead_row = succeeded_lead(conn, gate)
    lead_id = sf.records["Lead"][0]["Id"]
    searches.results[("email", "kari@fjordbakeri.no")] = [lead_id, CONTACT_ID]
    _, claim, digest = claimed(conn, new_lead_task(), depends_on=lead_row)
    result = run(gate, "crm.create_followup_task", claim, digest)
    assert_not_sent(result, "crm_changed", sf, conn, claim, posts=1)


def test_task_is_not_sent_when_its_key_already_exists(
    conn: sqlite3.Connection, gate: Gate, sf: FakeSalesforce, searches: Searches
) -> None:
    sf.people.add(CONTACT_ID)
    searches.results[("email", "kari@fjordbakeri.no")] = [CONTACT_ID]
    task = exact_match_task()
    sf.records["Task"].append(
        {"Id": "00TjV0000000000001", "LeadOps_Action_Key__c": task.target.key}
    )
    _, claim, digest = claimed(conn, task)
    result = run(gate, "crm.create_followup_task", claim, digest)
    assert_not_sent(result, "key_exists", sf, conn, claim)


# Salesforce outcomes


@pytest.mark.parametrize(
    ("effect", "status", "code"),
    [
        (
            SalesforceWriteFailed(400, "DUPLICATE_VALUE", SECRET_MESSAGE),
            "failed",
            "DUPLICATE_VALUE",
        ),
        (
            SalesforceWriteFailed(400, "FIELD_CUSTOM_VALIDATION_EXCEPTION", SECRET_MESSAGE),
            "failed",
            "FIELD_CUSTOM_VALIDATION_EXCEPTION",
        ),
        (
            SalesforceWriteFailed(400, "DUPLICATES_DETECTED", SECRET_MESSAGE),
            "failed",
            "DUPLICATES_DETECTED",
        ),
        (SalesforceWriteFailed(400, "bad code; " + SECRET_MESSAGE, "x"), "failed", "UNKNOWN"),
        (SalesforceWriteUncertain(None, "TIMEOUT", SECRET_MESSAGE), "unknown", "TIMEOUT"),
        (
            SalesforceWriteUncertain(None, "TRANSPORT_ERROR", SECRET_MESSAGE),
            "unknown",
            "TRANSPORT_ERROR",
        ),
        (
            SalesforceWriteUncertain(503, "SERVER_UNAVAILABLE", SECRET_MESSAGE),
            "unknown",
            "SERVER_UNAVAILABLE",
        ),
        (ValueError(SECRET_MESSAGE), "not_sent", "invalid_fields"),
        (RuntimeError(SECRET_MESSAGE), "unknown", "unexpected_error"),
    ],
)
def test_salesforce_outcomes_are_recorded_with_codes_only(
    conn: sqlite3.Connection,
    gate: Gate,
    sf: FakeSalesforce,
    caplog: pytest.LogCaptureFixture,
    effect: Exception,
    status: str,
    code: str,
) -> None:
    sf.create_effects.append(effect)
    _, claim, digest = claimed(conn)
    with caplog.at_level(logging.DEBUG):
        result = run(gate, "crm.create_lead", claim, digest)
    assert (result.status, result.code, result.record_id) == (status, code, None)
    assert len(sf.posts) == 1
    assert execution_row(conn, claim) == (1, 0, status, None, code)
    for text in ("kari@", "Fjord Bakeri", "duplicate value found"):
        assert text not in result.model_dump_json()
        assert text not in caplog.text


def test_uncertain_outcome_is_never_retried(
    conn: sqlite3.Connection, gate: Gate, sf: FakeSalesforce
) -> None:
    sf.create_effects.append(SalesforceWriteUncertain(None, "TIMEOUT", "timed out"))
    _, claim, digest = claimed(conn)
    assert run(gate, "crm.create_lead", claim, digest).status == "unknown"
    assert run(gate, "crm.create_lead", claim, digest).code == "already_consumed"
    assert len(sf.posts) == 1


def test_duplicate_value_is_not_success_and_is_reconciled(
    conn: sqlite3.Connection, gate: Gate, sf: FakeSalesforce
) -> None:
    envelope = lead_envelope()
    existing = {"Id": "00QjV0000000000777", **lead_fields(envelope), "FirstName": "Kari"}
    sf.create_effects.append(SalesforceWriteFailed(400, "DUPLICATE_VALUE", SECRET_MESSAGE))
    row_id, claim, digest = claimed(conn, envelope)
    result = run(gate, "crm.create_lead", claim, digest)
    assert (result.status, result.code) == ("failed", "DUPLICATE_VALUE")
    store.transition(
        conn, row_id, ("executing",), "failed", actor="e", now=NOW, error_code="DUPLICATE_VALUE"
    )
    sf.records["Lead"].append(existing)
    assert gate.reconcile(row_id, digest).status == "match"
    sf.records["Lead"][0] = {**existing, "Company": "Somebody Else"}
    reconciled = gate.reconcile(row_id, digest)
    assert (reconciled.status, reconciled.record_id) == ("differs", "00QjV0000000000777")
    assert len(sf.posts) == 1


# Reconciliation (read-only)


def test_reconcile_reports_absent_match_differs_and_multiple(
    conn: sqlite3.Connection, gate: Gate, sf: FakeSalesforce
) -> None:
    envelope = lead_envelope(first_name=None)
    sf.create_effects.append(SalesforceWriteUncertain(None, "TIMEOUT", "x"))
    row_id, claim, digest = claimed(conn, envelope)
    run(gate, "crm.create_lead", claim, digest)
    store.transition(conn, row_id, ("executing",), "outcome_unknown", actor="e", now=NOW)
    assert gate.reconcile(row_id, digest).status == "absent"
    record = {"Id": "00QjV0000000000001", **lead_fields(envelope), "FirstName": None}
    sf.records["Lead"].append(record)
    assert gate.reconcile(row_id, digest).status == "match"
    sf.records["Lead"][0] = {**record, "FirstName": "Kari"}
    assert gate.reconcile(row_id, digest).status == "differs"
    sf.records["Lead"].append(dict(record))
    assert gate.reconcile(row_id, digest).status == "multiple"
    assert len(sf.posts) == 1


def test_reconcile_of_a_new_lead_task_compares_the_resolved_who(
    conn: sqlite3.Connection, gate: Gate, sf: FakeSalesforce
) -> None:
    lead_row = succeeded_lead(conn, gate)
    task = new_lead_task()
    sf.create_effects.append("store_then_timeout")
    row_id, claim, digest = claimed(conn, task, depends_on=lead_row)
    assert run(gate, "crm.create_followup_task", claim, digest).status == "unknown"
    store.transition(conn, row_id, ("executing",), "outcome_unknown", actor="e", now=NOW)
    assert gate.reconcile(row_id, digest).status == "match"
    sf.records["Task"][0]["WhoId"] = CONTACT_ID
    assert gate.reconcile(row_id, digest).status == "differs"


IDN_EMAIL = "oystein.laerum@blåbærlia-regnskap.example"
IDN_EMAIL_ASCII = "oystein.laerum@xn--blbrlia-regnskap-eobt.example"


@pytest.mark.parametrize(
    ("approved", "stored"),
    [
        (IDN_EMAIL, IDN_EMAIL_ASCII),
        (IDN_EMAIL_ASCII, IDN_EMAIL),
        (IDN_EMAIL, IDN_EMAIL),
        (IDN_EMAIL, "oystein.laerum@BLÅBÆRLIA-regnskap.example"),
        (IDN_EMAIL, "oystein.laerum@XN--BLBRLIA-REGNSKAP-EOBT.EXAMPLE"),
        ("kari@fjordbakeri.no", "kari@FjordBakeri.NO"),
        ("rené@fjordbakeri.no", "rené@fjordbakeri.no"),
    ],
)
def test_the_same_address_in_another_form_is_equivalent(approved: str, stored: str) -> None:
    assert gate_module.emails_equivalent(approved, stored)
    assert gate_module.field_matches("Email", approved, stored)


@pytest.mark.parametrize(
    ("approved", "stored"),
    [
        (IDN_EMAIL, "Oystein.laerum@xn--blbrlia-regnskap-eobt.example"),
        (IDN_EMAIL, "OYSTEIN.LAERUM@blåbærlia-regnskap.example"),
        (IDN_EMAIL, "oystein.larum@xn--blbrlia-regnskap-eobt.example"),
        (IDN_EMAIL, "oystein.laerum@blabaerlia-regnskap.example"),
        (IDN_EMAIL, "oystein.laerum@xn--blbrlia-regnskap-eobt.no"),
        (IDN_EMAIL, "oystein.laerum@xn--blbrlia-regnskap-eob.example"),
        ("kari@fjordbakeri.no", "KARI@fjordbakeri.no"),
    ],
)
def test_a_different_local_part_or_domain_is_not_equivalent(approved: str, stored: str) -> None:
    assert not gate_module.emails_equivalent(approved, stored)
    assert not gate_module.field_matches("Email", approved, stored)


@pytest.mark.parametrize(
    ("approved", "stored"),
    [
        (IDN_EMAIL, f" {IDN_EMAIL_ASCII}"),
        (IDN_EMAIL, f"{IDN_EMAIL_ASCII}\n"),
        (IDN_EMAIL, f"Øystein <{IDN_EMAIL_ASCII}>"),
        (IDN_EMAIL, f"mailto:{IDN_EMAIL_ASCII}"),
        (IDN_EMAIL, "oystein.laerum"),
        (IDN_EMAIL, "oystein.laerum@"),
        (IDN_EMAIL, "@xn--blbrlia-regnskap-eobt.example"),
        (IDN_EMAIL, "oystein.laerum@xn--blbrlia-regnskap-eobt..example"),
        (IDN_EMAIL, "oystein.laerum@xn--invalid-punycode-.example"),
        (IDN_EMAIL, ""),
        (IDN_EMAIL, None),
        (IDN_EMAIL, 42),
        ("not an address", "not an address"),
        ("", ""),
        (None, None),
    ],
)
def test_a_value_that_is_not_a_valid_address_is_never_equivalent(
    approved: Any, stored: Any
) -> None:
    assert not gate_module.emails_equivalent(approved, stored)
    assert not gate_module.field_matches("Email", approved, stored)


@pytest.mark.parametrize("name", ["Company", "LastName", "FirstName", "LeadOps_Key__c", "Subject"])
def test_every_field_other_than_email_is_compared_exactly(name: str) -> None:
    assert gate_module.field_matches(name, IDN_EMAIL, IDN_EMAIL)
    assert not gate_module.field_matches(name, IDN_EMAIL, IDN_EMAIL_ASCII)
    assert not gate_module.field_matches(name, "Blåbærlia AS", "blåbærlia as")
    assert not gate_module.field_matches(name, "Blåbærlia AS", " Blåbærlia AS")
    assert not gate_module.field_matches(name, "x", None)


def idn_lead() -> LeadAction:
    return lead_envelope(
        first_name="Øystein",
        last_name="Lærum",
        company="Blåbærlia Regnskap AS",
        email=IDN_EMAIL,
    )


def test_reconcile_matches_an_internationalized_domain_stored_in_ascii_form(
    conn: sqlite3.Connection, gate: Gate, sf: FakeSalesforce
) -> None:
    envelope = idn_lead()
    assert lead_fields(envelope)["Email"] == IDN_EMAIL
    sf.create_effects.append(SalesforceWriteUncertain(None, "TIMEOUT", "x"))
    row_id, claim, digest = claimed(conn, envelope)
    run(gate, "crm.create_lead", claim, digest)
    store.transition(conn, row_id, ("executing",), "outcome_unknown", actor="e", now=NOW)
    record = {"Id": "00QjV000006F1YDUA0", **lead_fields(envelope), "Email": IDN_EMAIL_ASCII}
    sf.records["Lead"].append(record)
    result = gate.reconcile(row_id, digest)
    assert (result.status, result.record_id) == ("match", "00QjV000006F1YDUA0")
    assert len(sf.posts) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"Company": "blåbærlia regnskap as"},
        {"LastName": "Larum"},
        {"FirstName": "Oystein"},
        {"LeadSource": "Web"},
        {"Status": "Working - Contacted"},
        {"Email": "Oystein.laerum@xn--blbrlia-regnskap-eobt.example"},
        {"Email": "oystein.laerum@blabaerlia-regnskap.example"},
        {"Email": f" {IDN_EMAIL_ASCII}"},
        {"Email": "not an address"},
        {"Email": None},
    ],
)
def test_reconcile_with_an_equivalent_email_still_checks_every_other_field(
    conn: sqlite3.Connection, gate: Gate, sf: FakeSalesforce, change: dict[str, Any]
) -> None:
    envelope = idn_lead()
    sf.create_effects.append(SalesforceWriteUncertain(None, "TIMEOUT", "x"))
    row_id, claim, digest = claimed(conn, envelope)
    run(gate, "crm.create_lead", claim, digest)
    store.transition(conn, row_id, ("executing",), "outcome_unknown", actor="e", now=NOW)
    record = {"Id": "00QjV000006F1YDUA0", **lead_fields(envelope), "Email": IDN_EMAIL_ASCII}
    sf.records["Lead"].append({**record, **change})
    result = gate.reconcile(row_id, digest)
    assert (result.status, result.record_id) == ("differs", "00QjV000006F1YDUA0")


def test_reconcile_with_equivalent_emails_keeps_the_single_record_check(
    conn: sqlite3.Connection, gate: Gate, sf: FakeSalesforce
) -> None:
    envelope = idn_lead()
    sf.create_effects.append(SalesforceWriteUncertain(None, "TIMEOUT", "x"))
    row_id, claim, digest = claimed(conn, envelope)
    run(gate, "crm.create_lead", claim, digest)
    store.transition(conn, row_id, ("executing",), "outcome_unknown", actor="e", now=NOW)
    fields = lead_fields(envelope)
    sf.records["Lead"].append({"Id": "00QjV000006F1YDUA0", **fields, "Email": IDN_EMAIL_ASCII})
    sf.records["Lead"].append({"Id": "00QjV000006F1YEUA0", **fields})
    assert gate.reconcile(row_id, digest).status == "multiple"


def test_reconcile_refusals(
    db_path: Path, conn: sqlite3.Connection, gate: Gate, sf: FakeSalesforce
) -> None:
    proposed = store.insert_proposal(conn, lead_envelope(enquiry_id="other"), actor="p", now=NOW)
    proposed_hash = store.get_action(conn, proposed).payload_hash
    assert gate.reconcile(proposed, proposed_hash).code == "not_reconcilable"
    assert gate.reconcile(proposed, "0" * 64).code == "hash_mismatch"
    assert gate.reconcile(proposed, "zz").code == "invalid_arguments"
    assert gate.reconcile(999, "0" * 64).code == "not_found"
    row_id, claim, digest = claimed(conn)
    sf.find_error = SalesforceAPIError(None, "TIMEOUT", SECRET_MESSAGE)
    result = gate.reconcile(row_id, digest)
    assert (result.status, result.code) == ("refused", "crm_unavailable")
    assert SECRET_MESSAGE not in result.model_dump_json()
    assert sf.posts == []


# Concurrency and crash boundaries


def test_concurrent_calls_for_one_claim_write_exactly_once(
    db_path: Path,
    conn: sqlite3.Connection,
    sf: FakeSalesforce,
    searches: Searches,
    clock: Clock,
) -> None:
    _, claim, digest = claimed(conn)
    count = 8
    barrier = threading.Barrier(count)
    results: list[Any] = [None] * count

    def worker(index: int) -> None:
        # Each thread is a separate server with its own connections.
        readonly, consumer = crm_server.open_store(db_path)
        try:
            gate = Gate(readonly, consumer, lambda: sf, searches, clock)
            barrier.wait()
            results[index] = run(gate, "crm.create_lead", claim, digest)
        finally:
            readonly.close()
            consumer.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    statuses = [result.status for result in results]
    assert statuses.count("succeeded") == 1, results
    assert statuses.count("refused") == count - 1
    assert {r.code for r in results if r.status == "refused"} <= {
        "consume_refused",
        "already_consumed",
    }
    assert len(sf.posts) == 1


def test_crash_after_claim_before_consume_is_voided_safely(
    conn: sqlite3.Connection, gate: Gate, sf: FakeSalesforce
) -> None:
    row_id, claim, digest = claimed(conn)
    assert store.void(conn, claim.execution_id, now=NOW)
    assert store.get_action(conn, row_id).status == "approved"
    assert run(gate, "crm.create_lead", claim, digest).code == "voided"
    assert sf.posts == []


def test_crash_after_consume_before_write_cannot_be_replayed(
    db_path: Path, conn: sqlite3.Connection, gate: Gate, sf: FakeSalesforce
) -> None:
    row_id, claim, digest = claimed(conn)
    consumer = store.open_consumer(db_path)
    assert store.consume(consumer, claim.execution_id, claim.token, now=NOW)
    consumer.close()
    assert not store.void(conn, claim.execution_id, now=NOW)
    assert run(gate, "crm.create_lead", claim, digest).code == "already_consumed"
    assert execution_row(conn, claim)[:3] == (1, 0, None)
    store.transition(conn, row_id, ("executing",), "outcome_unknown", actor="e", now=NOW)
    assert gate.reconcile(row_id, digest).status == "absent"
    assert sf.posts == []


def test_crash_after_write_before_recording_is_found_by_reconciliation(
    conn: sqlite3.Connection, gate: Gate, sf: FakeSalesforce, monkeypatch: pytest.MonkeyPatch
) -> None:
    row_id, claim, digest = claimed(conn)

    def crash(*args: Any, **kwargs: Any) -> bool:
        raise sqlite3.OperationalError("disk I/O error")

    monkeypatch.setattr(gate_module.store, "record_outcome", crash)
    with pytest.raises(sqlite3.OperationalError):
        run(gate, "crm.create_lead", claim, digest)
    monkeypatch.undo()
    assert len(sf.posts) == 1
    assert execution_row(conn, claim)[:3] == (1, 0, None)
    assert run(gate, "crm.create_lead", claim, digest).code == "already_consumed"
    store.transition(conn, row_id, ("executing",), "outcome_unknown", actor="e", now=NOW)
    assert gate.reconcile(row_id, digest).status == "match"
    assert len(sf.posts) == 1


# The MCP server


def tool_names(server: Any) -> set[str]:
    return {tool.name for tool in anyio.run(server.list_tools)}


def test_read_mode_is_unchanged_and_never_opens_the_store() -> None:
    opened: list[int] = []

    def opener() -> Any:
        opened.append(1)
        raise AssertionError("read mode opened the action database")

    server = crm_server.create_server("read", lambda: FakeSalesforce(), opener)
    assert tool_names(server) == READ_TOOLS
    assert opened == []


def test_write_mode_adds_exactly_the_write_tools() -> None:
    server = crm_server.create_server("write", lambda: FakeSalesforce(), None)
    tools = {tool.name: tool for tool in anyio.run(server.list_tools)}
    assert set(tools) == READ_TOOLS | WRITE_TOOLS
    for name in ("create_lead", "create_followup_task"):
        annotations = tools[name].annotations
        assert annotations is not None
        assert (annotations.readOnlyHint, annotations.destructiveHint) == (False, False)
        assert set(tools[name].inputSchema["properties"]) == {
            "execution_id",
            "claim_token",
            "payload_hash",
        }
    assert tools["reconcile_action"].annotations.readOnlyHint is True
    assert set(tools["reconcile_action"].inputSchema["properties"]) == {
        "action_row",
        "payload_hash",
    }


def test_write_tools_without_a_store_are_refused(call_tool) -> None:
    server = crm_server.create_server("write", lambda: FakeSalesforce(), None)
    result = call_tool(
        server,
        "create_lead",
        {"execution_id": "0" * 32, "claim_token": "t", "payload_hash": "0" * 64},
    )
    assert result.structuredContent == {
        "status": "refused",
        "code": "store_unavailable",
        "record_id": None,
    }


def test_write_tools_run_through_the_gate_end_to_end(
    db_path: Path, conn: sqlite3.Connection, settings: Settings, call_tool
) -> None:
    posts: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/services/oauth2/token":
            return httpx.Response(
                200, json={"access_token": "t", "instance_url": "https://i.my.salesforce.com"}
            )
        if path.endswith("/describe"):
            name = "LeadOps_Key__c" if "/Lead/" in path else "LeadOps_Action_Key__c"
            return httpx.Response(
                200, json={"fields": [{"name": name, "unique": True, "externalId": True}]}
            )
        if path.endswith("/query"):
            return httpx.Response(200, json={"records": [], "done": True, "totalSize": 0})
        if request.method == "POST":
            posts.append(request)
            return httpx.Response(
                400, json=[{"errorCode": "DUPLICATE_VALUE", "message": SECRET_MESSAGE}]
            )
        raise AssertionError(path)

    adapter = SalesforceAdapter(
        settings, client=httpx.Client(transport=httpx.MockTransport(handler))
    )
    server = crm_server.create_server(
        "write", lambda: adapter, lambda: crm_server.open_store(db_path), lambda: NOW
    )
    _, claim, digest = claimed(conn)
    arguments = {
        "execution_id": claim.execution_id,
        "claim_token": claim.token,
        "payload_hash": digest,
    }
    result = call_tool(server, "create_lead", arguments)
    assert result.structuredContent == {
        "status": "failed",
        "code": "DUPLICATE_VALUE",
        "record_id": None,
    }
    assert len(posts) == 1
    assert SECRET_MESSAGE not in str(result)
    replay = call_tool(server, "create_lead", {**arguments, "Company": "Evil Corp"})
    assert replay.isError or replay.structuredContent["code"] == "already_consumed"
    assert len(posts) == 1
    assert all(b"Evil Corp" not in request.content for request in posts)


def test_client_passes_the_database_path_to_write_mode_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("LEADOPS_DB_PATH", "data/leadops.db")
    monkeypatch.setenv("LEADOPS_APPROVAL_TTL_HOURS", "24")
    assert "LEADOPS_DB_PATH" not in server_parameters("crm", "read").env
    assert server_parameters("crm", "write").env["LEADOPS_DB_PATH"] == "data/leadops.db"
    assert "LEADOPS_APPROVAL_TTL_HOURS" not in server_parameters("crm", "write").env


def test_write_mode_server_process_lists_the_write_tools(tmp_path: Path) -> None:
    tools = anyio.run(discover_tools, "crm", "write", tmp_path)
    assert {tool.name for tool in tools} == READ_TOOLS | WRITE_TOOLS
    read_only = anyio.run(discover_tools, "crm", "read", tmp_path)
    assert {tool.name for tool in read_only} == READ_TOOLS
