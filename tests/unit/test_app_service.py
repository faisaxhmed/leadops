import dataclasses
import hashlib
import sqlite3
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from leadops.actions import store
from leadops.actions.authorization import AuthorizationService, Reviewer
from leadops.actions.envelope import (
    ENVELOPE_SCHEMA,
    BasisSearch,
    CrmBasis,
    LeadAction,
    RecordRef,
    TaskAction,
    TaskPayload,
    TaskTarget,
    canonical_json,
    task_key,
)
from leadops.actions.gate import lead_fields
from leadops.app_service import (
    ActionSummary,
    AppService,
    ServiceError,
    TaskWho,
)

from action_factories import lead_envelope, task_envelope
from fake_crm import NOW, Clock

TTL = timedelta(hours=24)
FAISA = Reviewer("faisa", "cli")
CONTACT_ID = "003jV000004XyZaQAK"


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "leadops.db"


@pytest.fixture
def conn(db_path: Path) -> Iterator[sqlite3.Connection]:
    connection = store.connect(db_path)
    yield connection
    connection.close()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def app(conn: sqlite3.Connection, clock: Clock) -> AppService:
    return AppService(conn, ttl=TTL, clock=clock)


def authorization(conn: sqlite3.Connection, clock: Clock) -> AuthorizationService:
    return AuthorizationService(conn, ttl=TTL, clock=clock)


def insert(conn: sqlite3.Connection, envelope: object, depends_on: int | None = None) -> int:
    return store.insert_proposal(conn, envelope, actor="proposer", now=NOW, depends_on=depends_on)


def approve(conn: sqlite3.Connection, clock: Clock, row_id: int) -> None:
    digest = store.get_action(conn, row_id).payload_hash
    authorization(conn, clock).grant(row_id, digest, FAISA)


def lead_and_task(conn: sqlite3.Connection) -> tuple[int, int]:
    lead_row = insert(conn, lead_envelope())
    return lead_row, insert(conn, task_envelope(), depends_on=lead_row)


def exact_match_task() -> TaskAction:
    action_id = uuid4()
    return TaskAction(
        schema_version=ENVELOPE_SCHEMA,
        action_id=action_id,
        version=1,
        enquiry_id="18c2f0a9b7d3e1f5",
        basis=CrmBasis(
            duplicate_status="exact_match",
            searches=(BasisSearch(criterion="email", value="kari@fjordbakeri.no"),),
            candidate_ids=(CONTACT_ID,),
        ),
        review_flags=(),
        kind="crm.create_followup_task",
        target=TaskTarget(
            sobject="Task", key_field="LeadOps_Action_Key__c", key=task_key(action_id)
        ),
        payload=TaskPayload(
            who=RecordRef(record_id=CONTACT_ID),
            subject="Follow up on enquiry: Office cleaning",
            priority="High",
            status="Not Started",
        ),
    )


def tamper(db_path: Path, sql: str, params: tuple) -> None:
    """Change a row behind the application's back, as tampering with the file would."""
    raw = sqlite3.connect(db_path)
    raw.execute("DROP TRIGGER actions_immutable")
    raw.execute(sql, params)
    raw.commit()
    raw.close()


def dump(db_path: Path) -> str:
    raw = sqlite3.connect(db_path)
    try:
        return "\n".join(raw.iterdump())
    finally:
        raw.close()


# Construction


def test_the_approval_ttl_limits_apply(conn: sqlite3.Connection) -> None:
    with pytest.raises(ValueError):
        AppService(conn, ttl=timedelta(hours=25))
    with pytest.raises(ValueError):
        AppService(conn, ttl=timedelta(0))


# list_actions


def test_an_empty_store_lists_nothing(app: AppService) -> None:
    assert app.list_actions() == ()
    assert app.list_actions(include_closed=True) == ()


