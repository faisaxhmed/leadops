"""Proposal building from real pipeline results (fake model replies, fake read-only CRM)."""

import logging
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import anyio
import pytest
from mcp.shared.exceptions import McpError
from mcp.types import ErrorData

from leadops.actions import proposals, store
from leadops.actions.authorization import AuthorizationService, Reviewer
from leadops.actions.envelope import (
    LeadRef,
    RecordRef,
    canonical_json,
    lead_key,
    payload_hash,
    task_key,
)
from leadops.actions.proposals import action_id_for, build_proposals, store_proposals
from leadops.crm.search import SEARCH_LIMIT, SearchValidationError, parse_search_criteria
from leadops.duplicates import Candidate, DuplicateAssessment
from leadops.pipeline import EnquiryResult, process_enquiry

from fake_pipeline import (
    ACCOUNT,
    CONTACT,
    CUSTOMER_TEXT,
    EXTRACTED_EMAIL,
    GMAIL_ID,
    LEAD,
    PROFILE,
    SENDER,
    FakeCrm,
    FakeDrafting,
    FakeExtraction,
    RefusingExtraction,
    exact_crm,
    match,
    message,
    processed,
)

NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)


@pytest.fixture
def conn(tmp_path: Path) -> Any:
    connection = store.connect(tmp_path / "leadops.db")
    yield connection
    connection.close()


# Eligible: a qualified enquiry with a complete lookup that found nothing


def test_a_qualified_new_enquiry_gives_a_lead_and_a_dependent_task() -> None:
    result = processed()
    assert result.duplicates is not None and result.duplicates.reason == "nothing_found"
    plan = build_proposals(result, message())

    assert (plan.lead_skip, plan.task_skip) == (None, None)
    lead, task = plan.lead, plan.task
    assert lead is not None and task is not None
    assert lead.payload.model_dump() == {
        "first_name": "Ingrid",
        "last_name": "Holm",
        "company": "Nordvik Logistics",
        "email": EXTRACTED_EMAIL,
        "lead_source": proposals.LEAD_SOURCE,
        "status": proposals.LEAD_STATUS,
        "allow_duplicate_save": False,
    }
    assert lead.review_flags == ("name_split_suggested",)
    assert lead.target.key == lead_key(GMAIL_ID)
    assert lead.basis.duplicate_status == "no_match" and lead.basis.candidate_ids == ()
    assert {(s.criterion, s.value) for s in lead.basis.searches} == {
        ("email", EXTRACTED_EMAIL),
        ("email", SENDER),
        ("email_domain", "nordvik.example"),
        ("email_domain", "nordvik-logistics.example"),
        ("company", "Nordvik Logistics"),
    }
    assert task.payload.who == LeadRef(lead_key=lead_key(GMAIL_ID))
    assert task.basis == lead.basis
    assert task.target.key == task_key(task.action_id)
    assert (task.payload.priority, task.payload.status) == ("High", "Not Started")
    assert task.payload.subject == "Follow up on enquiry: Office cleaning"
    assert task.review_flags == ()


def test_basis_values_pass_the_search_validator_unchanged() -> None:
    plan = build_proposals(processed(), message())
    assert plan.lead is not None
    for search in plan.lead.basis.searches:
        criteria = parse_search_criteria(**{search.criterion: search.value})
        assert getattr(criteria, search.criterion) == search.value


def test_medium_priority_gives_a_normal_task() -> None:
    plan = build_proposals(processed(timeline=None), message())
    assert plan.task is not None and plan.task.payload.priority == "Normal"


@pytest.mark.parametrize(
    ("name", "first", "last"),
    [
        ("Ingrid", None, "Ingrid"),
        ("Anne Marie Holm", "Anne Marie", "Holm"),
        ("  Ingrid   Holm ", "Ingrid", "Holm"),
    ],
)
def test_names_are_split_as_a_reviewed_suggestion(name: str, first: str | None, last: str) -> None:
    plan = build_proposals(processed(contact_name=name), message())
    assert plan.lead is not None
    assert (plan.lead.payload.first_name, plan.lead.payload.last_name) == (first, last)
    assert plan.lead.review_flags == ("name_split_suggested",)


