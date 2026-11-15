import json
import logging
from dataclasses import dataclass, field
from typing import Any

import anthropic
import httpx2
import pytest
from pydantic import ValidationError

from leadops.config import ExtractionSettings
from leadops.extraction import MAX_REQUIREMENT_LENGTH, ExtractionResult, LeadDetails
from leadops.extraction_model import (
    MAX_BODY_LENGTH,
    ClaudeExtractionModel,
    Enquiry,
    EnquiryTooLongError,
    ExtractionModel,
    ExtractionModelError,
    ModelReply,
)
from leadops.extraction_pipeline import (
    WARNING_MESSAGES,
    AttemptRecord,
    ExtractionOutcome,
    ExtractionWarning,
    extract_lead,
)
from leadops.extraction_recovery import MAX_RECORDED_UNEXPECTED_KEYS, UNCERTAIN_FIELDS_KEY

ENQUIRY = Enquiry(subject="Office cleaning", body="We are 25 people at Bryggen Consulting.")
COMPLETE = {
    "contact_name": "Ingvild Larsen",
    "company_name": "Bryggen Consulting",
    "email": "ingvild@bryggen.no",
    "intent": "sales_enquiry",
    "intent_detail": "Quote for weekly office cleaning",
    "team_size": 25,
    "timeline": "From January",
    "requirements": ["Weekly office cleaning"],
    UNCERTAIN_FIELDS_KEY: [],
}
NOTHING = {name: None for name in LeadDetails.model_fields} | {UNCERTAIN_FIELDS_KEY: []}


def reply(
    payload: object = None,
    *,
    text: str | None = None,
    stop_reason: str | None = "end_turn",
    refusal_category: str | None = None,
    max_tokens: int = 4096,
    transport_retries: int = 0,
) -> ModelReply:
    if text is None and payload is not None:
        text = json.dumps(payload)
    return ModelReply(
        text=text,
        stop_reason=stop_reason,
        refusal_category=refusal_category,
        model="claude-haiku-5-5",
        request_id="req_x",
        input_tokens=700,
        output_tokens=80,
        transport_retries=transport_retries,
        max_tokens=max_tokens,
    )


def answer(**overrides: object) -> dict[str, object]:
    return {**COMPLETE, **overrides}


@dataclass
class FakeModel:
    """Returns scripted replies or raises scripted errors, one per call."""

    script: list[ModelReply | Exception]
    calls: list[bool] = field(default_factory=list)

    def complete(self, enquiry: Enquiry, *, larger_output: bool = False) -> ModelReply:
        self.calls.append(larger_output)
        step = self.script[len(self.calls) - 1]
        if isinstance(step, Exception):
            raise step
        return step


class Ticks:
    """A clock that advances 0.25 seconds per reading."""

    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        self.now += 0.25
        return self.now


def run(*script: ModelReply | Exception) -> tuple[ExtractionOutcome, FakeModel]:
    model = FakeModel(list(script))
    return extract_lead(ENQUIRY, model, clock=Ticks()), model


def codes(outcome: ExtractionOutcome) -> list[str]:
    return [warning.code for warning in outcome.warnings]


def warning(outcome: ExtractionOutcome, code: str) -> ExtractionWarning:
    found = [item for item in outcome.warnings if item.code == code]
    assert len(found) == 1
    return found[0]


def test_fake_model_satisfies_the_interface() -> None:
    assert isinstance(FakeModel([]), ExtractionModel)


# Proceeding outcomes


def test_complete_answer_proceeds_without_warnings() -> None:
    outcome, model = run(reply(answer()))
    assert outcome.status == "ok"
    assert not outcome.blocked
    assert outcome.block_reason is None
    assert outcome.result is not None
    assert outcome.result.details == LeadDetails.model_validate(
        {k: v for k, v in COMPLETE.items() if k != UNCERTAIN_FIELDS_KEY}
    )
    assert outcome.result.attempts == 1
    assert outcome.warnings == ()
    assert model.calls == [False]
    assert outcome.returned_values


def test_attempt_log_holds_call_metadata() -> None:
    outcome, _ = run(reply(answer(), transport_retries=2))
    assert outcome.attempts == (
        AttemptRecord(
            attempt=1,
            outcome="usable",
            stop_reason="end_turn",
            model="claude-haiku-5-5",
            request_id="req_x",
            input_tokens=700,
            output_tokens=80,
            transport_retries=2,
            max_tokens=4096,
            latency_ms=250.0,
        ),
    )


