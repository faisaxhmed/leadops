from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from leadops.business_profile import BusinessProfile, UrgencyRules, load_business_profile
from leadops.extraction import ExtractionResult, FieldDecision, LeadDetails
from leadops.extraction_pipeline import (
    WARNING_MESSAGES,
    AttemptRecord,
    ExtractionOutcome,
    ExtractionWarning,
)
from leadops.integrations.gmail_adapter import RawEmail
from leadops.qualification import (
    CLASSIFICATION_FOR_REASON,
    ClassificationReason,
    ContactDecision,
    MessageSignals,
    QualificationResult,
    ServiceMatch,
    UrgencyDecision,
    assess_urgency,
    has_specific_requirements,
    message_signals,
    priority_for,
    qualify,
)

ROOT = Path(__file__).resolve().parents[2]

PROFILE = BusinessProfile.model_validate(
    {
        "name": "Test Cleaning",
        "service_area": "Testville",
        "reply_tone": "Friendly",
        "services": [
            {
                "name": "Office cleaning",
                "keywords": ["commercial cleaning", "cleaning our offices"],
            },
            {"name": "Window cleaning", "keywords": ["window washing"]},
            {"name": "Post-construction cleaning", "keywords": ["builders clean"]},
        ],
        "excluded_services": [{"name": "Pest control", "keywords": ["rodents"]}],
        "urgency": {
            "max_days": 14,
            "phrases": ["asap", "as soon as possible", "urgent", "next week"],
            "negations": ["not urgent", "no rush"],
        },
    }
)

# The worked example: a complete, urgent, in-scope sales enquiry whose contact email
# differs from the Gmail sender.
EXAMPLE: dict[str, Any] = {
    "contact_name": "Ingrid Holm",
    "company_name": "Nordvik Logistics",
    "email": "ingrid.holm@nordvik.example",
    "intent": "sales_enquiry",
    "intent_detail": "Regular office cleaning and a clean before move-in",
    "team_size": 40,
    "timeline": "Start next week",
    "requirements": [
        "Office cleaning three times per week",
        "One-off post-construction cleaning before move-in",
    ],
}
SENDER = "ingrid@nordvik-logistics.example"
LIST_HEADERS = {"list-unsubscribe": "present"}


def details(**overrides: Any) -> dict[str, Any]:
    return {**EXAMPLE, **overrides}


def outcome(
    fields: dict[str, Any],
    decisions: tuple[FieldDecision, ...] = (),
    warnings: tuple[ExtractionWarning, ...] = (),
    decision_field_attempts: int = 0,
) -> ExtractionOutcome:
    return ExtractionOutcome(
        status="ok",
        result=ExtractionResult(details=LeadDetails(**fields), decisions=decisions),
        warnings=warnings,
        attempts=(AttemptRecord(attempt=1, outcome="usable", latency_ms=1.0),),
        decision_field_attempts=decision_field_attempts,
    )


def raw_email(from_address: str = SENDER, headers: dict[str, str] | None = None) -> RawEmail:
    return RawEmail(
        gmail_id="msg-1",
        thread_id="thread-1",
        rfc_message_id=None,
        from_address=from_address,
        subject="Cleaning quote",
        received_at=datetime(2026, 11, 20, tzinfo=UTC),
        body_text="We need office cleaning, window washing and help with rodents.",
        automation_headers=headers or {},
    )


def run(
    fields: dict[str, Any] | None = None,
    *,
    from_address: str = SENDER,
    headers: dict[str, str] | None = None,
    decisions: tuple[FieldDecision, ...] = (),
) -> QualificationResult:
    return qualify(
        outcome(details() if fields is None else fields, decisions),
        message_signals(raw_email(from_address, headers)),
        PROFILE,
    )


def discarded_email() -> FieldDecision:
    return FieldDecision(
        field="email", attempt=1, outcome="discarded", reason="invalid_email", original='"x@"'
    )


# --- The worked example and its variations ---------------------------------------


