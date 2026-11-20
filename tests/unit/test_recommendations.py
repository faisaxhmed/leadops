from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from leadops.business_profile import BusinessProfile
from leadops.crm.projection import SearchMatch
from leadops.drafting import Draft, DraftOutcome, DraftRequest, DraftSkip, plan_draft
from leadops.duplicates import (
    DuplicateAssessment,
    SearchOutcome,
    assess_duplicates,
    plan_duplicate_searches,
)
from leadops.extraction import ExtractionResult, LeadDetails
from leadops.extraction_pipeline import AttemptRecord, ExtractionOutcome
from leadops.integrations.gmail_adapter import RawEmail
from leadops.qualification import QualificationResult, message_signals, qualify
from leadops.recommendations import (
    ACTION_ORDER,
    Evidence,
    Recommendation,
    RecommendationSet,
    recommend,
    reply_appropriate,
)

PROFILE = BusinessProfile.model_validate(
    {
        "name": "Brightwell Facility Services",
        "service_area": "Testville",
        "reply_tone": "Friendly",
        "services": [{"name": "Office cleaning"}],
        "excluded_services": [{"name": "Pest control"}],
        "urgency": {"max_days": 14, "phrases": ["asap", "next week"]},
    }
)
SENDER = "ingrid@nordvik-logistics.example"
EXAMPLE: dict[str, Any] = {
    "contact_name": "Ingrid Holm",
    "company_name": "Nordvik Logistics",
    "email": "ingrid.holm@nordvik.example",
    "intent": "sales_enquiry",
    "intent_detail": "Regular office cleaning",
    "timeline": "Start next week",
    "requirements": ["Office cleaning twice per week", "Windows monthly"],
}
CONTACT = "003000000000001AAA"
LEAD = "00Q000000000002AAA"


def extraction(**fields: Any) -> ExtractionOutcome:
    return ExtractionOutcome(
        status="ok",
        result=ExtractionResult(details=LeadDetails(**{**EXAMPLE, **fields})),
        attempts=(AttemptRecord(attempt=1, outcome="usable", latency_ms=1.0),),
    )


BLOCKED = ExtractionOutcome(
    status="blocked",
    block_reason="refusal",
    attempts=(AttemptRecord(attempt=1, outcome="refusal", latency_ms=1.0),),
)


def raw_email(sender: str = SENDER, headers: dict[str, str] | None = None) -> RawEmail:
    return RawEmail(
        gmail_id="msg-1",
        thread_id="thread-1",
        rfc_message_id=None,
        from_address=sender,
        subject="",
        received_at=datetime(2026, 11, 20, tzinfo=UTC),
        body_text="",
        automation_headers=headers or {},
    )


def qualified(
    outcome: ExtractionOutcome, sender: str = SENDER, headers: dict[str, str] | None = None
) -> QualificationResult:
    return qualify(outcome, message_signals(raw_email(sender, headers)), PROFILE)


def match(record_id: str, record_type: Any, company: str, account_id: str | None = None) -> Any:
    return SearchMatch(
        record_id=record_id,
        record_type=record_type,
        account_id=account_id,
        company_name=company,
        status=None,
        last_activity_date=None,
        matched_criteria=["email"],
    )


def duplicates(
    outcome: ExtractionOutcome, sender: str = SENDER, **by_kind: Any
) -> DuplicateAssessment:
    plan = plan_duplicate_searches(outcome.result.details, raw_email(sender))
    results = []
    for search in plan.searches:
        value = by_kind.get(search.kind, [])
        if value == "failed":
            results.append(SearchOutcome(kind=search.kind, failed=True))
        else:
            results.append(SearchOutcome(kind=search.kind, matches=tuple(value)))
    return assess_duplicates(plan, tuple(results))


def draft_ok(kind: Any = "reply", warnings: tuple = (), omitted: tuple = ()) -> DraftOutcome:
    return DraftOutcome(
        status="ok",
        kind=kind,
        required_topics=("company",) if kind == "clarification" else (),
        draft=Draft(body="Hi"),
        warnings=warnings,
        omitted_fields=omitted,
    )