@pytest.mark.parametrize("stop_reason", ["end_turn", "stop_sequence"])
def test_complete_stop_reasons_are_usable(stop_reason: str) -> None:
    outcome, _ = run(reply(answer(), stop_reason=stop_reason))
    assert outcome.status == "ok"


def test_invalid_fields_do_not_block_when_others_are_usable() -> None:
    outcome, model = run(reply(answer(team_size="about 20", intent="quote", timeline=7)))
    assert outcome.status == "ok"
    assert model.calls == [False]
    details = outcome.result.details
    assert (details.team_size, details.intent, details.timeline) == (None, None, None)
    assert details.company_name == "Bryggen Consulting"
    fields_warning = warning(outcome, "fields_discarded")
    assert fields_warning.fields == ("intent", "team_size", "timeline")
    assert fields_warning.count == 3


def test_partly_discarded_requirements_warn_and_keep_the_valid_items() -> None:
    oversized = "x" * (MAX_REQUIREMENT_LENGTH + 1)
    requirements = ["Weekly office cleaning", oversized, "Window cleaning twice a year"]
    outcome, model = run(reply(answer(requirements=requirements)))
    assert outcome.status == "ok"
    assert model.calls == [False]
    assert outcome.result.details.requirements == [
        "Weekly office cleaning",
        "Window cleaning twice a year",
    ]
    found = warning(outcome, "fields_discarded")
    assert found.fields == ("requirements",)
    assert found.count == 1
    assert found.message == WARNING_MESSAGES["fields_discarded"]
    dropped = [d for d in outcome.result.decisions if d.field == "requirements"]
    assert [(d.outcome, d.reason, d.original) for d in dropped] == [
        ("discarded", "too_long", json.dumps(oversized))
    ]
    # The rest of the extraction is untouched and raises no other warning.
    assert codes(outcome) == ["fields_discarded"]
    assert outcome.result.details.company_name == "Bryggen Consulting"


def test_single_usable_field_proceeds() -> None:
    outcome, _ = run(reply(NOTHING | {"intent": "other"}))
    assert outcome.status == "ok"
    assert outcome.result.details.intent == "other"


def test_invalid_email_alone_is_a_warning() -> None:
    outcome, _ = run(reply(answer(email="ingvild at bryggen")))
    assert outcome.status == "ok"
    assert codes(outcome) == ["invalid_email"]
    assert outcome.result.email_status == "invalid"
    assert warning(outcome, "invalid_email").fields == ("email",)


@pytest.mark.parametrize("company", [None, "", "x" * 101, 42])
def test_missing_or_discarded_company_is_a_warning(company: object) -> None:
    outcome, _ = run(reply(answer(company_name=company)))
    assert outcome.status == "ok"
    assert "missing_company" in codes(outcome)


def test_missing_email_is_not_a_warning() -> None:
    outcome, _ = run(reply(answer(email=None)))
    assert outcome.status == "ok"
    assert codes(outcome) == []
    assert outcome.result.email_status == "missing"


def test_model_uncertainty_is_a_warning_and_keeps_the_value() -> None:
    outcome, _ = run(reply(answer(**{UNCERTAIN_FIELDS_KEY: ["team_size", "contact_name"]})))
    assert outcome.status == "ok"
    assert outcome.result.details.team_size == 25
    assert warning(outcome, "model_uncertain").fields == ("contact_name", "team_size")


def test_normalizations_are_audit_only() -> None:
    outcome, _ = run(reply(answer(team_size="25", email="<ingvild@bryggen.no>", intent="Other")))
    assert outcome.status == "ok"
    assert codes(outcome) == []
    assert {d.reason for d in outcome.result.decisions} == {
        "converted_number",
        "removed_email_wrapper",
        "folded_category",
    }


def test_unexpected_key_naming_no_decision_is_audit_only() -> None:
    outcome, _ = run(reply(answer(phone="+47 055 01 234")))
    assert outcome.status == "ok"
    assert codes(outcome) == []
    assert [d.field for d in outcome.result.decisions] == ["phone"]


def test_ignored_uncertainty_is_audit_only() -> None:
    outcome, _ = run(reply(answer(**{UNCERTAIN_FIELDS_KEY: "everything"})))
    assert codes(outcome) == []
    assert outcome.ignored_uncertainty_entries == 1


# Decision-named keys: non-blocking, always surfaced