def test_example_is_qualified_and_high() -> None:
    result = run()

    assert result.classification == "qualified"
    assert result.reason == "essentials_present"
    assert result.missing == ()
    assert result.service_fit == "in_scope"
    assert result.service_matches == (
        ServiceMatch(
            service="Office cleaning", scope="offered", fields=("intent_detail", "requirements")
        ),
        ServiceMatch(
            service="Post-construction cleaning", scope="offered", fields=("requirements",)
        ),
    )
    assert result.contact == ContactDecision(
        source="extracted",
        extracted_status="valid",
        sender_status="valid",
        differs_from_sender=True,
    )
    assert result.urgency == UrgencyDecision(
        urgent=True, reason="urgent_phrase", phrase="next week"
    )
    assert result.specific_requirements is True
    assert (result.priority, result.priority_reason) == ("high", "urgent_relevant_enquiry")
    assert result.automation_signals == ()
    assert result.uncertain_inputs == ()
    assert result.profile_fingerprint == PROFILE.fingerprint


def test_example_with_the_shipped_profile_is_qualified_and_high() -> None:
    shipped = load_business_profile(ROOT / "config" / "business_profile.yaml")
    result = qualify(outcome(details()), message_signals(raw_email()), shipped)

    assert (result.classification, result.priority) == ("qualified", "high")
    assert {match.service for match in result.service_matches} == {
        "Office cleaning",
        "Post-construction cleaning",
    }


def test_relevant_enquiry_without_urgency_is_medium() -> None:
    result = run(details(timeline=None))

    assert result.classification == "qualified"
    assert (result.priority, result.priority_reason) == ("medium", "relevant_enquiry")
    assert result.urgency.reason == "no_timeline"


def test_complete_details_never_make_an_enquiry_high() -> None:
    many = [f"Requirement {n}" for n in range(1, 6)] + ["Window washing monthly"]
    result = run(details(timeline="Sometime in spring", requirements=many, team_size=500))

    assert result.classification == "qualified"
    assert result.specific_requirements is True
    assert result.priority == "medium"


@pytest.mark.parametrize(("timeline", "priority"), [("ASAP", "high"), (None, "medium")])
def test_missing_company_alone_does_not_lower_priority(timeline: str | None, priority: str) -> None:
    result = run(details(company_name=None, timeline=timeline))

    assert result.classification == "needs_clarification"
    assert result.reason == "essentials_missing"
    assert result.missing == ("company",)
    assert result.priority == priority


def test_missing_contact_alone_does_not_lower_priority() -> None:
    result = run(details(email=None), from_address="noreply@nordvik-logistics.example")

    assert result.classification == "needs_clarification"
    assert result.missing == ("contact",)
    assert result.priority == "high"


# --- Contact decisions ---------------------------------------------------------------


def test_invalid_extracted_email_uses_the_valid_gmail_sender() -> None:
    result = run(details(email=None), decisions=(discarded_email(),))

    assert result.classification == "qualified"
    assert result.contact == ContactDecision(
        source="gmail_sender", extracted_status="invalid", sender_status="valid"
    )


def test_missing_extracted_email_uses_the_valid_gmail_sender() -> None:
    result = run(details(email=None))

    assert result.contact.source == "gmail_sender"
    assert result.contact.extracted_status == "missing"


@pytest.mark.parametrize(
    ("from_address", "sender_status"),
    [
        ("", "missing"),
        ("   ", "missing"),
        ("not an address", "invalid"),
        ("someone@localhost", "invalid"),
        ("noreply@example.com", "no_reply"),
        ("No-Reply@example.com", "no_reply"),
        ("do_not_reply+tag@example.com", "no_reply"),
        ("donotreply@example.com", "no_reply"),
    ],
)
def test_unusable_sender_and_no_extracted_email_means_no_contact(
    from_address: str, sender_status: str
) -> None:
    result = run(details(email=None), from_address=from_address)

    assert result.contact == ContactDecision(
        source="none", extracted_status="missing", sender_status=sender_status
    )
    assert result.classification == "needs_clarification"
    assert "contact" in result.missing


def test_reply_like_local_parts_are_not_no_reply() -> None:
    assert message_signals(raw_email("replies@example.com")).sender_status == "valid"
    assert message_signals(raw_email("noreplyteam@example.com")).sender_status == "valid"


def test_extracted_email_matching_the_sender_does_not_differ() -> None:
    result = run(
        details(email="Ingrid@Nordvik-Logistics.example"),
        from_address="Ingrid@nordvik-logistics.example",
    )

    assert result.contact.differs_from_sender is False


def test_extracted_email_local_part_case_counts_as_different() -> None:
    result = run(details(email="INGRID@nordvik-logistics.example"))

    assert result.contact.differs_from_sender is True


