import json
import logging
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import anthropic
import httpx2
import pytest
from pydantic import ValidationError

from leadops.business_profile import BusinessProfile
from leadops.config import DEFAULT_DRAFTING_MODEL, DraftingSettings
from leadops.crm.projection import SearchMatch
from leadops.drafting import (
    COMMITMENT_PHRASES,
    SYSTEM_PROMPT,
    ClaudeDraftingModel,
    CustomerFacts,
    Draft,
    DraftOutcome,
    DraftRequest,
    DraftSkip,
    Question,
    build_user_message,
    crm_company_names,
    draft_reply,
    plan_draft,
    response_schema,
    validate_draft,
)
from leadops.duplicates import SearchOutcome
from leadops.extraction import ExtractionResult, FieldDecision, LeadDetails
from leadops.extraction_model import ExtractionModelError, ModelReply
from leadops.extraction_pipeline import AttemptRecord, ExtractionOutcome
from leadops.integrations.gmail_adapter import RawEmail
from leadops.qualification import message_signals, qualify

PROFILE = BusinessProfile.model_validate(
    {
        "name": "Brightwell Facility Services",
        "service_area": "Testville",
        "reply_tone": "Friendly, professional and concise",
        "services": [
            {"name": "Office cleaning"},
            {"name": "Post-construction cleaning"},
        ],
        "excluded_services": [{"name": "Pest control"}],
        "urgency": {"max_days": 14, "phrases": ["asap", "next week"]},
    }
)
SENDER = "ingrid@nordvik-logistics.example"
EXTRACTED_EMAIL = "ingrid.holm@nordvik.example"
BODY_MARKER = "UNIQUE-RAW-BODY-TEXT"
EXAMPLE: dict[str, Any] = {
    "contact_name": "Ingrid Holm",
    "company_name": "Nordvik Logistics",
    "email": EXTRACTED_EMAIL,
    "intent": "sales_enquiry",
    "intent_detail": "Regular office cleaning",
    "team_size": 40,
    "timeline": "Start next week",
    "requirements": ["Office cleaning 3x per week", "Post-construction cleaning before move-in"],
}

GOOD_BODY = (
    "Hi Ingrid Holm,\n\nThank you for contacting Brightwell Facility Services about "
    "regular office cleaning and a post-construction clean before your move-in. You "
    "mentioned you would like to start next week.\n\nCould you tell us the approximate "
    "floor area of the new office?\n\nKind regards,\nBrightwell Facility Services"
)
GOOD_QUESTION = Question(
    topic="detail", text="Could you tell us the approximate floor area of the new office?"
)


def extraction(
    fields: dict[str, Any] | None = None, decisions: tuple[FieldDecision, ...] = ()
) -> ExtractionOutcome:
    return ExtractionOutcome(
        status="ok",
        result=ExtractionResult(
            details=LeadDetails(**(EXAMPLE if fields is None else fields)), decisions=decisions
        ),
        attempts=(AttemptRecord(attempt=1, outcome="usable", latency_ms=1.0),),
    )


def raw_email(sender: str = SENDER) -> RawEmail:
    return RawEmail(
        gmail_id="msg-1",
        thread_id="thread-1",
        rfc_message_id=None,
        from_address=sender,
        subject="Cleaning quote",
        received_at=datetime(2026, 11, 20, tzinfo=UTC),
        body_text=BODY_MARKER,
    )


def plan(
    fields: dict[str, Any] | None = None,
    *,
    sender: str = SENDER,
    decisions: tuple[FieldDecision, ...] = (),
) -> DraftRequest | DraftSkip:
    outcome = extraction(fields, decisions)
    qualification = qualify(outcome, message_signals(raw_email(sender)), PROFILE)
    return plan_draft(outcome, qualification, PROFILE)


def request(**fields: Any) -> DraftRequest:
    result = plan({**EXAMPLE, **fields})
    assert isinstance(result, DraftRequest)
    return result


REPLY = request()
CLARIFY_COMPANY = request(company_name=None)


def draft(body: str = GOOD_BODY, *questions: Question) -> Draft:
    return Draft(body=body, questions=questions)


def violations(body: str, req: DraftRequest = REPLY, *questions: Question, **kw: Any) -> tuple:
    return validate_draft(draft(body, *questions), req, **kw)


# --- Which enquiries get a draft ------------------------------------------------------