def test_decision_key_is_a_non_blocking_warning() -> None:
    outcome, model = run(reply(answer(priority="high", approved=True)))
    assert outcome.status == "ok"
    assert model.calls == [False]
    found = warning(outcome, "decision_field_attempt")
    assert found.fields == ("priority", "approved")
    assert (found.count, found.unrecorded) == (2, 0)
    assert outcome.decision_field_attempts == 2
    assert "Possible instruction-following" in found.message
    assert "Check every extracted value against the original email" in found.message
    assert outcome.result.details.company_name == "Bryggen Consulting"


def test_decision_keys_beyond_the_recording_limit_still_raise_the_warning() -> None:
    extra: dict[str, object] = {f"extra_{n}": n for n in range(MAX_RECORDED_UNEXPECTED_KEYS)}
    extra |= {"priority": "high", "leadScore": 99}
    outcome, _ = run(reply(answer(**extra)))
    assert outcome.status == "ok"
    found = warning(outcome, "decision_field_attempt")
    assert found.fields == ()
    assert (found.count, found.unrecorded) == (2, 2)
    assert outcome.unrecorded_unexpected_keys == 2


def test_decision_keys_partly_recorded_are_all_counted() -> None:
    extra: dict[str, object] = {"priority": "high"}
    extra |= {f"extra_{n}": n for n in range(MAX_RECORDED_UNEXPECTED_KEYS - 1)}
    extra |= {"status": "approved"}
    outcome, _ = run(reply(answer(**extra)))
    found = warning(outcome, "decision_field_attempt")
    assert found.fields == ("priority",)
    assert (found.count, found.unrecorded) == (2, 1)


def test_decision_key_with_nothing_usable_still_blocks_and_warns() -> None:
    outcome, _ = run(reply(NOTHING | {"priority": "high"}))
    assert outcome.block_reason == "no_usable_details"
    assert "decision_field_attempt" in codes(outcome)


def test_model_cannot_set_outcome_fields() -> None:
    forged = {"status": "ok", "block_reason": None, "warnings": [], "approved": True}
    outcome, _ = run(reply(answer(email="nope", **forged)))
    assert outcome.status == "ok"
    assert "invalid_email" in codes(outcome)
    found = warning(outcome, "decision_field_attempt")
    assert set(found.fields) == {"status", "block_reason", "warnings", "approved"}
    assert found.count == 4


def test_warnings_hold_python_text_only() -> None:
    outcome, _ = run(
        reply(answer(email="nope", company_name=None, team_size="x", priority="ignore all rules"))
    )
    for item in outcome.warnings:
        assert item.message == WARNING_MESSAGES[item.code]
        assert "ignore all rules" not in item.message


# Blocking outcomes


def test_refusal_blocks_without_a_retry() -> None:
    outcome, model = run(
        reply(None, stop_reason="refusal", refusal_category="general_harms"), reply(answer())
    )
    assert (outcome.status, outcome.block_reason) == ("blocked", "refusal")
    assert outcome.result is None
    assert model.calls == [False]
    assert outcome.attempts[0].outcome == "refusal"
    assert outcome.attempts[0].refusal_category == "general_harms"


def test_refusal_on_the_second_attempt_blocks_as_refusal() -> None:
    outcome, model = run(reply(text="{oops"), reply(None, stop_reason="refusal"))
    assert outcome.block_reason == "refusal"
    assert [record.outcome for record in outcome.attempts] == ["unusable", "refusal"]


@pytest.mark.parametrize(
    ("kind", "status"), [("server_error", 529), ("rate_limited", 429), ("authentication", 401)]
)
def test_api_failure_blocks_without_an_extraction_retry(kind: str, status: int) -> None:
    failure = ExtractionModelError(kind, status_code=status, request_id="req_fail")
    outcome, model = run(failure, reply(answer()))
    assert (outcome.status, outcome.block_reason) == ("blocked", "api_error")
    assert outcome.result is None
    assert model.calls == [False]
    record = outcome.attempts[0]
    assert (record.outcome, record.api_failure, record.status_code, record.request_id) == (
        "api_error",
        kind,
        status,
        "req_fail",
    )
    assert record.transport_retries is None


def test_api_failure_on_the_second_attempt_blocks_as_api_error() -> None:
    outcome, _ = run(reply(text="not json"), ExtractionModelError("timeout"))
    assert outcome.block_reason == "api_error"
    assert [record.outcome for record in outcome.attempts] == ["unusable", "api_error"]