def test_extracted_email_is_used_when_the_sender_is_unusable() -> None:
    result = run(from_address="noreply@nordvik-logistics.example")

    assert result.contact == ContactDecision(
        source="extracted", extracted_status="valid", sender_status="no_reply"
    )
    assert result.classification == "qualified"


# --- Service fit and essentials ------------------------------------------------------


def test_sales_enquiry_without_a_service_match_needs_clarification_and_is_low() -> None:
    result = run(details(intent_detail="Help with our premises", requirements=None))

    assert result.service_fit == "unknown"
    assert result.classification == "needs_clarification"
    assert result.missing == ("business_need",)
    assert (result.priority, result.priority_reason) == ("low", "service_fit_uncertain")


def test_unknown_intent_with_an_offered_service_needs_clarification() -> None:
    # Everything else is present: an in-scope match, a valid contact and a company.
    # A service match alone is not a clear business need without a sales intent.
    fields = details(intent=None)
    assert fields["company_name"] is not None
    result = run(fields)

    assert result.service_fit == "in_scope"
    assert result.contact.source == "extracted"
    assert result.classification == "needs_clarification"
    assert result.reason == "essentials_missing"
    assert result.missing == ("business_need",)
    assert result.priority == "high"


def test_unknown_intent_without_a_match_is_low() -> None:
    result = run({"contact_name": "Kari"})

    assert result.classification == "needs_clarification"
    assert result.missing == ("business_need", "company")
    assert result.contact.source == "gmail_sender"
    assert result.priority == "low"


def test_every_missing_essential_is_listed_in_order() -> None:
    result = run({"contact_name": "Kari"}, from_address="")

    assert result.missing == ("business_need", "contact", "company")


def test_excluded_service_only_is_out_of_scope() -> None:
    result = run(details(intent_detail="Rodents in the warehouse", requirements=None))

    assert result.service_fit == "out_of_scope"
    assert (result.classification, result.reason) == ("not_a_lead", "out_of_scope_service")
    assert result.priority is None


def test_unknown_intent_with_excluded_service_only_is_out_of_scope() -> None:
    result = run(details(intent=None, intent_detail="Rodents", requirements=None))

    assert result.reason == "out_of_scope_service"


def test_offered_and_excluded_services_together_go_to_manual_review() -> None:
    result = run(details(requirements=["Window washing", "Remove rodents"]))

    assert result.service_fit == "unknown"
    assert (result.classification, result.reason) == ("manual_review", "conflict_service_scope")
    assert result.priority is None


def test_services_are_matched_only_in_intent_detail_and_requirements() -> None:
    fields = details(
        company_name="Office Cleaning Supplies AS",
        contact_name="Window Washing",
        timeline="office cleaning next week",
        intent_detail="A quote",
        requirements=None,
    )
    result = run(fields)

    assert result.service_matches == ()
    assert result.service_fit == "unknown"


def test_the_raw_email_body_is_never_matched() -> None:
    # raw_email's body names offered and excluded services; the extraction names none.
    result = run(details(intent_detail="A quote", requirements=None))

    assert result.service_matches == ()


@pytest.mark.parametrize(
    "intent_detail",
    ["OFFICE CLEANING", "office-cleaning", "Commercial cleaning!", "ｏｆｆｉｃｅ cleaning"],
)
def test_matching_ignores_case_punctuation_and_width(intent_detail: str) -> None:
    result = run(details(intent_detail=intent_detail, requirements=None))

    assert [match.service for match in result.service_matches] == ["Office cleaning"]


@pytest.mark.parametrize(
    "intent_detail", ["officecleaning", "commercial cleaningservice", "window"]
)
def test_partial_words_do_not_match(intent_detail: str) -> None:
    result = run(details(intent_detail=intent_detail, requirements=None))

    assert result.service_matches == ()


def test_negated_service_phrase_still_matches() -> None:
    # Known limitation: keyword matching does not understand negation. The match is
    # shown to the reviewer with the field it came from.
    result = run(details(intent_detail="We do not need window washing", requirements=None))

    assert [match.service for match in result.service_matches] == ["Window cleaning"]


def test_a_field_is_listed_once_per_service() -> None:
    result = run(
        details(intent_detail=None, requirements=["Office cleaning", "Commercial cleaning"])
    )

    assert result.service_matches == (
        ServiceMatch(service="Office cleaning", scope="offered", fields=("requirements",)),
    )


# --- Intents -------------------------------------------------------------------------