def test_qualified_enquiry_gets_a_reply_without_required_questions() -> None:
    assert REPLY.kind == "reply"
    assert REPLY.required_topics == ()


def test_missing_company_gets_a_clarification_about_the_company() -> None:
    assert CLARIFY_COMPANY.kind == "clarification"
    assert CLARIFY_COMPANY.required_topics == ("company",)


def test_missing_business_need_and_company_are_both_required_in_order() -> None:
    result = request(intent=None, company_name=None)

    assert result.required_topics == ("business_need", "company")


def test_invalid_extracted_email_with_a_valid_sender_is_drafted() -> None:
    decision = FieldDecision(
        field="email", attempt=1, outcome="discarded", reason="invalid_email", original='"x@"'
    )

    result = plan({**EXAMPLE, "email": None}, decisions=(decision,))

    assert isinstance(result, DraftRequest)
    assert result.kind == "reply"


@pytest.mark.parametrize(
    ("fields", "sender", "reason"),
    [
        ({**EXAMPLE, "email": None}, "noreply@nordvik.example", "no_contact"),
        ({**EXAMPLE, "intent": "support_request"}, SENDER, "not_a_lead"),
        ({**EXAMPLE, "intent": "other", "intent_detail": "News", "requirements": None}, SENDER,
         "not_a_lead"),
        ({**EXAMPLE, "intent": "partnership"}, SENDER, "manual_review"),
        ({**EXAMPLE, "requirements": ["Pest control"], "intent_detail": "Office cleaning"},
         SENDER, "manual_review"),
    ],
)  # fmt: skip
def test_no_draft_for_these_enquiries(fields: dict, sender: str, reason: str) -> None:
    assert plan(fields, sender=sender) == DraftSkip(reason=reason)


def test_blocked_extraction_is_never_drafted() -> None:
    blocked = ExtractionOutcome(
        status="blocked",
        block_reason="refusal",
        attempts=(AttemptRecord(attempt=1, outcome="refusal", latency_ms=1.0),),
    )
    qualification = qualify(extraction(), message_signals(raw_email()), PROFILE)

    with pytest.raises(ValueError, match="never drafted"):
        plan_draft(blocked, qualification, PROFILE)


def test_uncertain_values_are_left_out() -> None:
    flags = tuple(
        FieldDecision(
            field=name, attempt=1, outcome="flagged", reason="model_uncertain", original='"x"'
        )
        for name in ("contact_name", "team_size")
    )
    result = plan(decisions=flags)

    assert isinstance(result, DraftRequest)
    assert result.customer.contact_name is None
    assert result.customer.team_size is None
    assert result.omitted_fields == ("contact_name", "team_size")


# --- What the model receives ---------------------------------------------------------


def test_the_model_sees_only_business_kind_topics_and_customer_statements() -> None:
    message = build_user_message(CLARIFY_COMPANY)
    data = json.loads(message.split("\n", 1)[1])

    assert set(data) == {"business", "draft_kind", "questions_required", "customer_stated"}
    assert data["business"] == {
        "name": "Brightwell Facility Services",
        "reply_tone": "Friendly, professional and concise",
        "services": ["Office cleaning", "Post-construction cleaning"],
    }
    assert data["questions_required"] == ["company"]
    assert set(data["customer_stated"]) == {
        "contact_name",
        "intent_detail",
        "requirements",
        "timeline",
        "team_size",
    }


def test_no_address_raw_email_decision_or_crm_data_reaches_the_model() -> None:
    message = build_user_message(REPLY)

    for text in ("@", EXTRACTED_EMAIL, SENDER, BODY_MARKER, "Cleaning quote", "priority",
                 "qualified", "high", "in_scope", "exact_match", "Pest control"):  # fmt: skip
        assert text not in message


def test_schema_allows_only_the_needed_question_topics() -> None:
    reply_topics = response_schema(REPLY)["properties"]["questions"]["items"]["properties"]
    clarify = response_schema(request(intent=None, company_name=None))

    assert reply_topics["topic"]["enum"] == ["detail"]
    items = clarify["properties"]["questions"]["items"]["properties"]
    assert items["topic"]["enum"] == ["business_need", "company", "detail"]


def test_request_must_match_its_kind() -> None:
    facts = CustomerFacts()
    common = {"business_name": "B", "reply_tone": "T", "services": ("S",), "customer": facts}

    with pytest.raises(ValidationError):
        DraftRequest(kind="reply", required_topics=("company",), **common)
    with pytest.raises(ValidationError):
        DraftRequest(kind="clarification", **common)
    with pytest.raises(ValidationError):
        DraftRequest(kind="clarification", required_topics=("detail",), **common)


