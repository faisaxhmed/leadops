"""Lead details extracted from an enquiry email, and the record of how they were checked.

LeadDetails holds only values that passed validation; None means the enquiry does not
say, or that the value returned could not be accepted. Every value Python normalized
or discarded, and every value the model reported as uncertain, is recorded as a
FieldDecision in an ExtractionResult. Python builds these records; model output never
fills them, and a model-reported uncertainty can only flag a value that already passed
validation.

Gmail metadata about the message (sender address, message IDs, timestamps) stays in
RawEmail and is never copied here, so the sender address is never substituted for
the contact address the customer gave.
"""

import json
from typing import Annotated, Literal, Self, get_args

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from leadops.email_address import MAX_EMAIL_LENGTH, parse_email

Intent = Literal["sales_enquiry", "support_request", "partnership", "other"]
EmailStatus = Literal["valid", "invalid", "missing"]
DecisionOutcome = Literal["normalized", "discarded", "flagged"]
NormalizeReason = Literal[
    "converted_number",
    "removed_email_wrapper",
    "wrapped_single_requirement",
    "folded_category",
]
DiscardReason = Literal[
    "wrong_type",
    "too_long",
    "too_many_items",
    "out_of_range",
    "unknown_category",
    "invalid_email",
    "ambiguous",
    "unexpected_field",
]
FlagReason = Literal["model_uncertain"]
DecisionReason = NormalizeReason | DiscardReason | FlagReason
DecisionSource = Literal["python", "model"]

MAX_NAME_LENGTH = 100
MAX_INTENT_DETAIL_LENGTH = 200
MAX_TIMELINE_LENGTH = 200
MAX_REQUIREMENTS = 20
MAX_REQUIREMENT_LENGTH = 300
MAX_DECISION_FIELD_LENGTH = 64
MAX_ORIGINAL_LENGTH = 1000
MAX_DETAIL_LENGTH = 200
MAX_EXTRACTION_ATTEMPTS = 2

_REASONS_BY_OUTCOME: dict[str, tuple[str, ...]] = {
    "normalized": get_args(NormalizeReason),
    "discarded": get_args(DiscardReason),
    "flagged": get_args(FlagReason),
}
_UNCERTAIN_REASONS = ("ambiguous", "model_uncertain")
# Reasons that only make sense for some fields. Reasons not listed here (wrong_type,
# ambiguous, model_uncertain) apply to every field; unexpected_field applies only to
# keys that are not fields and is checked separately.
_REASON_FIELDS: dict[str, frozenset[str]] = {
    "converted_number": frozenset({"team_size"}),
    "removed_email_wrapper": frozenset({"email"}),
    "wrapped_single_requirement": frozenset({"requirements"}),
    "folded_category": frozenset({"intent"}),
    "invalid_email": frozenset({"email"}),
    "unknown_category": frozenset({"intent"}),
    "too_many_items": frozenset({"requirements"}),
    "out_of_range": frozenset({"team_size"}),
    "too_long": frozenset(
        {"contact_name", "company_name", "email", "intent_detail", "timeline", "requirements"}
    ),
}


def as_json(value: object) -> str:
    """The JSON text used for original and result values in FieldDecision records."""
    return json.dumps(value, ensure_ascii=False)


