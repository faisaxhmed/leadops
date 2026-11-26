import json
import sqlite3
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import pytest

from leadops import enquiries
from leadops.actions import store
from leadops.integrations.gmail_adapter import RawEmail

from fake_crm import NOW
from fake_pipeline import (
    DETAILS,
    EXTRACTED_EMAIL,
    GMAIL_ID,
    RefusingExtraction,
    message,
    processed,
)


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "leadops.db"


@pytest.fixture
def conn(db_path: Path) -> Iterator[sqlite3.Connection]:
    connection = store.connect(db_path)
    yield connection
    connection.close()


def raw_for(gmail_id: str, **changes: object) -> RawEmail:
    return message().model_copy(update={"gmail_id": gmail_id, **changes})


def record(conn: sqlite3.Connection, raw: RawEmail | None = None, **fields: object) -> None:
    raw = raw or message()
    enquiries.process_and_record(conn, processed(raw=raw, **fields), raw, now=NOW)


def dump(db_path: Path) -> str:
    raw = sqlite3.connect(db_path)
    try:
        return "\n".join(raw.iterdump())
    finally:
        raw.close()


# What is stored


def test_a_processed_enquiry_is_stored_with_its_outcome_and_linked_actions(
    conn: sqlite3.Connection,
) -> None:
    raw = message()
    recorded = enquiries.process_and_record(conn, processed(raw=raw), raw, now=NOW)
    plan, stored = recorded.plan, recorded.stored
    assert recorded.disposition == enquiries.Disposition("processed")
    found = enquiries.get(conn, GMAIL_ID)
    assert found is not None
    assert (found.gmail_id, found.thread_id, found.sender, found.subject) == (
        GMAIL_ID,
        "thread-1",
        raw.from_address,
        "Quote request",
    )
    assert found.received_at == store.timestamp(raw.received_at)
    assert (found.processing_status, found.attempts, found.error_code) == ("processed", 1, None)
    assert (found.extraction_status, found.block_reason) == ("ok", None)
    assert (found.contact_name, found.company, found.intent, found.summary) == (
        DETAILS["contact_name"],
        DETAILS["company_name"],
        "sales_enquiry",
        DETAILS["intent_detail"],
    )
    assert found.services == ("Office cleaning",)
    assert (found.classification, found.classification_reason, found.missing) == (
        "qualified",
        "essentials_present",
        (),
    )
    assert found.priority in ("high", "medium")
    assert (found.duplicate_status, found.duplicate_reason) == ("no_match", "nothing_found")
    assert "consider_followup_task" in found.recommendations
    assert (found.lead_skip, found.task_skip) == (plan.lead_skip, plan.task_skip) == (None, None)
    assert found.sync_run_id is None
    assert found.first_seen_at == found.processed_at == store.timestamp(NOW)
    linked = conn.execute(
        "SELECT row_id, kind FROM actions WHERE enquiry_id = ? ORDER BY row_id", (GMAIL_ID,)
    ).fetchall()
    # The Lead and Task, then the customer reply proposed with them.
    assert linked == [
        (stored.lead_row, "crm.create_lead"),
        (stored.task_row, "crm.create_followup_task"),
        (stored.task_row + 1, "mail.create_reply_draft"),
    ]


def test_no_body_requirements_timeline_or_extracted_address_is_stored(
    conn: sqlite3.Connection, db_path: Path
) -> None:
    record(conn)
    text = "\n".join(
        str(value)
        for row in sqlite3.connect(db_path).execute("SELECT * FROM enquiries")
        for value in row
    )
    assert message().body_text not in text
    assert "office cleaning from next week" not in text
    for requirement in DETAILS["requirements"]:
        assert requirement not in text
    assert DETAILS["timeline"] not in text
    assert EXTRACTED_EMAIL not in text