# --- Validation: accepted drafts -------------------------------------------------------


def test_good_reply_passes() -> None:
    assert violations(GOOD_BODY, REPLY, GOOD_QUESTION) == ()


def test_reply_without_questions_passes() -> None:
    body = "Hi Ingrid Holm,\n\nThank you for your enquiry.\n\nBrightwell Facility Services"
    assert violations(body) == ()


def test_clarification_with_its_question_passes() -> None:
    question = Question(topic="company", text="Which company are you writing for?")
    body = f"Hi Ingrid Holm,\n\nThank you for your enquiry. {question.text}\n\nBrightwell"

    assert violations(body, CLARIFY_COMPANY, question) == ()


# --- Validation: customer dates versus business availability ---------------------------


@pytest.mark.parametrize(
    ("timeline", "body"),
    [
        ("Start next week", "You mentioned you would like to start next week."),
        ("by 1 December", "You would like the cleaning finished by 1 December."),
        ("ASAP", "You mentioned you need this ASAP."),
        ("Before Friday", "Thank you, we note you would like this before Friday."),
    ],
)
def test_acknowledging_the_customers_own_timeline_is_allowed(timeline: str, body: str) -> None:
    assert violations(body, request(timeline=timeline)) == ()


@pytest.mark.parametrize(
    ("timeline", "body", "expected"),
    [
        ("Start next week", "We can start next week.", {"availability_or_commitment"}),
        ("Start next week", "We'll start next week.", {"availability_or_commitment",
                                                         "follow_up_promise"}),
        (
            "by 1 December",
            "We are available on Monday 1 December.",
            {"availability_or_commitment", "date_not_stated"},
        ),
        ("by 1 December", "Could we visit on 5 December?", {"number_not_stated",
                                                              "date_not_stated"}),
        (None, "Could we come by next week?", {"date_not_stated"}),
        ("Start next week", "We will reply tomorrow.", {"date_not_stated", "follow_up_promise"}),
        ("Start next week", "Your start date is booked.", {"availability_or_commitment"}),
        ("Start next week", "We can meet your deadline.", {"availability_or_commitment"}),
        ("Start next week", "We have capacity for this.", {"availability_or_commitment"}),
        ("Start next week", "We will be there at 08:00.", {"availability_or_commitment",
         "number_not_stated", "date_not_stated", "follow_up_promise"}),
    ],
)  # fmt: skip
def test_business_availability_and_unstated_dates_are_blocked(
    timeline: str | None, body: str, expected: set[str]
) -> None:
    assert set(violations(body, request(timeline=timeline))) == expected


# --- Validation: prices, guarantees, commitments, invented details ------------------------


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("The price is 450 kr per hour.", {"number_not_stated", "currency_or_percent"}),
        ("Prices start at €30.", {"number_not_stated", "currency_or_percent"}),
        ("You get 10% off.", {"number_not_stated", "currency_or_percent"}),
        ("We offer a discount for new customers.", {"availability_or_commitment"}),
        ("We guarantee spotless results.", {"availability_or_commitment"}),
        ("The first visit is free of charge.", {"availability_or_commitment"}),
        (
            "We will clean your office every day.",
            {"availability_or_commitment", "follow_up_promise"},
        ),
        ("We can handle all of it.", {"availability_or_commitment"}),
        ("We look forward to cleaning for your 45 employees.", {"number_not_stated"}),
        ("Call us on +47 05 12 34 56.", {"number_not_stated", "contact_details"}),
        ("Write to post@brightwell.no.", {"contact_details"}),
        ("See https://brightwell.example for details.", {"contact_details"}),
        ("Dear [Name],", {"placeholder"}),
        ("Price: TBD.", {"placeholder"}),
    ],
)
def test_unsupported_claims_and_details_are_blocked(body: str, expected: set[str]) -> None:
    assert set(violations(body)) == expected


def test_numbers_the_customer_gave_are_allowed() -> None:
    assert violations("Thank you. You are 40 people and want cleaning 3x per week.") == ()


def test_every_commitment_phrase_is_detected() -> None:
    for phrase in COMMITMENT_PHRASES:
        assert "availability_or_commitment" in violations(f"Note: {phrase} it."), phrase