DRAFT_BLOCKED = DraftOutcome(
    status="blocked",
    block_reason="policy_violation",
    kind="reply",
    violations=("follow_up_promise", "date_not_stated"),
)

OK = extraction()
QUAL = qualified(OK)
NO_MATCH = duplicates(OK)
EXACT = duplicates(OK, extracted_email=[match(CONTACT, "Contact", "Nordvik Logistics AS")])
AMBIGUOUS = duplicates(
    OK,
    extracted_email=[
        match(CONTACT, "Contact", "Nordvik Logistics AS"),
        match(LEAD, "Lead", "Nordvik Logistics"),
    ],
)
POSSIBLE = duplicates(OK, company=[match(LEAD, "Lead", "Nordvik Logistics")])
FAILED = duplicates(OK, company="failed")
TRUNCATED = duplicates(
    OK, company=[match(f"001{n:015d}", "Account", f"Clean {n}") for n in range(10)]
)


def find(result: RecommendationSet, action: str) -> Recommendation:
    return next(item for item in result.recommendations if item.action == action)


def values(item: Recommendation, code: str) -> list[str | None]:
    return [evidence.value for evidence in item.evidence if evidence.code == code]


# --- Blocked, not a lead, manual review ------------------------------------------------


def test_blocked_extraction_is_handled_manually_only() -> None:
    result = recommend(BLOCKED)

    assert result.actions == ("handle_manually",)
    item = result.recommendations[0]
    assert (item.reason, item.urgency) == ("refusal", "normal")
    assert values(item, "block_reason") == ["refusal"]


def test_blocked_extraction_cannot_have_later_outcomes() -> None:
    with pytest.raises(ValueError, match="no later outcomes"):
        recommend(BLOCKED, qualification=QUAL)


def test_ok_extraction_needs_its_qualification() -> None:
    with pytest.raises(ValueError, match="qualification"):
        recommend(OK)


def test_support_request_is_routed_to_support_only() -> None:
    outcome = extraction(intent="support_request")

    result = recommend(outcome, qualified(outcome), NO_MATCH, DraftSkip(reason="not_a_lead"))

    assert result.actions == ("route_to_support",)
    assert result.recommendations[0].urgency == "normal"


@pytest.mark.parametrize(
    ("fields", "headers", "reason"),
    [
        ({"intent": "other", "intent_detail": "News", "requirements": None}, None,
         "not_an_enquiry"),
        ({}, {"auto-submitted": "auto-replied"}, "automated_message"),
        ({"intent_detail": "Pest control", "requirements": None}, None, "out_of_scope_service"),
    ],
)  # fmt: skip
def test_other_non_leads_get_no_lead_action_only(
    fields: dict, headers: dict | None, reason: str
) -> None:
    outcome = extraction(**fields)

    result = recommend(outcome, qualified(outcome, headers=headers), AMBIGUOUS)

    assert result.actions == ("no_lead_action",)
    assert (result.recommendations[0].reason, result.recommendations[0].urgency) == (
        reason,
        "low",
    )


def test_manual_review_keeps_duplicate_advice_but_no_lead_actions() -> None:
    outcome = extraction(intent="partnership")

    result = recommend(outcome, qualified(outcome), AMBIGUOUS, DraftSkip(reason="manual_review"))

    assert result.actions == ("manual_review", "investigate_duplicate")
    assert find(result, "manual_review").reason == "partnership"


def test_manual_review_with_a_clean_lookup_is_manual_review_only() -> None:
    outcome = extraction(intent="partnership")

    result = recommend(outcome, qualified(outcome), EXACT)

    assert result.actions == ("manual_review",)


# --- Qualified leads ---------------------------------------------------------------------


def test_qualified_high_priority_with_exact_match() -> None:
    result = recommend(OK, QUAL, EXACT, draft_ok())

    assert result.actions == ("review_high_priority", "review_draft", "consider_followup_task")
    assert all(item.urgency == "high" for item in result.recommendations)
    task = find(result, "consider_followup_task")
    assert task.reason == "qualified_existing_record"
    assert values(task, "existing_record") == [CONTACT]