def test_actions_are_listed_in_row_order_with_their_stored_state(
    app: AppService, conn: sqlite3.Connection, clock: Clock
) -> None:
    lead_row, task_row = lead_and_task(conn)
    approve(conn, clock, lead_row)
    listed = app.list_actions()
    assert [row.row_id for row in listed] == [lead_row, task_row]
    lead, task = listed
    stored = store.get_action(conn, lead_row)
    created_at, updated_at = conn.execute(
        "SELECT created_at, updated_at FROM actions WHERE row_id = ?", (lead_row,)
    ).fetchone()
    assert created_at <= updated_at
    assert lead == ActionSummary(
        row_id=lead_row,
        kind="crm.create_lead",
        version=1,
        status="approved",
        attempts=0,
        depends_on=None,
        enquiry_id=stored.enquiry_id,
        payload_hash=stored.payload_hash,
        error_code=None,
        external_id=None,
        created_at=created_at,
        updated_at=updated_at,
    )
    assert (task.kind, task.status, task.depends_on) == (
        "crm.create_followup_task",
        "proposed",
        lead_row,
    )


def test_rejected_and_superseded_actions_are_listed_only_on_request(
    app: AppService, conn: sqlite3.Connection, clock: Clock
) -> None:
    rejected = insert(conn, lead_envelope(enquiry_id="aaaa"))
    authorization(conn, clock).deny(rejected, store.get_action(conn, rejected).payload_hash, FAISA)
    first = lead_envelope(enquiry_id="bbbb")
    old = insert(conn, first)
    second = LeadAction.model_validate(
        {
            **first.model_dump(),
            "version": 2,
            "payload": {**first.payload.model_dump(), "company": "B"},
        }
    )
    new = store.supersede(conn, old, second, actor="proposer", now=NOW)
    kept = insert(conn, lead_envelope(enquiry_id="cccc"))
    assert [row.row_id for row in app.list_actions()] == [new, kept]
    everything = app.list_actions(include_closed=True)
    assert [(row.row_id, row.status) for row in everything] == [
        (rejected, "rejected"),
        (old, "superseded"),
        (new, "proposed"),
        (kept, "proposed"),
    ]


# action_detail


def test_a_lead_detail_shows_the_exact_fields_and_evidence(
    app: AppService, conn: sqlite3.Connection
) -> None:
    envelope = lead_envelope()
    row_id = insert(conn, envelope)
    detail = app.action_detail(row_id)
    assert detail.action == store.get_action(conn, row_id)
    assert (detail.sobject, detail.key_field, detail.key) == (
        "Lead",
        "LeadOps_Key__c",
        envelope.target.key,
    )
    assert detail.fields == tuple(lead_fields(envelope).items())
    assert detail.who is None
    assert detail.allow_duplicate_save is False
    assert detail.duplicate_status == "no_match"
    assert detail.candidate_ids == ()
    assert [(s.criterion, s.value) for s in detail.searches] == [
        (s.criterion, s.value) for s in envelope.basis.searches
    ]
    assert detail.review_flags == ()
    assert detail.dependency is None
    assert detail.grant is None


def test_a_lead_without_a_first_name_omits_it(app: AppService, conn: sqlite3.Connection) -> None:
    row_id = insert(conn, lead_envelope(first_name=None))
    names = [name for name, _ in app.action_detail(row_id).fields]
    assert "FirstName" not in names and names[0] == "LastName"


def test_review_flags_are_shown(app: AppService, conn: sqlite3.Connection) -> None:
    flagged = LeadAction.model_validate(
        {**lead_envelope().model_dump(), "review_flags": ("name_split_suggested",)}
    )
    row_id = insert(conn, flagged)
    assert app.action_detail(row_id).review_flags == ("name_split_suggested",)


def test_a_task_for_a_new_lead_names_the_lead_action_and_its_dependency(
    app: AppService, conn: sqlite3.Connection
) -> None:
    lead_row, task_row = lead_and_task(conn)
    envelope = task_envelope()
    detail = app.action_detail(task_row)
    assert detail.sobject == "Task"
    assert detail.key_field == "LeadOps_Action_Key__c"
    lead_key = store.get_action(conn, lead_row).idempotency_key
    assert detail.who == TaskWho(record_id=None, lead_key=lead_key, lead_action_row=lead_row)
    assert [name for name, _ in detail.fields] == [
        "Subject",
        "Priority",
        "Status",
        "LeadOps_Action_Key__c",
    ]
    assert dict(detail.fields)["Subject"] == envelope.payload.subject
    assert dict(detail.fields)["LeadOps_Action_Key__c"] == detail.key
    assert detail.allow_duplicate_save is None
    assert detail.dependency is not None
    assert (detail.dependency.row_id, detail.dependency.kind, detail.dependency.status) == (
        lead_row,
        "crm.create_lead",
        "proposed",
    )