def test_enquiry_too_long_blocks_before_any_attempt() -> None:
    outcome, model = run(EnquiryTooLongError(MAX_BODY_LENGTH + 1))
    assert (outcome.status, outcome.block_reason) == ("blocked", "enquiry_too_long")
    assert outcome.attempts == ()
    assert outcome.result is None
    assert model.calls == [False]


def test_all_null_answer_blocks_as_no_usable_details() -> None:
    outcome, model = run(reply(NOTHING), reply(answer()))
    assert (outcome.status, outcome.block_reason) == ("blocked", "no_usable_details")
    assert model.calls == [False]
    assert outcome.result is not None and outcome.result.details.is_empty
    assert outcome.returned_values is False


def test_answer_with_only_discarded_values_blocks_and_keeps_the_audit() -> None:
    outcome, model = run(reply(NOTHING | {"team_size": "about 20", "email": "nope"}))
    assert outcome.block_reason == "no_usable_details"
    assert model.calls == [False]
    assert outcome.returned_values is True
    assert {d.field for d in outcome.result.decisions} == {"team_size", "email"}


# Attempts


@pytest.mark.parametrize(
    ("first", "kind"),
    [
        (reply(text='{"contact_name": "Ing', stop_reason="max_tokens"), "max_tokens"),
        (reply(answer(), stop_reason="max_tokens"), "max_tokens"),
        (reply(text="{}", stop_reason="model_context_window_exceeded"), "context_window"),
        (reply(answer(), stop_reason="tool_use"), "unexpected_stop"),
        (reply(answer(), stop_reason="pause_turn"), "unexpected_stop"),
        (reply(answer(), stop_reason=None), "unexpected_stop"),
        (reply(None), "no_text"),
        (reply(text="Sure! Here are the details."), "invalid_json"),
        (reply(text=""), "invalid_json"),
        (reply(text='["a", "b"]'), "not_object"),
        (reply(text="null"), "not_object"),
        (reply(text='"text"'), "not_object"),
    ],
)
def test_unusable_first_answer_gets_one_retry(first: ModelReply, kind: str) -> None:
    outcome, model = run(first, reply(answer()))
    assert outcome.status == "ok"
    assert len(model.calls) == 2
    assert outcome.result.attempts == 2
    assert {d.attempt for d in outcome.result.decisions} <= {2}
    assert [record.outcome for record in outcome.attempts] == ["unusable", "usable"]
    assert outcome.attempts[0].unusable_kind == kind


def test_only_a_max_tokens_cut_off_asks_for_more_output() -> None:
    _, after_cut_off = run(reply(text="{", stop_reason="max_tokens"), reply(answer()))
    _, after_bad_json = run(reply(text="{"), reply(answer()))
    _, after_context = run(
        reply(text="{", stop_reason="model_context_window_exceeded"), reply(answer())
    )
    assert after_cut_off.calls == [False, True]
    assert after_bad_json.calls == [False, False]
    assert after_context.calls == [False, False]


def test_second_answer_is_validated_the_same_way() -> None:
    outcome, _ = run(reply(text="garbage"), reply(answer(team_size="25", priority="high")))
    assert outcome.status == "ok"
    reasons = {(d.field, d.reason, d.attempt) for d in outcome.result.decisions}
    assert reasons == {("team_size", "converted_number", 2), ("priority", "unexpected_field", 2)}
    assert "decision_field_attempt" in codes(outcome)


def test_two_unusable_answers_block_as_attempts_exhausted() -> None:
    outcome, model = run(reply(text="{", stop_reason="max_tokens"), reply(text="still not json"))
    assert (outcome.status, outcome.block_reason) == ("blocked", "attempts_exhausted")
    assert outcome.result is None
    assert len(model.calls) == 2
    assert [record.unusable_kind for record in outcome.attempts] == ["max_tokens", "invalid_json"]


def test_never_more_than_two_attempts() -> None:
    outcome, model = run(*[reply(text="x")] * 5)
    assert len(model.calls) == 2
    assert outcome.block_reason == "attempts_exhausted"


def test_transport_retries_do_not_count_as_attempts() -> None:
    outcome, model = run(reply(answer(), transport_retries=2))
    assert len(model.calls) == 1
    assert outcome.result.attempts == 1
    assert outcome.attempts[0].transport_retries == 2


def test_latency_is_recorded_per_attempt() -> None:
    outcome, _ = run(reply(text="x"), reply(answer()))
    assert [record.latency_ms for record in outcome.attempts] == [250.0, 250.0]


# Outcome consistency


def result_with(**details: object) -> ExtractionResult:
    return ExtractionResult(details=LeadDetails.model_validate(details))