def test_qualified_medium_priority_with_no_match() -> None:
    outcome = extraction(timeline=None)

    result = recommend(outcome, qualified(outcome), NO_MATCH, draft_ok())

    assert result.actions == ("review_draft", "consider_followup_task")
    assert all(item.urgency == "normal" for item in result.recommendations)
    assert find(result, "consider_followup_task").reason == "qualified_new"
    assert values(find(result, "consider_followup_task"), "existing_record") == []


@pytest.mark.parametrize(
    ("assessment", "action", "reason"),
    [
        (AMBIGUOUS, "investigate_duplicate", "multiple_email_matches"),
        (POSSIBLE, "investigate_duplicate", "domain_or_company_match"),
        (FAILED, "retry_crm_lookup", "search_failed"),
        (TRUNCATED, "retry_crm_lookup", "search_truncated"),
        (None, "retry_crm_lookup", "lookup_not_run"),
    ],
)
def test_open_duplicate_questions_block_the_followup_task(
    assessment: DuplicateAssessment | None, action: str, reason: str
) -> None:
    result = recommend(OK, QUAL, assessment, draft_ok())

    assert action in result.actions
    assert "consider_followup_task" not in result.actions
    assert find(result, action).reason == reason


def test_duplicate_evidence_lists_candidates_and_failed_or_truncated_searches() -> None:
    ambiguous = find(recommend(OK, QUAL, AMBIGUOUS, draft_ok()), "investigate_duplicate")
    failed = find(recommend(OK, QUAL, FAILED, draft_ok()), "retry_crm_lookup")
    truncated = find(recommend(OK, QUAL, TRUNCATED, draft_ok()), "retry_crm_lookup")

    assert values(ambiguous, "status") == ["ambiguous"]
    assert values(ambiguous, "candidate") == [CONTACT, LEAD]
    assert values(failed, "failed") == ["company"]
    assert values(truncated, "truncated") == ["company"]


def test_exact_match_is_never_an_update_recommendation() -> None:
    result = recommend(OK, QUAL, EXACT, draft_ok())

    assert not any("update" in action for action in result.actions)
    assert not any("update" in item.reason for item in result.recommendations)


# --- Missing information and drafts ------------------------------------------------------


def test_needs_clarification_requests_the_missing_items_without_a_task() -> None:
    outcome = extraction(company_name=None)

    result = recommend(outcome, qualified(outcome), NO_MATCH, draft_ok("clarification"))

    assert result.actions == (
        "review_high_priority",
        "request_missing_information",
        "review_draft",
    )
    assert values(find(result, "request_missing_information"), "missing") == ["company"]
    assert find(result, "review_draft").reason == "clarification_drafted"


def test_missing_contact_requests_information_and_expects_no_draft() -> None:
    outcome = extraction(email=None)
    qualification = qualified(outcome, sender="noreply@nordvik.example")

    result = recommend(outcome, qualification, NO_MATCH, DraftSkip(reason="no_contact"))

    assert result.actions == ("review_high_priority", "request_missing_information")
    assert values(find(result, "request_missing_information"), "missing") == ["contact"]


def test_low_priority_clarification_has_low_urgency() -> None:
    outcome = extraction(intent_detail="Help with our premises", requirements=None)

    result = recommend(outcome, qualified(outcome), NO_MATCH, draft_ok("clarification"))

    assert result.actions == ("request_missing_information", "review_draft")
    assert all(item.urgency == "low" for item in result.recommendations)


def test_blocked_draft_means_writing_the_reply_manually_with_its_codes() -> None:
    result = recommend(OK, QUAL, EXACT, DRAFT_BLOCKED)

    item = find(result, "write_reply_manually")
    assert "review_draft" not in result.actions
    assert item.reason == "policy_violation"
    assert values(item, "violation") == ["follow_up_promise", "date_not_stated"]


def test_missing_draft_means_writing_the_reply_manually() -> None:
    result = recommend(OK, QUAL, EXACT)

    assert find(result, "write_reply_manually").reason == "draft_not_run"