def test_a_task_lead_reference_names_the_newest_action_with_that_key(
    app: AppService, conn: sqlite3.Connection, clock: Clock
) -> None:
    first = lead_envelope()
    old = insert(conn, first)
    authorization(conn, clock).deny(old, store.get_action(conn, old).payload_hash, FAISA)
    newer = insert(conn, lead_envelope(action_id=uuid4()))
    task_row = insert(conn, task_envelope(), depends_on=newer)
    assert app.action_detail(task_row).who.lead_action_row == newer  # type: ignore[union-attr]


def test_a_task_lead_reference_without_a_stored_lead_has_no_row(
    app: AppService, conn: sqlite3.Connection
) -> None:
    task_row = insert(conn, task_envelope())
    who = app.action_detail(task_row).who
    assert who is not None and who.lead_action_row is None and who.lead_key is not None


def test_a_task_for_an_existing_record_names_the_record(
    app: AppService, conn: sqlite3.Connection
) -> None:
    row_id = insert(conn, exact_match_task())
    detail = app.action_detail(row_id)
    assert detail.who == TaskWho(record_id=CONTACT_ID, lead_key=None, lead_action_row=None)
    assert detail.duplicate_status == "exact_match"
    assert detail.candidate_ids == (CONTACT_ID,)
    assert detail.dependency is None


def test_the_approval_shown_is_the_valid_grant_only(
    app: AppService, conn: sqlite3.Connection, clock: Clock
) -> None:
    row_id = insert(conn, lead_envelope())
    approve(conn, clock, row_id)
    grant = app.action_detail(row_id).grant
    assert grant is not None
    assert (grant.authorizer_id, grant.interface, grant.authorizer_type) == (
        "faisa",
        "cli",
        "human",
    )
    assert grant.expires_at == store.timestamp(NOW + TTL)
    clock.now = NOW + TTL
    assert app.action_detail(row_id).grant is None
    clock.now = NOW
    authorization(conn, clock).revoke(row_id, store.get_action(conn, row_id).payload_hash, FAISA)
    assert app.action_detail(row_id).grant is None


def test_an_unknown_action_is_not_found(app: AppService) -> None:
    with pytest.raises(ServiceError) as raised:
        app.action_detail(99)
    assert (raised.value.code, raised.value.row_id) == ("not_found", 99)


@pytest.mark.parametrize(
    ("sql", "params"),
    [
        ("UPDATE actions SET canonical_payload = replace(canonical_payload, 'Kari', 'Kira')", ()),
        ("UPDATE actions SET canonical_payload = canonical_payload || ' '", ()),
        ("UPDATE actions SET payload_hash = ?", ("0" * 64,)),
        ("UPDATE actions SET enquiry_id = 'other'", ()),
    ],
)
def test_a_tampered_action_is_refused_with_integrity_failure(
    app: AppService, conn: sqlite3.Connection, db_path: Path, sql: str, params: tuple
) -> None:
    row_id = insert(conn, lead_envelope())
    tamper(db_path, sql, params)
    with pytest.raises(ServiceError) as raised:
        app.action_detail(row_id)
    assert raised.value.code == "integrity_failure"


def test_a_consistently_rewritten_action_shows_no_approval(
    app: AppService, conn: sqlite3.Connection, clock: Clock, db_path: Path
) -> None:
    row_id = insert(conn, lead_envelope())
    approve(conn, clock, row_id)
    stored = store.get_action(conn, row_id)
    rewritten = LeadAction.model_validate(
        {
            **lead_envelope().model_dump(),
            "action_id": UUID(stored.action_id),
            "payload": {**lead_envelope().payload.model_dump(), "company": "Other AS"},
        }
    )
    text = canonical_json(rewritten)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    tamper(
        db_path,
        "UPDATE actions SET canonical_payload = ?, payload_hash = ?",
        (text, digest),
    )
    detail = app.action_detail(row_id)
    assert dict(detail.fields)["Company"] == "Other AS"
    assert detail.grant is None