def test_a_name_too_long_for_salesforce_is_not_proposed() -> None:
    plan = build_proposals(processed(contact_name="Ingrid " + "H" * 81), message())
    assert (plan.lead, plan.lead_skip) == (None, "invalid_lead_fields")
    assert plan.task_skip == "lead_not_proposed"


# Determinism and storage


def test_building_twice_gives_identical_envelopes() -> None:
    first = build_proposals(processed(), message())
    second = build_proposals(processed(), message())
    assert first == second
    assert first.lead is not None and second.lead is not None
    assert canonical_json(first.lead) == canonical_json(second.lead)
    assert payload_hash(first.task) == payload_hash(second.task)  # type: ignore[arg-type]


def test_action_ids_are_stable_version_4_uuids() -> None:
    lead_id = action_id_for(GMAIL_ID, "crm.create_lead")
    assert lead_id == action_id_for(GMAIL_ID, "crm.create_lead")
    assert lead_id.version == 4
    assert lead_id != action_id_for(GMAIL_ID, "crm.create_followup_task")
    assert lead_id != action_id_for("18c2f0a9b7d3e1f5", "crm.create_lead")


def test_stored_proposals_keep_the_dependency_and_are_not_approved(
    conn: sqlite3.Connection,
) -> None:
    plan = build_proposals(processed(), message())
    stored = store_proposals(conn, plan, actor="proposer", now=NOW)
    assert stored.created and stored.lead_row and stored.task_row
    lead, task = store.get_action(conn, stored.lead_row), store.get_action(conn, stored.task_row)
    assert (lead.status, task.status) == ("proposed", "proposed")
    assert task.depends_on == stored.lead_row and lead.depends_on is None
    assert lead.canonical_payload == canonical_json(plan.lead)  # type: ignore[arg-type]
    for table in ("authorizations", "executions"):
        assert conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0


def test_storing_the_same_plan_again_creates_nothing(conn: sqlite3.Connection) -> None:
    plan = build_proposals(processed(), message())
    first = store_proposals(conn, plan, actor="proposer", now=NOW)
    again = store_proposals(conn, build_proposals(processed(), message()), actor="p", now=NOW)
    assert (again.lead_row, again.task_row, again.created) == (
        first.lead_row,
        first.task_row,
        False,
    )
    assert conn.execute("SELECT count(*) FROM actions").fetchone()[0] == 2


def test_a_dependent_task_cannot_run_before_its_lead(conn: sqlite3.Connection) -> None:
    stored = store_proposals(
        conn, build_proposals(processed(), message()), actor="proposer", now=NOW
    )
    service = AuthorizationService(conn, ttl=timedelta(hours=24), clock=lambda: NOW)
    for row_id in (stored.lead_row, stored.task_row):
        service.grant(row_id, store.get_action(conn, row_id).payload_hash, Reviewer("faisa", "cli"))
    with pytest.raises(store.StateConflict):
        store.claim(conn, stored.task_row, now=NOW)  # type: ignore[arg-type]


def test_an_empty_plan_stores_nothing(conn: sqlite3.Connection) -> None:
    plan = build_proposals(processed(company_name=None), message())
    assert store_proposals(conn, plan, actor="p", now=NOW).created is False
    assert conn.execute("SELECT count(*) FROM actions").fetchone()[0] == 0


# Exact match: a task for the matched person, never a Lead


def test_an_exact_match_gives_a_task_for_the_matched_contact_only() -> None:
    result = processed(exact_crm())
    assert result.duplicates is not None and result.duplicates.status == "exact_match"
    plan = build_proposals(result, message())
    assert (plan.lead, plan.lead_skip) == (None, "crm_match_found")
    assert plan.task is not None and plan.task_skip is None
    assert plan.task.payload.who == RecordRef(record_id=CONTACT)
    assert plan.task.basis.duplicate_status == "exact_match"
    assert set(plan.task.basis.candidate_ids) == {CONTACT, LEAD}