def test_draft_warnings_are_kept_as_evidence() -> None:
    draft = draft_ok(warnings=("omitted_uncertain_inputs",), omitted=("contact_name",))

    item = find(recommend(OK, QUAL, EXACT, draft), "review_draft")

    assert values(item, "warning") == ["omitted_uncertain_inputs"]


# --- Safety of the output ----------------------------------------------------------------


def test_recommendations_hold_no_customer_text_or_dates() -> None:
    dumped = recommend(OK, QUAL, EXACT, draft_ok()).model_dump_json()

    for text in ("Ingrid", "Nordvik", "nordvik.example", "next week", "Office cleaning", "2026"):
        assert text not in dumped


def test_every_combination_is_ordered_and_consistent() -> None:
    clarification = extraction(company_name=None)
    cases = [
        (OK, QUAL),
        (extraction(timeline=None), qualified(extraction(timeline=None))),
        (clarification, qualified(clarification)),
    ]
    assessments = [None, NO_MATCH, EXACT, AMBIGUOUS, POSSIBLE, FAILED, TRUNCATED]
    drafts = [None, draft_ok(), DRAFT_BLOCKED]
    for outcome, qualification in cases:
        for assessment in assessments:
            for draft in drafts:
                result = recommend(outcome, qualification, assessment, draft)
                actions = list(result.actions)
                assert actions == sorted(actions, key=ACTION_ORDER.index)
                assert len(set(actions)) == len(actions)


# --- Set validation ------------------------------------------------------------------------


def item(action: str) -> Recommendation:
    return Recommendation(
        action=action,  # type: ignore[arg-type]
        reason="r",
        urgency="normal",
        evidence=(Evidence(source="qualification", code="c"),),
    )


@pytest.mark.parametrize(
    "actions",
    [
        [],
        ["review_draft", "review_draft"],
        ["review_draft", "review_high_priority"],
        ["handle_manually", "review_draft"],
        ["no_lead_action", "investigate_duplicate"],
        ["manual_review", "review_draft"],
        ["investigate_duplicate", "retry_crm_lookup"],
        ["write_reply_manually", "review_draft"],
        ["investigate_duplicate", "consider_followup_task"],
        ["request_missing_information", "consider_followup_task"],
    ],
)
def test_contradictory_sets_are_rejected(actions: list[str]) -> None:
    with pytest.raises(ValidationError):
        RecommendationSet(recommendations=tuple(item(action) for action in actions))


def test_recommendation_needs_evidence() -> None:
    with pytest.raises(ValidationError):
        Recommendation(action="review_draft", reason="r", urgency="normal", evidence=())


# --- Lookups that cannot be performed versus lookups that failed --------------------------

UNSEARCHABLE = extraction(email=None, company_name=None)
NOTHING_SEARCHABLE = duplicates(UNSEARCHABLE, sender="")


def test_nothing_searchable_asks_for_identifiers_instead_of_a_retry() -> None:
    qualification = qualified(UNSEARCHABLE, sender="")

    result = recommend(UNSEARCHABLE, qualification, NOTHING_SEARCHABLE)

    assert "retry_crm_lookup" not in result.actions
    assert result.actions == (
        "review_high_priority",
        "collect_crm_identifiers",
        "request_missing_information",
    )
    item = find(result, "collect_crm_identifiers")
    assert item.reason == "nothing_searchable"
    assert values(item, "skipped") == [
        "extracted_email:no_valid_email",
        "sender_email:sender_unusable",
        "email_domain:no_valid_email",
        "company:company_missing",
    ]
    assert values(find(result, "request_missing_information"), "missing") == [
        "contact",
        "company",
    ]


def test_manual_review_with_nothing_searchable_asks_for_identifiers() -> None:
    outcome = extraction(intent="partnership", email=None, company_name=None)

    result = recommend(outcome, qualified(outcome, sender=""), duplicates(outcome, sender=""))

    assert result.actions == ("manual_review", "collect_crm_identifiers")


@pytest.mark.parametrize(
    ("assessment", "reason"),
    [(FAILED, "search_failed"), (TRUNCATED, "search_truncated"), (None, "lookup_not_run")],
)
def test_recoverable_lookups_are_still_retried(
    assessment: DuplicateAssessment | None, reason: str
) -> None:
    result = recommend(OK, QUAL, assessment, draft_ok())

    assert find(result, "retry_crm_lookup").reason == reason
    assert "collect_crm_identifiers" not in result.actions