def test_a_blocked_extraction_is_recorded_as_processed_for_manual_handling(
    conn: sqlite3.Connection,
) -> None:
    raw = message()
    result = processed(raw=raw, extraction=RefusingExtraction())
    recorded = enquiries.process_and_record(conn, result, raw, now=NOW)
    stored = recorded.stored
    assert recorded.disposition == enquiries.Disposition("processed")
    found = enquiries.get(conn, GMAIL_ID)
    assert found is not None
    assert (found.processing_status, found.extraction_status, found.block_reason) == (
        "processed",
        "blocked",
        "refusal",
    )
    assert (found.contact_name, found.company, found.summary, found.classification) == (
        None,
        None,
        None,
        None,
    )
    assert found.lead_skip == "extraction_blocked"
    assert (stored.lead_row, stored.task_row) == (None, None)
    assert found.subject == "Quote request"


def test_an_enquiry_without_a_company_records_why_nothing_was_proposed(
    conn: sqlite3.Connection,
) -> None:
    record(conn, company_name=None)
    found = enquiries.get(conn, GMAIL_ID)
    assert found is not None
    assert (found.classification, found.missing) == ("needs_clarification", ("company",))
    assert found.lead_skip == "not_qualified"
    assert conn.execute("SELECT count(*) FROM actions").fetchone()[0] == 0


def test_long_subjects_and_senders_are_shortened(conn: sqlite3.Connection) -> None:
    raw = raw_for(GMAIL_ID, subject="S" * 1000, from_address="Name " * 100 + "<a@b.no>")
    record(conn, raw)
    found = enquiries.get(conn, GMAIL_ID)
    assert found is not None
    assert len(found.subject) == enquiries.MAX_SUBJECT_LENGTH  # type: ignore[arg-type]
    assert found.subject.endswith("…")  # type: ignore[union-attr]
    assert len(found.sender) == enquiries.MAX_SENDER_LENGTH  # type: ignore[arg-type]


def test_a_result_for_another_message_is_refused(conn: sqlite3.Connection, db_path: Path) -> None:
    before = dump(db_path)
    with pytest.raises(ValueError):
        enquiries.process_and_record(conn, processed(), raw_for("other-message"), now=NOW)
    assert dump(db_path) == before


def test_processing_again_updates_the_record_and_keeps_the_proposals(
    conn: sqlite3.Connection,
) -> None:
    record(conn)
    actions = conn.execute("SELECT count(*) FROM actions").fetchone()[0]
    later = NOW + timedelta(hours=1)
    raw = message()
    enquiries.process_and_record(conn, processed(raw=raw), raw, now=later)
    found = enquiries.get(conn, GMAIL_ID)
    assert found is not None
    assert found.attempts == 2
    assert (found.first_seen_at, found.processed_at) == (
        store.timestamp(NOW),
        store.timestamp(later),
    )
    assert conn.execute("SELECT count(*) FROM actions").fetchone()[0] == actions


# Failures and what still needs processing


def test_failures_are_counted_and_cleared_by_a_later_success(conn: sqlite3.Connection) -> None:
    enquiries.record_failure(conn, "m1", "TimeoutError", now=NOW)
    enquiries.record_failure(conn, "m1", "McpError", now=NOW)
    failed = enquiries.get(conn, "m1")
    assert failed is not None
    assert (failed.processing_status, failed.attempts, failed.error_code) == (
        "failed",
        2,
        "McpError",
    )
    assert (failed.subject, failed.sender, failed.classification) == (None, None, None)
    raw = raw_for("m1")
    enquiries.process_and_record(conn, processed(raw=raw), raw, now=NOW)
    done = enquiries.get(conn, "m1")
    assert done is not None
    assert (done.processing_status, done.attempts, done.error_code) == ("processed", 3, None)


def test_a_failure_never_overwrites_a_processed_record(conn: sqlite3.Connection) -> None:
    record(conn)
    before = enquiries.get(conn, GMAIL_ID)
    enquiries.record_failure(conn, GMAIL_ID, "TimeoutError", now=NOW + timedelta(hours=1))
    assert enquiries.get(conn, GMAIL_ID) == before