class LeadDetails(BaseModel):
    """Enquiry fields extracted by the model, each validated.

    email is the address exactly as the customer gave it (trimmed); its normalized
    and ASCII-domain forms come from leadops.email_address. Fields are validated
    independently of each other (there are no cross-field validators), so a single
    field can be checked with model_validate({name: value}).
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    contact_name: Annotated[str, Field(max_length=MAX_NAME_LENGTH)] | None = None
    company_name: Annotated[str, Field(max_length=MAX_NAME_LENGTH)] | None = None
    email: Annotated[str, Field(max_length=MAX_EMAIL_LENGTH)] | None = None
    intent: Intent | None = None
    intent_detail: Annotated[str, Field(max_length=MAX_INTENT_DETAIL_LENGTH)] | None = None
    # Strict, because lax mode would turn True into 1, "25" into 25 and 25.0 into 25.
    team_size: Annotated[int, Field(gt=0, strict=True)] | None = None
    timeline: Annotated[str, Field(max_length=MAX_TIMELINE_LENGTH)] | None = None
    requirements: (
        Annotated[
            list[Annotated[str, Field(max_length=MAX_REQUIREMENT_LENGTH)]],
            Field(max_length=MAX_REQUIREMENTS),
        ]
        | None
    ) = None

    @field_validator(
        "contact_name",
        "company_name",
        "email",
        "intent",
        "intent_detail",
        "timeline",
        mode="before",
    )
    @classmethod
    def blank_text_is_unknown(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip() or None
        return value

    @field_validator("requirements", mode="before")
    @classmethod
    def drop_blank_requirements(cls, value: object) -> object:
        if not isinstance(value, list):
            return value
        items = [item.strip() if isinstance(item, str) else item for item in value]
        items = [item for item in items if item != ""]
        return items or None

    @field_validator("email")
    @classmethod
    def validate_email(cls, value: str | None) -> str | None:
        if value is not None:
            # Raises InvalidEmailError, a ValueError. The original is kept unchanged.
            parse_email(value)
        return value

    @property
    def is_empty(self) -> bool:
        """True when no email_address.pyfield holds a value."""
        return all(getattr(self, name) is None for name in type(self).model_fields)


_LEAD_FIELDS = frozenset(LeadDetails.model_fields)


class FieldDecision(BaseModel):
    """One recorded decision about one returned value.

    - normalized: the value was converted without changing its meaning; result holds
      the accepted value.
    - discarded: the value could not be accepted; the field is None (except a single
      oversized requirements item, which is dropped from an otherwise kept list).
    - flagged: the model reported uncertainty about a value that passed validation;
      the value is kept and marked for optional review.

    original and result are JSON text (see as_json) kept for audit only; they never
    reach tools, drafts or the model. detail is a short explanation written by
    Python, never text from the model.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    field: Annotated[str, Field(min_length=1, max_length=MAX_DECISION_FIELD_LENGTH)]
    attempt: Annotated[int, Field(ge=1, le=MAX_EXTRACTION_ATTEMPTS, strict=True)]
    outcome: DecisionOutcome
    reason: DecisionReason
    original: Annotated[str, Field(max_length=MAX_ORIGINAL_LENGTH)]
    original_truncated: Annotated[bool, Field(strict=True)] = False
    result: Annotated[str, Field(max_length=MAX_ORIGINAL_LENGTH)] | None = None
    detail: Annotated[str, Field(min_length=1, max_length=MAX_DETAIL_LENGTH)] | None = None

    @model_validator(mode="after")
    def check_consistency(self) -> Self:
        if self.reason not in _REASONS_BY_OUTCOME[self.outcome]:
            raise ValueError(f"reason {self.reason} does not fit outcome {self.outcome}")
        if (self.result is not None) != (self.outcome == "normalized"):
            raise ValueError("result is required for normalized decisions and only for them")
        if self.original_truncated and len(self.original) != MAX_ORIGINAL_LENGTH:
            raise ValueError("a truncated original must be stored at the maximum length")
        return self

    @property
    def source(self) -> DecisionSource:
        """model when the model reported the uncertainty; python for every check."""
        return "model" if self.reason == "model_uncertain" else "python"

    @property
    def uncertain(self) -> bool:
        """True when the decision is about uncertainty rather than a clear rule."""
        return self.reason in _UNCERTAIN_REASONS


def _is_requirement_item_discard(decision: FieldDecision) -> bool:
    return (
        decision.field == "requirements"
        and decision.outcome == "discarded"
        and decision.reason == "too_long"
    )


class ExtractionResult(BaseModel):
    """Validated details, the decisions taken on the way, and the number of model calls.

    Decisions must agree with the details: a discarded field is None, a normalized or
    flagged field holds a value, a normalized result equals the value kept, and every
    decision comes from the final attempt, the only one whose values are used.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    details: LeadDetails
    decisions: tuple[FieldDecision, ...] = ()
    attempts: Annotated[int, Field(ge=1, le=MAX_EXTRACTION_ATTEMPTS, strict=True)] = 1

    @model_validator(mode="after")
    def check_decisions(self) -> Self:
        seen: set[tuple[str, str]] = set()
        for decision in self.decisions:
            if decision.attempt != self.attempts:
                raise ValueError("decisions must come from the final attempt")
            if (decision.reason == "unexpected_field") == (decision.field in _LEAD_FIELDS):
                raise ValueError("unexpected_field is for unknown fields and only for them")
            allowed_fields = _REASON_FIELDS.get(decision.reason)
            if allowed_fields is not None and decision.field not in allowed_fields:
                raise ValueError(f"reason {decision.reason} does not apply to {decision.field}")

            if not _is_requirement_item_discard(decision):
                key = (decision.field, decision.outcome)
                if key in seen:
                    raise ValueError(f"more than one {decision.outcome} decision for a field")
                seen.add(key)
            if decision.field not in _LEAD_FIELDS:
                continue

            value = getattr(self.details, decision.field)
            if decision.outcome == "discarded":
                if value is not None and not _is_requirement_item_discard(decision):
                    raise ValueError(f"discarded field {decision.field} still holds a value")
            elif value is None:
                raise ValueError(f"{decision.outcome} field {decision.field} holds no value")
            if decision.outcome == "normalized" and decision.result != as_json(value):
                raise ValueError(f"result of {decision.field} differs from the kept value")

        # Wrapping a single text value gives a one-item list. If that item is too long
        # it is dropped and the field is None, so a kept list cannot sit beside an
        # item discard.
        if any(decision.reason == "wrapped_single_requirement" for decision in self.decisions):
            if self.details.requirements is None or len(self.details.requirements) != 1:
                raise ValueError("a wrapped requirement must be kept as a single item")
            if any(_is_requirement_item_discard(decision) for decision in self.decisions):
                raise ValueError("a wrapped requirement cannot also have dropped items")
        return self

    @property
    def email_status(self) -> EmailStatus:
        if self.details.email is not None:
            return "valid"
        discarded = any(
            decision.field == "email" and decision.outcome == "discarded"
            for decision in self.decisions
        )
        return "invalid" if discarded else "missing"