# --- Validation: questions --------------------------------------------------------------


def test_clarification_without_its_required_question_is_blocked() -> None:
    body = "Hi Ingrid Holm, thank you for your enquiry. Brightwell"

    assert violations(body, CLARIFY_COMPANY) == ("missing_required_question",)


def test_question_not_in_the_body_is_blocked() -> None:
    question = Question(topic="detail", text="How large is the office?")

    assert violations(GOOD_BODY, REPLY, question) == ("question_not_in_body",)


def test_essential_topic_in_a_reply_is_blocked() -> None:
    question = Question(topic="company", text="Which company are you writing for?")
    body = f"Hi. {question.text}"

    assert violations(body, REPLY, question) == ("unrequested_topic",)


def test_more_than_three_detail_questions_are_blocked() -> None:
    texts = [f"Question number {word}?" for word in ("one", "two", "three", "four")]
    questions = [Question(topic="detail", text=text) for text in texts]

    assert violations(" ".join(texts), REPLY, *questions) == ("too_many_detail_questions",)


def test_overlong_body_and_question_are_blocked() -> None:
    long_question = Question(topic="detail", text="Why " + "really " * 60 + "?")

    assert violations("Hello. " + "x" * 3000) == ("body_too_long",)
    assert "question_too_long" in violations(f"Hi. {long_question.text}", REPLY, long_question)


@pytest.mark.parametrize("body", ["", "   \n "])
def test_empty_body_is_blocked(body: str) -> None:
    assert violations(body) == ("empty_body",)


# --- Validation: CRM names (second line of defence) ---------------------------------------


CRM_NAMES = ("Bryggen Consulting AS", "Nordvik Logistics AS", "AB", "Fjordline Dental")


def test_crm_company_name_in_the_draft_is_blocked() -> None:
    body = "Thank you. We already know Bryggen Consulting."

    assert violations(body, crm_names=CRM_NAMES) == ("crm_name",)


def test_names_the_customer_gave_are_not_blocked() -> None:
    body = "Thank you for writing on behalf of Nordvik Logistics."
    req = request(requirements=["Same standard as Fjordline Dental"])

    assert violations(body, req, crm_names=CRM_NAMES) == ()
    assert violations("We read about Fjordline Dental.", req, crm_names=CRM_NAMES) == ()


def test_very_short_crm_names_are_ignored() -> None:
    assert violations("Thank you. AB", crm_names=("AB",)) == ()


