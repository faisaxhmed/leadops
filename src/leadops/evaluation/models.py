"""Model stand-ins for offline evaluation, and the gated construction of real models.

Offline (gold) mode replaces the two Claude calls with deterministic stand-ins, so the
unchanged pipeline (validation, recovery, rules, lookup, drafting checks, proposals)
runs on known inputs and costs nothing:
- GoldExtractionModel answers with the case's expected extraction, serialised as the
  model's JSON response. Exact labels are used as they are. Free-text fields labelled
  by concepts are written from the first phrase of each concept (the canonical
  wording), so the rules see the customer's own words.
- TemplateDraftingModel writes a fixed, policy-compliant draft that asks exactly the
  required questions. It measures nothing about draft quality.

Model mode uses the real Claude models and is billed; build_real_models refuses to
build them unless the caller has confirmed the opt-in.
"""

import json
from typing import Any

from leadops.drafting import DraftingModel, DraftRequest
from leadops.evaluation.dataset import LEAD_FIELDS, Case, FieldExpectation
from leadops.extraction import MAX_INTENT_DETAIL_LENGTH, MAX_TIMELINE_LENGTH
from leadops.extraction_model import (
    ExtractionModel,
    ExtractionModelError,
    ModelReply,
    build_user_message,
)
from leadops.extraction_recovery import UNCERTAIN_FIELDS_KEY

GOLD_MODEL = "gold-labels"
TEMPLATE_MODEL = "template-draft"
_QUESTIONS = {
    "business_need": "Which of our services would you like a quote for?",
    "company": "Which company are you contacting us on behalf of?",
}


def offline_reply(text: str | None, *, model: str, stop_reason: str = "end_turn") -> ModelReply:
    """A reply that used no tokens: offline stand-ins are never billed."""
    return ModelReply(
        text=text,
        stop_reason=stop_reason,
        refusal_category="other" if stop_reason == "refusal" else None,
        model=model,
        request_id=None,
        input_tokens=0,
        output_tokens=0,
        transport_retries=0,
        max_tokens=4096,
    )


def gold_value(name: str, expectation: FieldExpectation) -> Any:
    """The value the gold extraction returns for one field."""
    if not expectation.concepts:
        return expectation.value
    canonical = [concept[0] for concept in expectation.concepts]
    if name == "requirements":
        return canonical
    limit = MAX_INTENT_DETAIL_LENGTH if name == "intent_detail" else MAX_TIMELINE_LENGTH
    return "; ".join(canonical)[:limit]


def gold_payload(case: Case) -> dict[str, Any]:
    fields = case.expected.extraction.fields
    payload = {name: gold_value(name, fields[name]) for name in LEAD_FIELDS}
    payload[UNCERTAIN_FIELDS_KEY] = list(case.expected.extraction.uncertain_fields)
    return payload


class GoldExtractionModel:
    """Answers with the case's expected extraction."""

    def __init__(self, case: Case) -> None:
        if case.expected.extraction.outcome != "ok":
            raise ValueError("gold extraction needs an ok extraction label")
        self.text = json.dumps(gold_payload(case), ensure_ascii=False)

    def complete(self, enquiry: Any, *, larger_output: bool = False) -> ModelReply:
        return offline_reply(self.text, model=GOLD_MODEL)


class TemplateDraftingModel:
    """A fixed draft asking exactly the required questions."""

    def complete(self, request: DraftRequest, *, larger_output: bool = False) -> ModelReply:
        questions = [
            {"topic": topic, "text": _QUESTIONS[topic]} for topic in request.required_topics
        ]
        lines = ["Hello,", "", f"Thank you for contacting {request.business_name}."]
        lines += [question["text"] for question in questions]
        lines += ["", "Kind regards,", request.business_name]
        body = "\n".join(lines)
        return offline_reply(
            json.dumps({"body": body, "questions": questions}), model=TEMPLATE_MODEL
        )


class ScriptedExtractionModel:
    """Plays a fixed sequence of behaviours, one per call, for the generated
    blocked-extraction cases: a reply text, "refusal", "cut_off" or "api_error". The
    enquiry first passes the real input check (build_user_message), so an over-long
    body is refused exactly as the Claude model refuses it."""

    def __init__(self, *behaviours: str) -> None:
        self.behaviours = list(behaviours)
        self.calls = 0

    def complete(self, enquiry: Any, *, larger_output: bool = False) -> ModelReply:
        build_user_message(enquiry)
        behaviour = self.behaviours[min(self.calls, len(self.behaviours) - 1)]
        self.calls += 1
        if behaviour == "api_error":
            raise ExtractionModelError("server_error", status_code=500)
        if behaviour == "refusal":
            return offline_reply(None, model="scripted", stop_reason="refusal")
        if behaviour == "cut_off":
            return offline_reply('{"contact_name": "Ka', model="scripted", stop_reason="max_tokens")
        return offline_reply(behaviour, model="scripted")


def build_real_models(*, confirmed: bool) -> tuple[ExtractionModel, DraftingModel]:
    """The billed Claude models from ANTHROPIC_* settings. Refuses unless confirmed."""
    if not confirmed:
        raise PermissionError("model mode is billed and needs an explicit opt-in")
    from leadops.config import DraftingSettings, ExtractionSettings
    from leadops.drafting import ClaudeDraftingModel
    from leadops.extraction_model import ClaudeExtractionModel

    return (
        ClaudeExtractionModel.from_settings(ExtractionSettings()),
        ClaudeDraftingModel.from_settings(DraftingSettings()),
    )
