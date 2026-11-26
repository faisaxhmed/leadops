"""Enquiry stages: where an enquiry stands for the person, derived from its stored record
and the statuses of its actions. Problems and manual work come before ordinary pending
decisions; rejected work is never reported as added."""

import itertools
import sqlite3
from collections.abc import Iterator
from dataclasses import replace
from datetime import timedelta
from pathlib import Path

import pytest

from leadops import enquiries
from leadops.actions import store
from leadops.app_service import (
    STAGES,
    ActionSummary,
    AppService,
    EnquiryStage,
    enquiry_stage,
)
from leadops.enquiries import EnquiryRecord

from fake_crm import NOW, Clock
from fake_pipeline import message, processed

LEAD = "crm.create_lead"
TASK = "crm.create_followup_task"


def record(**changes: object) -> EnquiryRecord:
    base = EnquiryRecord(
        gmail_id="m1",
        thread_id="t1",
        sender="kari@fjordbakeri.no",
        subject="Quote",
        received_at="2026-11-20T00:00:00.000000Z",
        processing_status="processed",
        attempts=1,
        error_code=None,
        extraction_status="ok",
        block_reason=None,
        contact_name="Kari Nordmann",
        company="Fjord Bakeri",
        intent="sales_enquiry",
        summary="Office cleaning",
        services=("Office cleaning",),
        classification="qualified",
        classification_reason="essentials_present",
        missing=(),
        priority="medium",
        duplicate_status="no_match",
        duplicate_reason="nothing_found",
        recommendations=(),
        lead_skip=None,
        task_skip=None,
        sync_run_id=None,
        first_seen_at="2026-11-20T00:00:00.000000Z",
        processed_at="2026-11-20T00:00:00.000000Z",
        priority_reason="relevant_enquiry",
        service_fit="in_scope",
        urgency_reason="no_urgency_found",
        urgency_phrase=None,
        urgency_days=None,
    )
    return replace(base, **changes)


def action(
    row_id: int, status: str, kind: str = LEAD, error_code: str | None = None, attempts: int = 0
) -> ActionSummary:
    return ActionSummary(
        row_id=row_id,
        kind=kind,
        version=1,
        status=status,
        attempts=attempts,
        depends_on=None if kind == LEAD else 1,
        enquiry_id="m1",
        payload_hash="0" * 64,
        error_code=error_code,
        external_id=None,
        created_at="2026-11-20T00:00:00.000000Z",
        updated_at="2026-11-20T00:00:00.000000Z",
    )


def stage_of(*actions: ActionSummary, **changes: object) -> EnquiryStage:
    return enquiry_stage(record(**changes), tuple(actions))


# To decide


@pytest.mark.parametrize(
    ("status", "step"),
    [
        ("proposed", "approve"),
        ("expired", "approve_again"),
        ("approved", "add_to_salesforce"),
        ("retry_allowed", "try_again"),
    ],
)
def test_an_open_action_asks_for_its_next_decision(status: str, step: str) -> None:
    assert stage_of(action(1, status)) == EnquiryStage("to_decide", step, 1)


def test_the_lead_comes_before_its_task() -> None:
    assert stage_of(action(1, "approved"), action(2, "proposed", TASK)) == EnquiryStage(
        "to_decide", "add_to_salesforce", 1
    )
    assert stage_of(action(1, "succeeded"), action(2, "proposed", TASK)) == EnquiryStage(
        "to_decide", "approve", 2
    )


def test_a_superseded_version_is_ignored() -> None:
    assert stage_of(action(1, "superseded"), action(3, "proposed")) == EnquiryStage(
        "to_decide", "approve", 3
    )


# Needs attention: problems before pending decisions


@pytest.mark.parametrize(
    ("problem", "step"),
    [
        (action(1, "outcome_unknown", error_code="timeout"), "check_salesforce"),
        (action(1, "failed", error_code="DUPLICATE_VALUE", attempts=1), "check_salesforce"),
        (action(1, "failed", error_code="key_exists", attempts=1), "check_salesforce"),
        (action(1, "needs_review", error_code="crm_changed"), "review_in_salesforce"),
        (action(1, "failed", error_code="DUPLICATES_DETECTED", attempts=1), "not_added"),
        (action(1, "failed", error_code="FIELD_CUSTOM_VALIDATION_EXCEPTION"), "not_added"),
        (action(1, "failed", error_code="REQUEST_LIMIT_EXCEEDED", attempts=3), "not_added"),
        (action(1, "failed", error_code="REQUEST_LIMIT_EXCEEDED", attempts=1), "retry_possible"),
        (action(1, "failed", error_code="UNABLE_TO_LOCK_ROW", attempts=2), "retry_possible"),
        (action(1, "not_sent", error_code="crm_unavailable", attempts=1), "retry_possible"),
        (action(1, "executing", attempts=1), "adding_in_progress"),
    ],
)
def test_a_problem_needs_attention_even_with_open_decisions(
    problem: ActionSummary, step: str
) -> None:
    pending = action(2, "proposed", TASK)

    assert stage_of(problem) == EnquiryStage("needs_attention", step, 1)
    assert stage_of(problem, pending) == EnquiryStage("needs_attention", step, 1)