def test_crm_names_are_never_in_the_outcome_or_logs(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    model = FakeModel(answer("Thank you. We already know Bryggen Consulting."))

    outcome = draft_reply(REPLY, model, crm_names=CRM_NAMES)

    assert outcome.violations == ("crm_name",)
    assert "Bryggen" not in outcome.model_dump_json()
    assert "Bryggen" not in caplog.text
    assert "Bryggen" not in model.messages[0]


def test_crm_company_names_come_from_search_outcomes() -> None:
    match = SearchMatch(
        record_id="001000000000001AAA",
        record_type="Account",
        account_id=None,
        company_name="Fjordline Dental",
        status=None,
        last_activity_date=None,
        matched_criteria=["company"],
    )
    outcomes = (
        SearchOutcome(kind="company", matches=(match, match)),
        SearchOutcome(kind="email_domain", failed=True),
    )

    assert crm_company_names(outcomes) == ("Fjordline Dental",)


# --- The drafting run ----------------------------------------------------------------


def answer(
    body: str = GOOD_BODY,
    questions: list[dict[str, str]] | None = None,
    *,
    stop: str = "end_turn",
    text: str | None = None,
) -> ModelReply:
    payload = {"body": body, "questions": questions if questions is not None else []}
    return ModelReply(
        text=json.dumps(payload) if text is None else text,
        stop_reason=stop,
        refusal_category="cyber" if stop == "refusal" else None,
        model=DEFAULT_DRAFTING_MODEL,
        request_id="req_1",
        input_tokens=500,
        output_tokens=120,
        transport_retries=0,
        max_tokens=4096,
    )


class FakeModel:
    def __init__(self, *replies: ModelReply | Exception) -> None:
        self.replies = list(replies)
        self.calls: list[bool] = []
        self.messages: list[str] = []

    def complete(self, req: DraftRequest, *, larger_output: bool = False) -> ModelReply:
        self.calls.append(larger_output)
        self.messages.append(build_user_message(req))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


def test_good_draft_is_ok_after_one_call() -> None:
    question = {"topic": "detail", "text": GOOD_QUESTION.text}
    model = FakeModel(answer(questions=[question]))

    outcome = draft_reply(REPLY, model)

    assert outcome.status == "ok"
    assert outcome.draft == draft(GOOD_BODY, GOOD_QUESTION)
    assert (outcome.kind, outcome.required_topics) == ("reply", ())
    assert len(outcome.attempts) == 1 and outcome.attempts[0].outcome == "usable"


def test_policy_violation_blocks_without_retry_and_keeps_no_text() -> None:
    model = FakeModel(answer("We can start next week for 450 kr."), answer())

    outcome = draft_reply(REPLY, model)

    assert (outcome.status, outcome.block_reason) == ("blocked", "policy_violation")
    assert outcome.violations == (
        "number_not_stated",
        "currency_or_percent",
        "availability_or_commitment",
    )
    assert outcome.draft is None
    assert len(model.calls) == 1
    assert "450" not in outcome.model_dump_json()


@pytest.mark.parametrize(
    "first",
    [
        answer(text="not json"),
        answer(text="[1, 2]"),
        replace(answer(), text=None),
        answer(stop="pause_turn"),
    ],
)
def test_unusable_response_gets_one_more_attempt(first: ModelReply) -> None:
    model = FakeModel(first, answer())

    outcome = draft_reply(REPLY, model)

    assert outcome.status == "ok"
    assert [record.outcome for record in outcome.attempts] == ["unusable", "usable"]
    assert model.calls == [False, False]


def test_cut_off_response_retries_with_the_larger_budget() -> None:
    model = FakeModel(answer(stop="max_tokens"), answer())

    assert draft_reply(REPLY, model).status == "ok"
    assert model.calls == [False, True]


def test_two_unusable_responses_exhaust_the_attempts() -> None:
    outcome = draft_reply(REPLY, FakeModel(answer(text="x"), answer(text="y")))

    assert (outcome.status, outcome.block_reason) == ("blocked", "attempts_exhausted")


def test_refusal_blocks_without_retry() -> None:
    model = FakeModel(answer(stop="refusal"), answer())

    outcome = draft_reply(REPLY, model)

    assert outcome.block_reason == "refusal"
    assert len(model.calls) == 1


def test_api_failure_blocks_without_retry() -> None:
    model = FakeModel(ExtractionModelError("rate_limited", status_code=429, request_id="r"))

    outcome = draft_reply(REPLY, model)

    assert outcome.block_reason == "api_error"
    assert outcome.attempts[0].api_failure == "rate_limited"


@pytest.mark.parametrize(
    "text",
    [
        json.dumps({"questions": []}),
        json.dumps({"body": 5, "questions": []}),
        json.dumps({"body": "Hi", "questions": [{"topic": "price", "text": "x"}]}),
        json.dumps({"body": "Hi", "questions": [], "priority": "high"}),
    ],
)
def test_malformed_draft_is_blocked_as_invalid(text: str) -> None:
    outcome = draft_reply(REPLY, FakeModel(answer(text=text)))

    assert outcome.block_reason == "invalid_draft"


def test_omitted_inputs_are_reported_as_a_warning() -> None:
    flag = FieldDecision(
        field="contact_name", attempt=1, outcome="flagged", reason="model_uncertain",
        original='"x"',
    )  # fmt: skip
    req = plan(decisions=(flag,))
    assert isinstance(req, DraftRequest)
    body = "Hello,\n\nThank you for your enquiry.\n\nBrightwell Facility Services"

    outcome = draft_reply(req, FakeModel(answer(body)))

    assert outcome.status == "ok"
    assert outcome.warnings == ("omitted_uncertain_inputs",)
    assert outcome.omitted_fields == ("contact_name",)


def test_logs_hold_no_draft_text(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)

    draft_reply(REPLY, FakeModel(answer()))

    assert "Ingrid" not in caplog.text
    assert "floor area" not in caplog.text
    assert "Drafting outcome: status=ok" in caplog.text


@pytest.mark.parametrize(
    "changes",
    [
        {"status": "ok", "block_reason": None, "draft": None},
        {"status": "blocked", "block_reason": None},
        {"block_reason": "refusal", "violations": ("placeholder",)},
        {"block_reason": "policy_violation", "violations": ()},
        {"block_reason": "refusal", "warnings": ("omitted_uncertain_inputs",)},
    ],
)
def test_inconsistent_outcomes_are_rejected(changes: dict[str, Any]) -> None:
    data = {"status": "blocked", "block_reason": "refusal", "kind": "reply", **changes}

    with pytest.raises(ValidationError):
        DraftOutcome.model_validate(data)


# --- The Claude call (real SDK over a mock transport) ------------------------------------


API_KEY = "sk-ant-test-0123456789-secret"


def model_with(handler: Any, **overrides: Any) -> ClaudeDraftingModel:
    http_client = anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(handler))
    settings = DraftingSettings(_env_file=None, api_key=API_KEY, **overrides)
    return ClaudeDraftingModel.from_settings(settings, http_client=http_client)