# action_history


def test_history_lists_every_status_change_in_order(
    app: AppService, conn: sqlite3.Connection, clock: Clock
) -> None:
    row_id = insert(conn, lead_envelope())
    approve(conn, clock, row_id)
    authorization(conn, clock).revoke(row_id, store.get_action(conn, row_id).payload_hash, FAISA)
    events = app.action_history(row_id)
    assert [(e.from_status, e.to_status, e.actor) for e in events] == [
        (None, "proposed", "proposer"),
        ("proposed", "approved", "human:faisa"),
        ("approved", "rejected", "human:faisa"),
    ]
    assert all(e.at for e in events) and all(e.attempt == 0 for e in events)


def test_history_records_attempts_and_error_codes(
    app: AppService, conn: sqlite3.Connection, clock: Clock
) -> None:
    row_id = insert(conn, lead_envelope())
    approve(conn, clock, row_id)
    store.claim(conn, row_id, now=NOW, actor="faisa")
    store.transition(
        conn, row_id, ("executing",), "failed", actor="executor", now=NOW, error_code="X_CODE"
    )
    last = app.action_history(row_id)[-1]
    assert (last.from_status, last.to_status, last.attempt, last.error_code) == (
        "executing",
        "failed",
        1,
        "X_CODE",
    )


def test_history_of_another_action_is_kept_apart(app: AppService, conn: sqlite3.Connection) -> None:
    lead_row, task_row = lead_and_task(conn)
    assert len(app.action_history(lead_row)) == 1
    assert len(app.action_history(task_row)) == 1


def test_history_of_an_unknown_action_is_not_found(app: AppService) -> None:
    with pytest.raises(ServiceError) as raised:
        app.action_history(7)
    assert raised.value.code == "not_found"


# prepare


def test_prepare_with_nothing_to_do_changes_nothing(
    app: AppService, conn: sqlite3.Connection, db_path: Path
) -> None:
    lead_and_task(conn)
    before = dump(db_path)
    preparation = app.prepare()
    assert (preparation.expired, preparation.recovered) == ((), ())
    assert dump(db_path) == before


def test_prepare_marks_expired_approvals(
    app: AppService, conn: sqlite3.Connection, clock: Clock
) -> None:
    lead_row, task_row = lead_and_task(conn)
    approve(conn, clock, lead_row)
    clock.now = NOW + TTL - timedelta(seconds=1)
    assert app.prepare().expired == ()
    clock.now = NOW + TTL
    assert app.prepare().expired == (lead_row,)
    assert store.get_action(conn, lead_row).status == "expired"
    assert store.get_action(conn, task_row).status == "proposed"
    assert app.prepare().expired == ()


def test_prepare_settles_a_stale_claim_without_sending_anything(
    app: AppService, conn: sqlite3.Connection, clock: Clock
) -> None:
    row_id = insert(conn, lead_envelope())
    approve(conn, clock, row_id)
    store.claim(conn, row_id, now=NOW, actor="faisa")
    clock.now = NOW + timedelta(minutes=4)
    assert app.prepare().recovered == ()
    clock.now = NOW + timedelta(minutes=6)
    (report,) = app.prepare().recovered
    assert report.row_id == row_id
    assert store.get_action(conn, row_id).status == report.status == "approved"
    assert store.get_action(conn, row_id).attempts == 1


# Read operations are read-only


def test_reads_do_not_change_the_database(
    app: AppService, conn: sqlite3.Connection, clock: Clock, db_path: Path
) -> None:
    lead_row, task_row = lead_and_task(conn)
    approve(conn, clock, lead_row)
    before = dump(db_path)
    app.list_actions()
    app.list_actions(include_closed=True)
    app.action_detail(lead_row)
    app.action_detail(task_row)
    app.action_history(lead_row)
    assert dump(db_path) == before


def test_results_are_immutable(app: AppService, conn: sqlite3.Connection) -> None:
    row_id = insert(conn, lead_envelope())
    detail = app.action_detail(row_id)
    with pytest.raises(dataclasses.FrozenInstanceError):
        detail.duplicate_status = "exact_match"  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        app.list_actions()[0].status = "approved"  # type: ignore[misc]