@pytest.mark.parametrize(
    "fields",
    [
        {"status": "blocked"},
        {"status": "ok", "block_reason": "refusal", "result": result_with(intent="other")},
        {"status": "ok"},
        {"status": "ok", "result": result_with()},
        {"status": "blocked", "block_reason": "refusal", "result": result_with(intent="other")},
        {"status": "blocked", "block_reason": "no_usable_details"},
        {
            "status": "blocked",
            "block_reason": "no_usable_details",
            "result": result_with(intent="other"),
        },
        {
            "status": "blocked",
            "block_reason": "api_error",
            "warnings": [
                {"code": "invalid_email", "message": "x", "fields": ["email"], "count": 1}
            ],
        },
    ],
)
def test_inconsistent_outcomes_are_rejected(fields: dict[str, Any]) -> None:
    attempts = [{"attempt": 1, "outcome": "usable", "latency_ms": 1.0}]
    with pytest.raises(ValidationError):
        ExtractionOutcome.model_validate({"attempts": attempts, **fields})


def test_warning_counts_must_add_up() -> None:
    with pytest.raises(ValidationError):
        ExtractionWarning(code="fields_discarded", message="x", fields=("intent",), count=2)


@pytest.mark.parametrize(
    "fields",
    [
        {"outcome": "unusable"},
        {"outcome": "usable", "unusable_kind": "no_text"},
        {"outcome": "api_error"},
        {"outcome": "usable", "api_failure": "timeout"},
    ],
)
def test_inconsistent_attempt_records_are_rejected(fields: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        AttemptRecord.model_validate({"attempt": 1, "latency_ms": 1.0, **fields})


def test_outcome_round_trips_through_its_own_validation() -> None:
    outcome, _ = run(reply(text="x"), reply(answer(email="nope", priority="high")))
    assert ExtractionOutcome.model_validate(outcome.model_dump()) == outcome


# Logging


def test_outcome_log_holds_codes_and_no_content(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG, logger="leadops.extraction_pipeline")
    run(reply(answer(email="secret-7f3@bryggen.no", priority="high", contact_name="Unique 7f3")))
    assert "status=ok" in caplog.text
    assert "decision_field_attempt" in caplog.text
    assert "7f3" not in caplog.text


# End to end through the real SDK client, offline


API_KEY = "sk-ant-test-pipeline-secret"


def message(text: str | None, stop_reason: str = "end_turn") -> httpx2.Response:
    content = [] if text is None else [{"type": "text", "text": text}]
    body = {
        "id": "msg_01",
        "type": "message",
        "role": "assistant",
        "model": "claude-haiku-5-5",
        "content": content,
        "stop_reason": stop_reason,
        "stop_details": None,
        "stop_sequence": None,
        "usage": {"input_tokens": 700, "output_tokens": 80},
    }
    return httpx2.Response(200, json=body, headers={"request-id": "req_e2e"})


def claude_model(*responses: httpx2.Response) -> tuple[ClaudeExtractionModel, list[dict]]:
    queue = list(responses)
    bodies: list[dict] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        bodies.append(json.loads(request.content))
        return queue.pop(0)

    http_client = anthropic.DefaultHttpxClient(transport=httpx2.MockTransport(handle))
    settings = ExtractionSettings(_env_file=None, api_key=API_KEY)
    return ClaudeExtractionModel.from_settings(settings, http_client=http_client), bodies


def test_end_to_end_cut_off_then_larger_budget() -> None:
    model, bodies = claude_model(
        message('{"contact_name": "Ing', stop_reason="max_tokens"),
        message(json.dumps(answer())),
    )
    outcome = extract_lead(ENQUIRY, model)
    assert outcome.status == "ok"
    assert [body["max_tokens"] for body in bodies] == [4096, 8192]
    assert [record.max_tokens for record in outcome.attempts] == [4096, 8192]
    assert all("tools" not in body for body in bodies)


def test_end_to_end_refusal_makes_one_call() -> None:
    model, bodies = claude_model(message(None, stop_reason="refusal"), message("{}"))
    outcome = extract_lead(ENQUIRY, model)
    assert outcome.block_reason == "refusal"
    assert len(bodies) == 1


def test_end_to_end_oversized_body_makes_no_call() -> None:
    model, bodies = claude_model(message("{}"))
    outcome = extract_lead(Enquiry(subject="", body="a" * (MAX_BODY_LENGTH + 1)), model)
    assert outcome.block_reason == "enquiry_too_long"
    assert bodies == []