def test_stored_exact_match_task_has_no_dependency(conn: sqlite3.Connection) -> None:
    stored = store_proposals(
        conn, build_proposals(processed(exact_crm()), message()), actor="p", now=NOW
    )
    assert stored.lead_row is None
    assert store.get_action(conn, stored.task_row).depends_on is None  # type: ignore[arg-type]


def test_an_exact_match_on_an_account_gives_no_task() -> None:
    result = processed(exact_crm())
    assert result.duplicates is not None
    account = Candidate(
        record_id=ACCOUNT, record_type="Account", evidence=("email_extracted",), company="equal"
    )
    duplicates = DuplicateAssessment(
        status="exact_match",
        reason="unique_email_match",
        primary_record_id=ACCOUNT,
        candidates=(account,),
        searched=result.duplicates.searched,
    )
    plan = build_proposals(result.model_copy(update={"duplicates": duplicates}), message())
    assert (plan.task, plan.task_skip) == (None, "target_not_person")


# Never a write when CRM results are ambiguous, incomplete or unavailable


@pytest.mark.parametrize(
    ("crm", "status", "lead_skip", "task_skip"),
    [
        (
            FakeCrm({"nordvik.example": [match(LEAD, "Lead", "Nordvik Logistics")]}),
            "possible_match",
            "crm_match_found",
            "no_followup_recommended",
        ),
        (
            FakeCrm(
                {
                    EXTRACTED_EMAIL: [match(CONTACT, "Contact", "Nordvik Logistics")],
                    SENDER: [match("003000000000009AAA", "Contact", "Nordvik Logistics")],
                }
            ),
            "ambiguous",
            "crm_match_found",
            "no_followup_recommended",
        ),
        (
            FakeCrm({EXTRACTED_EMAIL: [match(CONTACT, "Contact", "Other Company")]}),
            "ambiguous",
            "crm_match_found",
            "no_followup_recommended",
        ),
        (
            FakeCrm({"Nordvik Logistics": [match(LEAD, "Lead", "Nordvik Logistics Group")]}),
            "no_match",
            "crm_match_found",
            "lead_not_proposed",
        ),
        (
            FakeCrm({"nordvik.example": McpError(ErrorData(code=-1, message="down"))}),
            "lookup_failed",
            "lookup_failed",
            "no_followup_recommended",
        ),
        (
            FakeCrm(
                {
                    "Nordvik Logistics": [
                        match(f"00Q0000000000{index:02d}AAA", "Lead", "Nordvik Logistics Group")
                        for index in range(SEARCH_LIMIT)
                    ]
                }
            ),
            "incomplete_search",
            "lookup_incomplete",
            "no_followup_recommended",
        ),
    ],
    ids=[
        "possible",
        "two-email-matches",
        "company-conflict",
        "partial-only",
        "failed",
        "truncated",
    ],
)
def test_unclear_crm_results_give_no_proposal(
    crm: FakeCrm, status: str, lead_skip: str, task_skip: str
) -> None:
    result = processed(crm)
    assert result.duplicates is not None and result.duplicates.status == status
    plan = build_proposals(result, message())
    assert (plan.lead, plan.task, plan.lead_skip, plan.task_skip) == (
        None,
        None,
        lead_skip,
        task_skip,
    )


def test_no_crm_session_gives_no_proposal() -> None:
    async def go() -> EnquiryResult:
        return await process_enquiry(
            message(),
            extraction_model=FakeExtraction(),
            drafting_model=FakeDrafting(),
            profile=PROFILE,
            crm_session=None,
        )

    plan = build_proposals(anyio.run(go), message())
    assert (plan.lead, plan.task, plan.lead_skip) == (None, None, "lookup_not_run")