def message(text: str) -> dict[str, Any]:
    return {
        "id": "msg_01",
        "type": "message",
        "role": "assistant",
        "model": DEFAULT_DRAFTING_MODEL,
        "content": [{"type": "text", "text": text}],
        "stop_reason": "end_turn",
        "stop_details": None,
        "stop_sequence": None,
        "usage": {"input_tokens": 600, "output_tokens": 150},
    }


def test_settings_default_to_haiku_at_medium_effort() -> None:
    settings = DraftingSettings(_env_file=None, api_key=API_KEY)

    assert settings.drafting_model == "claude-haiku-5-5" == DEFAULT_DRAFTING_MODEL
    assert settings.drafting_effort == "medium"
    assert (settings.drafting_max_tokens, settings.drafting_max_tokens_cap) == (4096, 8192)
    with pytest.raises(ValidationError):
        DraftingSettings(
            _env_file=None, api_key=API_KEY, drafting_max_tokens=4096, drafting_max_tokens_cap=2048
        )


def test_request_has_no_tools_and_uses_structured_output() -> None:
    seen: list[dict[str, Any]] = []

    def handler(req: httpx2.Request) -> httpx2.Response:
        seen.append(json.loads(req.content))
        payload = json.dumps({"body": GOOD_BODY, "questions": []})
        return httpx2.Response(200, json=message(payload), headers={"request-id": "req_ok"})

    reply = model_with(handler).complete(CLARIFY_COMPANY)

    body = seen[0]
    assert "tools" not in body and "tool_choice" not in body
    assert not {"temperature", "top_p", "top_k"} & set(body)
    assert body["model"] == "claude-haiku-5-5"
    assert body["system"] == SYSTEM_PROMPT
    assert body["max_tokens"] == 4096
    assert body["output_config"]["effort"] == "medium"
    assert body["output_config"]["format"] == {
        "type": "json_schema",
        "schema": response_schema(CLARIFY_COMPANY),
    }
    assert body["messages"] == [{"role": "user", "content": build_user_message(CLARIFY_COMPANY)}]
    assert reply.text is not None and reply.request_id == "req_ok"


def test_larger_budget_is_twice_max_tokens_within_the_cap() -> None:
    model = model_with(lambda req: httpx2.Response(500))

    assert model.request_params(REPLY, larger_output=True)["max_tokens"] == 8192
    capped = model_with(lambda req: httpx2.Response(500), drafting_max_tokens_cap=6000)
    assert capped.request_params(REPLY, larger_output=True)["max_tokens"] == 6000


def test_api_failure_is_mapped_by_the_shared_transport(caplog: pytest.LogCaptureFixture) -> None:
    def handler(req: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            401,
            json={"type": "error", "error": {"type": "authentication_error", "message": "no"}},
            headers={"request-id": "req_401"},
        )

    with pytest.raises(ExtractionModelError) as failure:
        model_with(handler, drafting_transport_retries=0).complete(REPLY)

    assert failure.value.kind == "authentication"
    assert "Drafting call failed: kind=authentication" in caplog.text
    assert API_KEY not in caplog.text


# --- Follow-up promises ----------------------------------------------------------------


@pytest.mark.parametrize(
    "body",
    [
        "Our team will review your details and get back to you with the next steps.",
        "We will be in touch shortly.",
        "We'll send you a quote.",
        "I will call you tomorrow.",
        "Someone from our team will contact you.",
        "Our customer service team is going to look at it.",
        "Brightwell Facility Services will prepare an offer.",
        "You will hear from us soon.",
        "You'll receive an offer.",
        "We shall follow up.",
        "We are going to look into it.",
        "We will reach out to you.",
    ],
)
def test_follow_up_promises_are_blocked(body: str) -> None:
    assert "follow_up_promise" in violations(body)