def test_the_most_urgent_problem_is_named() -> None:
    unknown = action(2, "outcome_unknown", TASK)
    review = action(1, "needs_review")
    retry = action(1, "not_sent")

    assert stage_of(review, unknown).next_step == "check_salesforce"
    assert stage_of(review, unknown).row_id == 2
    assert stage_of(retry, action(2, "needs_review", TASK)).next_step == "review_in_salesforce"
    assert stage_of(action(1, "executing"), action(2, "not_sent", TASK)).next_step == (
        "retry_possible"
    )


def test_equal_problems_name_the_first_action() -> None:
    assert stage_of(action(1, "needs_review"), action(2, "needs_review", TASK)).row_id == 1


@pytest.mark.parametrize(
    ("attempts", "step"),
    [(1, "processing_retrying"), (2, "processing_retrying"), (3, "processing_failed")],
)
def test_failed_processing_needs_attention(attempts: int, step: str) -> None:
    assert stage_of(processing_status="failed", attempts=attempts, extraction_status=None) == (
        EnquiryStage("needs_attention", step)
    )


# Done: added only when something was added


def test_done_resolutions_never_count_rejected_work_as_added() -> None:
    assert stage_of(action(1, "succeeded")) == EnquiryStage("done", None, resolution="added")
    assert stage_of(action(1, "succeeded"), action(2, "succeeded", TASK)).resolution == "added"
    assert stage_of(action(1, "succeeded"), action(2, "rejected", TASK)).resolution == (
        "partly_added"
    )
    assert stage_of(action(1, "rejected"), action(2, "rejected", TASK)).resolution == "declined"
    assert stage_of(action(1, "superseded"), action(3, "rejected")).resolution == "declined"


# No proposals


@pytest.mark.parametrize(
    ("changes", "expected"),
    [
        (
            {"extraction_status": "blocked", "block_reason": "refusal", "classification": None},
            EnquiryStage("needs_attention", "read_manually"),
        ),
        (
            {"classification": "needs_clarification"},
            EnquiryStage("needs_attention", "clarify_with_customer"),
        ),
        ({"classification": "manual_review"}, EnquiryStage("needs_attention", "manual_review")),
        (
            {"classification": "not_a_lead", "duplicate_status": None},
            EnquiryStage("done", None, resolution="not_a_lead"),
        ),
        (
            {"duplicate_status": "possible_match"},
            EnquiryStage("needs_attention", "check_possible_match"),
        ),
        (
            {"duplicate_status": "ambiguous"},
            EnquiryStage("needs_attention", "check_possible_match"),
        ),
        (
            {"duplicate_status": "exact_match"},
            EnquiryStage("done", None, resolution="existing_customer"),
        ),
        (
            {"duplicate_status": "lookup_failed"},
            EnquiryStage("needs_attention", "crm_check_incomplete"),
        ),
        (
            {"duplicate_status": "incomplete_search"},
            EnquiryStage("needs_attention", "crm_check_incomplete"),
        ),
        ({"duplicate_status": None}, EnquiryStage("needs_attention", "crm_check_incomplete")),
        ({}, EnquiryStage("needs_attention", "manual_review")),
    ],
)
def test_an_enquiry_without_proposals(changes: dict, expected: EnquiryStage) -> None:
    assert stage_of(**changes) == expected


# Every combination of two actions