def test_support_request_is_not_a_lead_even_with_a_service_match() -> None:
    result = run(details(intent="support_request"))

    assert (result.classification, result.reason) == ("not_a_lead", "support_request")
    assert result.priority is None


def test_partnership_goes_to_manual_review() -> None:
    result = run(details(intent="partnership"))

    assert (result.classification, result.reason) == ("manual_review", "partnership")


def test_intent_other_without_a_match_is_not_an_enquiry() -> None:
    result = run(details(intent="other", intent_detail="Monthly newsletter", requirements=None))

    assert (result.classification, result.reason) == ("not_a_lead", "not_an_enquiry")


def test_intent_other_with_an_offered_service_goes_to_manual_review() -> None:
    result = run(details(intent="other"))

    assert (result.classification, result.reason) == ("manual_review", "conflict_intent_vs_service")


# --- Automated and bulk messages -----------------------------------------------------


@pytest.mark.parametrize(
    ("from_address", "headers", "signal"),
    [
        (SENDER, {"auto-submitted": "auto-replied"}, "auto_submitted"),
        (SENDER, {"auto-submitted": "auto-generated; type=x"}, "auto_submitted"),
        (SENDER, {"precedence": "auto_reply"}, "precedence_automated"),
        ("MAILER-DAEMON@example.com", {}, "daemon_sender"),
        ("postmaster@example.com", {}, "daemon_sender"),
    ],
)
def test_automated_message_is_not_a_lead_whatever_it_contains(
    from_address: str, headers: dict[str, str], signal: str
) -> None:
    result = run(from_address=from_address, headers=headers)

    assert (result.classification, result.reason) == ("not_a_lead", "automated_message")
    assert signal in result.automation_signals
    assert result.priority is None


def test_auto_submitted_no_is_not_automated() -> None:
    result = run(headers={"auto-submitted": "no"})

    assert result.classification == "qualified"
    assert result.automation_signals == ()


@pytest.mark.parametrize(
    ("headers", "signal"),
    [
        ({"list-unsubscribe": "present"}, "list_unsubscribe"),
        ({"list-id": "present"}, "list_id"),
        ({"precedence": "bulk"}, "precedence_bulk"),
        ({"precedence": "list"}, "precedence_bulk"),
        ({"precedence": "junk"}, "precedence_bulk"),
    ],
)
def test_bulk_message_without_an_enquiry_is_not_a_lead(
    headers: dict[str, str], signal: str
) -> None:
    fields = details(intent="other", intent_detail="Our autumn offers", requirements=None)
    result = run(fields, headers=headers)

    assert (result.classification, result.reason) == ("not_a_lead", "bulk_message")
    assert result.automation_signals == (signal,)


def test_bulk_headers_on_a_sales_enquiry_go_to_manual_review() -> None:
    result = run(headers=LIST_HEADERS)

    assert (result.classification, result.reason) == ("manual_review", "conflict_bulk_vs_enquiry")
    assert result.priority is None


def test_bulk_headers_with_an_offered_service_go_to_manual_review() -> None:
    result = run(details(intent=None), headers=LIST_HEADERS)

    assert result.reason == "conflict_bulk_vs_enquiry"


def test_other_precedence_values_are_not_signals() -> None:
    assert (
        message_signals(raw_email(headers={"precedence": "first-class"})).automation_signals == ()
    )


def test_automated_takes_precedence_over_bulk() -> None:
    result = run(headers={"auto-submitted": "auto-generated", "list-id": "present"})

    assert result.reason == "automated_message"
    assert result.automation_signals == ("auto_submitted", "list_id")


# --- Extraction warnings and uncertainty ---------------------------------------------


def test_extraction_warnings_do_not_change_the_result() -> None:
    warning = ExtractionWarning(
        code="decision_field_attempt",
        message=WARNING_MESSAGES["decision_field_attempt"],
        fields=("priority",),
        count=1,
    )
    plain = qualify(outcome(details()), message_signals(raw_email()), PROFILE)
    warned = qualify(
        outcome(details(), warnings=(warning,), decision_field_attempts=1),
        message_signals(raw_email()),
        PROFILE,
    )

    assert warned == plain


def test_uncertain_rule_inputs_are_used_and_listed() -> None:
    flags = tuple(
        FieldDecision(
            field=name, attempt=1, outcome="flagged", reason="model_uncertain", original='"x"'
        )
        for name in ("contact_name", "timeline", "company_name")
    )
    result = run(decisions=flags)

    assert result.classification == "qualified"
    assert result.priority == "high"
    assert result.uncertain_inputs == ("company_name", "timeline")