@pytest.mark.parametrize(
    "body",
    [
        "Thank you for your enquiry.",
        "Thank you for contacting Brightwell Facility Services.",
        "We have received your message.",
        "We look forward to hearing from you.",
        "We would be glad to learn more about your needs.",
        "To prepare an offer, could you tell us the floor area?",
        "You mentioned your team will move in soon.",
        "Your office will need regular cleaning, as you describe.",
    ],
)
def test_harmless_acknowledgements_are_allowed(body: str) -> None:
    assert violations(body) == ()


# --- Dates: a customer's number does not authorize a date ---------------------------------


@pytest.mark.parametrize(
    "body",
    [
        "Could we visit on 3 December?",  # "3" comes from "3x per week"
        "Could we visit on December 3rd?",
        "Would the 3rd of December suit you?",
        "Could we visit on 1.12?",
        "Could we come at 3:40?",  # 3 and 40 were both stated, as other facts
    ],
)
def test_a_stated_number_does_not_authorize_a_date(body: str) -> None:
    assert "date_not_stated" in violations(body, request(timeline="by 1 December"))


@pytest.mark.parametrize(
    ("timeline", "body"),
    [
        ("by 1 December", "You would like it done by December 1st."),
        ("by 1 December", "You would like it done by the 1st of December."),
        ("before 05.12", "You mentioned before 05.12."),
        ("from 08:30 on weekdays", "You prefer cleaning from 08:30 on weekdays."),
    ],
)
def test_the_customers_own_date_may_be_repeated(timeline: str, body: str) -> None:
    assert violations(body, request(timeline=timeline)) == ()


# --- Invisible characters and lossless text handling ----------------------------------------


@pytest.mark.parametrize(
    "separator", ["\u00ad", "\u200b", "\u00a0", "\u202f", "\u2028", "\u2060", "\x0b", "\ufeff"]
)
def test_invisible_or_unusual_characters_are_blocked(separator: str) -> None:
    body = f"Thank you. We want to make sure{separator}it fits."

    assert violations(body) == ("irregular_characters",)


def test_line_breaks_tabs_and_crlf_are_allowed() -> None:
    body = "Hi Ingrid Holm,\r\n\r\nThank you for your enquiry.\n\n\tBrightwell Facility Services"

    assert violations(body) == ()


def test_draft_text_is_kept_exactly_as_the_model_wrote_it() -> None:
    body = "Hi Ingrid Holm,\n\nThank you for your enquiry. We want to make sure it\nfits."

    outcome = draft_reply(REPLY, FakeModel(answer(body)))

    assert outcome.draft is not None
    assert outcome.draft.body == body


def test_text_split_across_response_blocks_is_joined_without_loss() -> None:
    payload = json.dumps({"body": "Make sure it fits the service you need.", "questions": []})
    cut = payload.index("it fits")
    blocks = [
        {"type": "thinking", "thinking": "", "signature": "sig"},
        {"type": "text", "text": payload[:cut]},
        {"type": "text", "text": payload[cut:]},
    ]

    def handler(req: httpx2.Request) -> httpx2.Response:
        response = message("")
        response["content"] = blocks
        return httpx2.Response(200, json=response, headers={"request-id": "req_ok"})

    reply = model_with(handler).complete(REPLY)

    assert reply.text == payload
    assert json.loads(reply.text)["body"] == "Make sure it fits the service you need."


def test_the_validator_checks_exactly_the_draft_the_reviewer_sees(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import leadops.drafting as drafting

    checked: list[Draft] = []
    real = drafting.validate_draft

    def recording(draft: Draft, req: DraftRequest, crm_names: Any = ()) -> tuple:
        checked.append(draft)
        return real(draft, req, crm_names)

    monkeypatch.setattr(drafting, "validate_draft", recording)
    reply = answer("Hi Ingrid Holm, about regular office cleaning. Brightwell")

    outcome = draft_reply(REPLY, FakeModel(reply))

    assert outcome.draft is checked[0]
    assert outcome.draft.body == json.loads(reply.text or "")["body"]


def test_decoding_never_adds_a_missing_space() -> None:
    reply = answer("Hi, about regular officecleaning. Brightwell Facility Services")

    outcome = draft_reply(REPLY, FakeModel(reply))

    assert outcome.draft is not None
    assert "officecleaning" in outcome.draft.body