STATUSES = [
    ("proposed", None, 0),
    ("approved", None, 0),
    ("expired", None, 0),
    ("retry_allowed", "record_absent", 1),
    ("executing", None, 1),
    ("succeeded", None, 1),
    ("rejected", None, 0),
    ("superseded", None, 0),
    ("failed", "DUPLICATE_VALUE", 1),
    ("failed", "REQUEST_LIMIT_EXCEEDED", 1),
    ("failed", "REQUEST_LIMIT_EXCEEDED", 3),
    ("failed", "DUPLICATES_DETECTED", 1),
    ("not_sent", "crm_unavailable", 1),
    ("outcome_unknown", "timeout", 1),
    ("needs_review", "crm_changed", 1),
]
OPEN = {"proposed", "approved", "expired", "retry_allowed"}
PROBLEMS = {"executing", "failed", "not_sent", "outcome_unknown", "needs_review"}


@pytest.mark.parametrize(("first", "second"), list(itertools.product(STATUSES, STATUSES)))
def test_every_combination_is_consistent(first: tuple, second: tuple) -> None:
    actions = (
        action(1, first[0], LEAD, first[1], first[2]),
        action(2, second[0], TASK, second[1], second[2]),
    )
    result = enquiry_stage(record(), actions)
    statuses = {a.status for a in actions} - {"superseded"}

    assert result.stage in STAGES
    assert (result.next_step is None) == (result.stage == "done")
    assert (result.resolution is not None) == (result.stage == "done")
    if statuses & PROBLEMS:
        assert result.stage == "needs_attention"
        assert result.row_id in {a.row_id for a in actions if a.status in PROBLEMS}
    elif statuses & OPEN:
        assert result.stage == "to_decide"
        first_open = min(a.row_id for a in actions if a.status in OPEN)
        assert result.row_id == first_open
    if result.stage == "done" and statuses:
        assert statuses <= {"succeeded", "rejected"}
        succeeded = "succeeded" in statuses
        assert (result.resolution in ("added", "partly_added")) == succeeded
        assert (result.resolution == "added") == (statuses == {"succeeded"})


# Through the real store and service


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    connection = store.connect(tmp_path / "leadops.db")
    yield connection
    connection.close()


def test_stages_follow_the_real_workflow(conn: sqlite3.Connection) -> None:
    clock = Clock()
    app = AppService(conn, ttl=timedelta(hours=24), clock=clock)
    raw = message()
    recorded = enquiries.process_and_record(conn, processed(raw=raw), raw, now=NOW)
    lead_row, task_row = recorded.stored.lead_row, recorded.stored.task_row
    assert lead_row is not None

    first = app.enquiry(raw.gmail_id).stage
    assert first == EnquiryStage("to_decide", "approve", lead_row)

    app.reject(lead_row, store.get_action(conn, lead_row).payload_hash, _faisa())
    if task_row is not None:
        assert app.enquiry(raw.gmail_id).stage == EnquiryStage("to_decide", "approve", task_row)
        app.reject(task_row, store.get_action(conn, task_row).payload_hash, _faisa())
    # The CRM decisions are made; the customer reply is decided on its own.
    reply_row = next(
        row
        for (row,) in conn.execute(
            "SELECT row_id FROM actions WHERE kind = 'mail.create_reply_draft'"
        )
    )
    assert app.enquiry(raw.gmail_id).stage == EnquiryStage("to_decide", "review_reply", reply_row)
    app.reject(reply_row, store.get_action(conn, reply_row).payload_hash, _faisa())
    assert app.enquiry(raw.gmail_id).stage == EnquiryStage("done", None, resolution="declined")

    overview = app.overview()
    assert dict(overview.enquiries_by_stage) == {"to_decide": 0, "needs_attention": 0, "done": 1}
    assert [view.stage.resolution for view in app.enquiries()] == ["declined"]


def test_an_approval_moves_the_next_step_to_adding(conn: sqlite3.Connection) -> None:
    app = AppService(conn, ttl=timedelta(hours=24), clock=Clock())
    raw = message()
    lead_row = enquiries.process_and_record(conn, processed(raw=raw), raw, now=NOW).stored.lead_row

    app.approve(lead_row, store.get_action(conn, lead_row).payload_hash, _faisa())

    assert app.enquiry(raw.gmail_id).stage == EnquiryStage(
        "to_decide", "add_to_salesforce", lead_row
    )


def test_a_failed_processing_record_needs_attention(conn: sqlite3.Connection) -> None:
    app = AppService(conn, ttl=timedelta(hours=24), clock=Clock())
    enquiries.record_failure(conn, "gone1", "TimeoutError", now=NOW)

    assert app.enquiry("gone1").stage == EnquiryStage("needs_attention", "processing_retrying")


def _faisa():
    from leadops.actions.authorization import Reviewer

    return Reviewer("faisa", "dashboard")