def test_blocked_extraction_cannot_be_qualified() -> None:
    blocked = ExtractionOutcome(
        status="blocked",
        block_reason="refusal",
        attempts=(AttemptRecord(attempt=1, outcome="refusal", latency_ms=1.0),),
    )

    with pytest.raises(ValueError, match="only ok extraction outcomes"):
        qualify(blocked, message_signals(raw_email()), PROFILE)


def test_result_holds_no_email_or_extracted_text() -> None:
    result = run()
    dumped = result.model_dump_json()

    for value in (SENDER, "Ingrid", "Nordvik", "Start next week", "move-in", "three times"):
        assert value not in dumped


# --- Urgency -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("timeline", "reason", "phrase", "days"),
    [
        ("ASAP", "urgent_phrase", "asap", None),
        ("As soon as possible, please", "urgent_phrase", "as soon as possible", None),
        ("Urgent!", "urgent_phrase", "urgent", None),
        ("from next week", "urgent_phrase", "next week", None),
        ("within 14 days", "within_days", None, 14),
        ("within 2 weeks", "within_days", None, 14),
        ("in two weeks", "within_days", None, 14),
        ("within the next 10 days", "within_days", None, 10),
        ("in a week", "within_days", None, 7),
        ("within 3 weeks, ideally within 5 days", "within_days", None, 5),
        ("within 15 days", "no_urgency_found", None, None),
        ("within 3 weeks", "no_urgency_found", None, None),
        ("in 1 month", "no_urgency_found", None, None),
        ("by 1 December", "no_urgency_found", None, None),
        ("next month", "no_urgency_found", None, None),
        ("nextweek", "no_urgency_found", None, None),
        ("asaph", "no_urgency_found", None, None),
        ("Not urgent, next week is fine", "negated", "not urgent", None),
        ("No rush. Within 3 days would be nice", "negated", "no rush", None),
        (None, "no_timeline", None, None),
    ],
)
def test_urgency(timeline: str | None, reason: str, phrase: str | None, days: int | None) -> None:
    decision = assess_urgency(timeline, PROFILE.urgency)

    assert (decision.reason, decision.phrase, decision.days) == (reason, phrase, days)
    assert decision.urgent is (reason in ("urgent_phrase", "within_days"))


@pytest.mark.parametrize(
    ("timeline", "urgent"), [("within 7 days", True), ("within 8 days", False)]
)
def test_urgency_limit_comes_from_the_profile(timeline: str, urgent: bool) -> None:
    rules = UrgencyRules(max_days=7, phrases=("asap",))

    assert assess_urgency(timeline, rules).urgent is urgent


# --- Specific requirements -----------------------------------------------------------


@pytest.mark.parametrize(
    ("requirements", "team_size", "expected"),
    [
        (None, None, False),
        (None, 10, False),
        (["One"], None, False),
        (["One"], 10, True),
        (["One", "Two"], None, True),
    ],
)
def test_specific_requirements(
    requirements: list[str] | None, team_size: int | None, expected: bool
) -> None:
    lead = LeadDetails(requirements=requirements, team_size=team_size)

    assert has_specific_requirements(lead) is expected


# --- Priority rule -------------------------------------------------------------------

URGENT = UrgencyDecision(urgent=True, reason="urgent_phrase", phrase="asap")
CALM = UrgencyDecision(urgent=False, reason="no_timeline")


@pytest.mark.parametrize(
    ("classification", "fit", "urgency", "expected"),
    [
        ("qualified", "in_scope", URGENT, ("high", "urgent_relevant_enquiry")),
        ("qualified", "in_scope", CALM, ("medium", "relevant_enquiry")),
        ("needs_clarification", "in_scope", URGENT, ("high", "urgent_relevant_enquiry")),
        ("needs_clarification", "in_scope", CALM, ("medium", "relevant_enquiry")),
        ("needs_clarification", "unknown", URGENT, ("low", "service_fit_uncertain")),
        ("needs_clarification", "unknown", CALM, ("low", "service_fit_uncertain")),
        ("not_a_lead", "in_scope", URGENT, (None, None)),
        ("manual_review", "in_scope", URGENT, (None, None)),
    ],
)
def test_priority_rule(classification: Any, fit: Any, urgency: Any, expected: tuple) -> None:
    assert priority_for(classification, fit, urgency) == expected