# --- Ineligible drafts versus failed drafts ----------------------------------------------


def test_no_reply_advice_when_there_is_no_contact_and_no_draft_ran() -> None:
    outcome = extraction(email=None)
    qualification = qualified(outcome, sender="noreply@nordvik.example")

    result = recommend(outcome, qualification, NO_MATCH, None)

    assert "write_reply_manually" not in result.actions
    assert "request_missing_information" in result.actions


@pytest.mark.parametrize("fields", [{"intent": "partnership"}, {"intent": "support_request"}])
def test_ineligible_enquiries_get_no_draft_advice(fields: dict) -> None:
    outcome = extraction(**fields)

    result = recommend(outcome, qualified(outcome), NO_MATCH, None)

    assert not {"write_reply_manually", "review_draft"} & set(result.actions)


@pytest.mark.parametrize(
    ("drafting", "reason"),
    [
        (None, "draft_not_run"),
        (DRAFT_BLOCKED, "policy_violation"),
        (
            DraftOutcome(status="blocked", block_reason="refusal", kind="reply"),
            "refusal",
        ),
        (
            DraftOutcome(status="blocked", block_reason="api_error", kind="reply"),
            "api_error",
        ),
    ],
)
def test_eligible_enquiry_without_a_usable_draft_is_written_manually(
    drafting: DraftOutcome | None, reason: str
) -> None:
    result = recommend(OK, QUAL, EXACT, drafting)

    assert find(result, "write_reply_manually").reason == reason


@pytest.mark.parametrize(
    ("fields", "sender", "drafting", "message"),
    [
        ({"email": None}, "noreply@nordvik.example", "ok", "cannot have a draft"),
        ({"intent": "partnership"}, SENDER, "ok", "cannot have a draft"),
        ({"intent": "support_request"}, SENDER, "ok", "cannot have a draft"),
        ({}, SENDER, DraftSkip(reason="no_contact"), "cannot have a skipped draft"),
        ({"intent": "support_request"}, SENDER, DraftSkip(reason="manual_review"),
         "expected not_a_lead"),
        ({"intent": "partnership"}, SENDER, DraftSkip(reason="no_contact"),
         "expected manual_review"),
        ({"email": None}, "noreply@nordvik.example", DraftSkip(reason="not_a_lead"),
         "expected no_contact"),
    ],
)  # fmt: skip
def test_drafting_results_that_do_not_fit_the_enquiry_are_rejected(
    fields: dict, sender: str, drafting: Any, message: str
) -> None:
    outcome = extraction(**fields)
    if drafting == "ok":
        drafting = draft_ok()

    with pytest.raises(ValueError, match=message):
        recommend(outcome, qualified(outcome, sender=sender), NO_MATCH, drafting)


@pytest.mark.parametrize(
    ("fields", "sender"),
    [
        ({}, SENDER),
        ({"company_name": None}, SENDER),
        ({"email": None}, "noreply@nordvik.example"),
        ({"intent": "partnership"}, SENDER),
        ({"intent": "support_request"}, SENDER),
        ({"intent": None, "intent_detail": "Help", "requirements": None}, SENDER),
    ],
)
def test_reply_appropriate_matches_the_drafting_plan(fields: dict, sender: str) -> None:
    outcome = extraction(**fields)
    qualification = qualified(outcome, sender=sender)

    planned = plan_draft(outcome, qualification, PROFILE)

    assert reply_appropriate(qualification) == isinstance(planned, DraftRequest)


@pytest.mark.parametrize(
    "actions",
    [
        ["retry_crm_lookup", "collect_crm_identifiers"],
        ["investigate_duplicate", "collect_crm_identifiers"],
        ["collect_crm_identifiers", "consider_followup_task"],
    ],
)
def test_collect_identifiers_is_exclusive_with_other_duplicate_advice(actions: list[str]) -> None:
    with pytest.raises(ValidationError):
        RecommendationSet(recommendations=tuple(item(action) for action in actions))
