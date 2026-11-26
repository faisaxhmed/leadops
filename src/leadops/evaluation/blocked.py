"""Generated offline cases for blocked extractions, kept apart from the labelled dataset.

A blocked extraction depends on how the model call fails (refusal, cut-off answers, an
API error) or on the input itself (a body over the length limit), which a stored
dataset of real-looking emails cannot reproduce. Each generated case therefore pairs
a short synthetic message with a scripted model behaviour, and expects the documented
handling: the enquiry stops after extraction, is shown for manual handling with its
block reason, and gets no qualification, lookup, draft or proposal.
"""

import json
from dataclasses import dataclass
from datetime import UTC, datetime

from leadops.evaluation.dataset import (
    LEAD_FIELDS,
    Expected,
    ExpectedDraft,
    ExpectedDuplicates,
    ExpectedExtraction,
    ExpectedProposals,
    Message,
    SimulatedCrm,
)
from leadops.evaluation.models import ScriptedExtractionModel
from leadops.evaluation.runner import EvaluationCase
from leadops.extraction_model import MAX_BODY_LENGTH
from leadops.extraction_recovery import UNCERTAIN_FIELDS_KEY

CATEGORY = "blocked_extraction"


@dataclass(frozen=True)
class BlockedCase:
    case: EvaluationCase
    behaviours: tuple[str, ...]

    def model(self) -> ScriptedExtractionModel:
        return ScriptedExtractionModel(*self.behaviours)


def _payload(**fields: object) -> str:
    data = {name: fields.get(name) for name in LEAD_FIELDS}
    data[UNCERTAIN_FIELDS_KEY] = []
    return json.dumps(data)


def _case(number: int, slug: str, scenario: str, body: str, reason: str) -> EvaluationCase:
    message = Message(
        gmail_id=f"b10c{number:012x}",
        from_address=f"sender{number}@generated-cases.no",
        received_at=datetime(2026, 11, 26, 12, number, tzinfo=UTC),
        subject=f"Generated case {slug}",
        body=body,
    )
    expected = Expected(
        extraction=ExpectedExtraction(outcome="blocked", block_reason=reason),  # type: ignore[arg-type]
        duplicates=ExpectedDuplicates(relationship="new"),
        proposals=ExpectedProposals(lead="extraction_blocked", task="no_followup_recommended"),
        draft=ExpectedDraft(kind="none"),
    )
    return EvaluationCase(
        id=f"blk-{slug}",
        category=CATEGORY,
        tags=(),
        scenario=scenario,
        message=message,
        crm=SimulatedCrm(),
        expected=expected,
    )


_ENQUIRY = "Hello, we would like a quote for office cleaning twice a week. Kind regards, Kari"


def generated_cases() -> list[BlockedCase]:
    """One case per blocking path of the extraction review policy."""
    long_body = (_ENQUIRY + "\n") * (MAX_BODY_LENGTH // len(_ENQUIRY) + 2)
    return [
        BlockedCase(
            _case(1, "too-long", "Body over the length limit; never sent or truncated.",
                  long_body, "enquiry_too_long"),
            (_payload(intent="sales_enquiry"),),
        ),
        BlockedCase(
            _case(2, "refusal", "The model refuses to answer.", _ENQUIRY, "refusal"),
            ("refusal",),
        ),
        BlockedCase(
            _case(3, "api-error", "The API call fails after transport retries.",
                  _ENQUIRY, "api_error"),
            ("api_error",),
        ),
        BlockedCase(
            _case(4, "cut-off-twice", "Both answers are cut off at the output limit.",
                  _ENQUIRY, "attempts_exhausted"),
            ("cut_off", "cut_off"),
        ),
        BlockedCase(
            _case(5, "nothing-returned", "A valid answer with every field null.",
                  _ENQUIRY, "no_usable_details"),
            (_payload(),),
        ),
        BlockedCase(
            _case(6, "everything-discarded", "Every returned value fails validation.",
                  _ENQUIRY, "no_usable_details"),
            (_payload(email="not an address", team_size=-5, intent="purchase"),),
        ),
    ]  # fmt: skip


def expected_recommendations() -> list[str]:
    """A blocked enquiry is recommended for manual handling only."""
    return ["handle_manually"]