def test_every_reason_maps_to_a_classification() -> None:
    from typing import get_args

    assert set(CLASSIFICATION_FOR_REASON) == set(get_args(ClassificationReason))


# --- Record consistency --------------------------------------------------------------


def changed(**changes: Any) -> dict[str, Any]:
    return {**run().model_dump(), **changes}


@pytest.mark.parametrize(
    "changes",
    [
        {"reason": "essentials_missing"},
        {"classification": "needs_clarification", "reason": "essentials_missing"},
        {"missing": ("company",)},
        {
            "classification": "needs_clarification",
            "reason": "essentials_missing",
            "missing": ("company", "company"),
        },
        {"service_fit": "unknown"},
        {"service_matches": ()},
        {"priority": "medium"},
        {"priority_reason": "relevant_enquiry"},
        {"priority": None, "priority_reason": None},
        {"classification": "not_a_lead", "reason": "support_request"},
        {"profile_fingerprint": "abc"},
        {
            "classification": "needs_clarification",
            "reason": "essentials_missing",
            "missing": ("contact",),
        },
    ],
)
def test_inconsistent_results_are_rejected(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        QualificationResult.model_validate(changed(**changes))


def test_qualified_without_a_contact_is_rejected() -> None:
    data = changed(
        contact={"source": "none", "extracted_status": "missing", "sender_status": "missing"}
    )

    with pytest.raises(ValidationError, match="contact"):
        QualificationResult.model_validate(data)


def test_a_consistent_result_round_trips() -> None:
    result = run()

    assert QualificationResult.model_validate(result.model_dump()) == result


@pytest.mark.parametrize(
    "data",
    [
        {"source": "gmail_sender", "extracted_status": "valid", "sender_status": "valid"},
        {"source": "extracted", "extracted_status": "invalid", "sender_status": "valid"},
        {"source": "none", "extracted_status": "missing", "sender_status": "valid"},
        {"source": "extracted", "extracted_status": "valid", "sender_status": "valid"},
        {
            "source": "extracted",
            "extracted_status": "valid",
            "sender_status": "no_reply",
            "differs_from_sender": False,
        },
    ],
)
def test_inconsistent_contact_decisions_are_rejected(data: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        ContactDecision.model_validate(data)


@pytest.mark.parametrize(
    "data",
    [
        {"urgent": True, "reason": "no_timeline"},
        {"urgent": False, "reason": "urgent_phrase", "phrase": "asap"},
        {"urgent": True, "reason": "urgent_phrase"},
        {"urgent": True, "reason": "within_days"},
        {"urgent": False, "reason": "no_urgency_found", "days": 3},
    ],
)
def test_inconsistent_urgency_decisions_are_rejected(data: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        UrgencyDecision.model_validate(data)


def test_sender_identity_only_for_valid_senders() -> None:
    with pytest.raises(ValidationError):
        MessageSignals(sender_status="no_reply", sender_identity="a@example.com")
    with pytest.raises(ValidationError):
        MessageSignals(sender_status="valid")


# --- OI-34: "cleaning of offices" with the shipped profile ---------------------------

SHIPPED_PROFILE = load_business_profile(ROOT / "config" / "business_profile.yaml")


def shipped_run(**overrides: Any) -> Any:
    return qualify(outcome(details(**overrides)), message_signals(raw_email()), SHIPPED_PROFILE)


def test_cleaning_of_offices_is_office_cleaning() -> None:
    # The development run's real model wording for amb-05.
    result = shipped_run(
        intent_detail="Requests an offer for cleaning of offices and treatment rooms.",
        requirements=["Cleaning of offices and treatment rooms", "Five days a week"],
    )

    assert result.classification == "qualified"
    assert [match.service for match in result.service_matches] == ["Office cleaning"]


def test_cleaning_of_offices_does_not_hide_an_excluded_service() -> None:
    result = shipped_run(
        intent_detail="Cleaning of offices and pest control in the basement",
        requirements=["Cleaning of offices", "Pest control"],
    )

    assert result.classification == "manual_review"


@pytest.mark.parametrize(
    "text",
    [
        "Cleaning of our house",
        "Deep house cleaning of a flat",
        "Clearing out old offices",
        "Our offices need new furniture",
    ],
)
def test_other_wording_about_offices_still_matches_no_office_cleaning(text: str) -> None:
    result = shipped_run(intent_detail=text, requirements=[text])

    assert "Office cleaning" not in {match.service for match in result.service_matches}