def test_needs_processing_skips_processed_and_exhausted_messages(
    conn: sqlite3.Connection,
) -> None:
    record(conn, raw_for("done"))
    enquiries.record_failure(conn, "once", "TimeoutError", now=NOW)
    for _ in range(enquiries.MAX_PROCESSING_ATTEMPTS):
        enquiries.record_failure(conn, "exhausted", "TimeoutError", now=NOW)
    listed = ["new-1", "done", "once", "exhausted", "new-2", "new-1"]
    assert enquiries.needs_processing(conn, listed) == ["new-1", "once", "new-2"]
    assert enquiries.needs_processing(conn, []) == []


def test_recent_lists_newest_first_and_failures_last(conn: sqlite3.Connection) -> None:
    base = message().received_at
    record(conn, raw_for("old", received_at=base - timedelta(days=1)))
    record(conn, raw_for("new", received_at=base))
    enquiries.record_failure(conn, "broken", "TimeoutError", now=NOW)
    assert [e.gmail_id for e in enquiries.recent(conn)] == ["new", "old", "broken"]
    assert [e.gmail_id for e in enquiries.recent(conn, limit=1)] == ["new"]


def test_lists_are_stored_as_json_arrays(conn: sqlite3.Connection) -> None:
    record(conn)
    services, missing, recommendations = conn.execute(
        "SELECT services, missing, recommendations FROM enquiries"
    ).fetchone()
    assert json.loads(services) == ["Office cleaning"]
    assert json.loads(missing) == []
    assert isinstance(json.loads(recommendations), list)


# Schema rules


def test_enquiries_cannot_be_deleted(conn: sqlite3.Connection) -> None:
    record(conn)
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("DELETE FROM enquiries")
    assert enquiries.get(conn, GMAIL_ID) is not None


@pytest.mark.parametrize(
    ("status", "error_code"),
    [("failed", None), ("processed", "TimeoutError"), ("unknown", None)],
)
def test_inconsistent_enquiry_rows_are_refused(
    conn: sqlite3.Connection, status: str, error_code: str | None
) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            """INSERT INTO enquiries (gmail_id, processing_status, attempts, error_code,
                   first_seen_at, processed_at) VALUES ('x', ?, 1, ?, 't', 't')""",
            (status, error_code),
        )


def test_the_crm_server_connection_cannot_read_enquiries_or_sync_runs(
    conn: sqlite3.Connection, db_path: Path
) -> None:
    record(conn)
    consumer = store.open_consumer(db_path)
    try:
        for table in ("enquiries", "sync_runs"):
            with pytest.raises(sqlite3.DatabaseError):
                consumer.execute(f"SELECT * FROM {table}").fetchall()
    finally:
        consumer.close()


def test_the_reason_for_the_priority_is_kept_with_the_record(conn: sqlite3.Connection) -> None:
    for gmail_id, timeline in (("calm1", "Start next week"), ("urgent1", "We need it urgently")):
        raw = raw_for(gmail_id)
        result = processed(raw=raw, timeline=timeline)
        enquiries.process_and_record(conn, result, raw, now=NOW)
        stored = enquiries.get(conn, gmail_id)
        qualification = result.qualification
        assert qualification is not None and stored is not None
        assert (
            stored.priority,
            stored.priority_reason,
            stored.service_fit,
            stored.urgency_reason,
            stored.urgency_phrase,
            stored.urgency_days,
        ) == (
            qualification.priority,
            qualification.priority_reason,
            qualification.service_fit,
            qualification.urgency.reason,
            qualification.urgency.phrase,
            qualification.urgency.days,
        )
        assert stored.priority_reason is not None


def test_no_priority_reason_without_a_qualification(conn: sqlite3.Connection) -> None:
    raw = raw_for("refused1")
    enquiries.process_and_record(
        conn, processed(raw=raw, extraction=RefusingExtraction()), raw, now=NOW
    )
    enquiries.record_failure(conn, "failed1", "TimeoutError", now=NOW)

    for gmail_id in ("refused1", "failed1"):
        stored = enquiries.get(conn, gmail_id)
        assert stored is not None
        assert (stored.priority_reason, stored.service_fit, stored.urgency_reason) == (
            None,
            None,
            None,
        )