# Incomplete or ineligible enquiries


@pytest.mark.parametrize(
    ("fields", "lead_skip", "task_skip"),
    [
        ({"company_name": None}, "not_qualified", "no_followup_recommended"),
        ({"contact_name": None}, "contact_name_missing", "lead_not_proposed"),
        ({"email": None}, "email_not_extracted", "lead_not_proposed"),
        ({"email": "not an address"}, "email_not_extracted", "lead_not_proposed"),
        (
            {"intent": "other", "intent_detail": "Pest control", "requirements": ["Pest control"]},
            "not_qualified",
            "no_followup_recommended",
        ),
    ],
)
def test_incomplete_or_ineligible_enquiries_give_no_lead(
    fields: dict[str, Any], lead_skip: str, task_skip: str
) -> None:
    plan = build_proposals(processed(**fields), message())
    assert (plan.lead, plan.lead_skip) == (None, lead_skip)
    assert (plan.task, plan.task_skip) == (None, task_skip)


def test_a_newsletter_gives_no_proposal() -> None:
    result = processed(
        raw=message(headers={"list-unsubscribe": "present"}),
        intent="other",
        intent_detail="Autumn offers",
        requirements=None,
    )
    plan = build_proposals(result, message(headers={"list-unsubscribe": "present"}))
    assert (plan.lead_skip, plan.task_skip) == ("not_qualified", "no_followup_recommended")


def test_a_blocked_extraction_gives_no_proposal() -> None:
    plan = build_proposals(processed(extraction=RefusingExtraction()), message())
    assert (plan.lead, plan.task) == (None, None)
    assert plan.lead_skip == "extraction_blocked"


# Basis searches must be the ones that ran, and re-runnable


def test_a_different_email_than_the_one_processed_is_refused() -> None:
    result = processed()
    with pytest.raises(ValueError):
        build_proposals(result, message().model_copy(update={"gmail_id": "other"}))


def test_searches_that_cannot_be_rebuilt_give_no_proposal() -> None:
    result = processed()
    # Same message ID, but the sender now equals the extracted address, so the sender
    # search would not be planned: the rebuilt plan differs from what ran.
    plan = build_proposals(result, message(sender=EXTRACTED_EMAIL))
    assert (plan.lead, plan.task) == (None, None)
    assert plan.lead_skip == "plan_mismatch"


def test_a_value_the_search_validator_rejects_gives_no_proposal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    result = processed()

    class Rejected(SearchValidationError):
        def __init__(self) -> None:
            Exception.__init__(self, "company: rejected")
            self.field, self.problem = "company", "rejected"

    def reject(**criteria: str) -> Any:
        if "company" in criteria:
            raise Rejected()
        return parse_search_criteria(**criteria)

    monkeypatch.setattr(proposals, "parse_search_criteria", reject)
    plan = build_proposals(result, message())
    assert (plan.lead, plan.task, plan.lead_skip) == (None, None, "search_not_revalidatable")


# No model and no CRM involvement


def test_building_makes_no_model_or_crm_call() -> None:
    extraction, crm = FakeExtraction(), FakeCrm()

    async def go() -> EnquiryResult:
        return await process_enquiry(
            message(),
            extraction_model=extraction,
            drafting_model=FakeDrafting(),
            profile=PROFILE,
            crm_session=crm,
        )

    result = anyio.run(go)
    calls = (extraction.calls, len(crm.calls))
    build_proposals(result, message())
    assert (extraction.calls, len(crm.calls)) == calls


def test_building_logs_codes_only(caplog: pytest.LogCaptureFixture) -> None:
    result = processed()
    with caplog.at_level(logging.DEBUG, logger="leadops.actions"):
        build_proposals(result, message())
        build_proposals(processed(exact_crm()), message())
    assert caplog.text
    for text in CUSTOMER_TEXT:
        assert text not in caplog.text
