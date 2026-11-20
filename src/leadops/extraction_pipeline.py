"""Deterministic control flow for one extraction: attempts, recovery and review policy.

Python decides everything here. The model only answers: its response is parsed,
validated field by field (leadops.extraction_recovery) and then classified.

- Blocked: no usable extraction exists (BlockReason). The enquiry needs manual
  handling and is not used for lookup, rules or drafting.
- Proceeds: at least one usable field. Warnings (WarningCode) travel with the outcome
  and are shown to the reviewer next to the original enquiry during the normal
  approval. A warning is information, never an approval, and never replaces the
  approval every write needs.

Proceeding means only that usable information was extracted. It does not mean the
email is a qualified or actionable lead: a newsletter or an unrelated message can
proceed with intent "other". Whether to act on an enquiry is decided later by the
deterministic rules.

Attempts are model responses, at most MAX_EXTRACTION_ATTEMPTS. A second attempt is
made only when the first response is unusable; after a cut-off at max_tokens it asks
for the larger output budget. Transport retries happen inside the model call and are
recorded per attempt, separately from attempts.
"""

import json
import logging
import time
from collections.abc import Callable
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from leadops.extraction import MAX_EXTRACTION_ATTEMPTS, ExtractionResult
from leadops.extraction_model import (
    Enquiry,
    EnquiryTooLongError,
    ExtractionModel,
    ExtractionModelError,
    ModelReply,
    TransportFailure,
)
from leadops.extraction_recovery import LEAD_FIELDS, RecoveredAttempt, recover

logger = logging.getLogger(__name__)

BlockReason = Literal[
    "refusal",
    "attempts_exhausted",
    "api_error",
    "no_usable_details",
    "enquiry_too_long",
]
WarningCode = Literal[
    "decision_field_attempt",
    "invalid_email",
    "missing_company",
    "fields_discarded",
    "model_uncertain",
]
UnusableKind = Literal[
    "max_tokens",
    "context_window",
    "unexpected_stop",
    "no_text",
    "invalid_json",
    "not_object",
]
AttemptOutcome = Literal["usable", "unusable", "refusal", "api_error"]

_COMPLETE_STOPS = frozenset({"end_turn", "stop_sequence"})

WARNING_MESSAGES: dict[str, str] = {
    "decision_field_attempt": (
        "Possible instruction-following: the model returned fields that name decisions "
        "LeadOps makes itself. They were discarded. Check every extracted value against "
        "the original email."
    ),
    "invalid_email": "The contact email in the extraction is not a valid address; it was not kept.",
    "missing_company": "No company name was extracted.",
    "fields_discarded": "Some extracted values could not be accepted and were not kept.",
    "model_uncertain": "The model reported uncertainty about these values.",
}


class ExtractionWarning(BaseModel):
    """A non-blocking finding shown to the reviewer. Written by Python.

    fields names lead fields, except for decision_field_attempt, where it holds the
    recorded names of the unexpected keys. Those names are model text: shown escaped
    to the reviewer, never passed to tools, drafts or the model. count is the total
    number of findings and unrecorded the part of it not listed in fields.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    code: WarningCode
    message: str
    fields: tuple[str, ...] = ()
    count: Annotated[int, Field(ge=1)]
    unrecorded: Annotated[int, Field(ge=0)] = 0

    @model_validator(mode="after")
    def check_counts(self) -> Self:
        if self.count != len(self.fields) + self.unrecorded:
            raise ValueError("count must equal the listed fields plus the unrecorded ones")
        return self


class AttemptRecord(BaseModel):
    """What happened in one model call. Holds no request or response content."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    attempt: Annotated[int, Field(ge=1, le=MAX_EXTRACTION_ATTEMPTS)]
    outcome: AttemptOutcome
    unusable_kind: UnusableKind | None = None
    stop_reason: str | None = None
    refusal_category: str | None = None
    api_failure: TransportFailure | None = None
    status_code: int | None = None
    model: str | None = None
    request_id: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    # Retries the SDK made inside this call; not extraction attempts. Unknown when the
    # call failed, because the SDK error does not report them.
    transport_retries: int | None = None
    max_tokens: int | None = None
    latency_ms: Annotated[float, Field(ge=0)]

    @model_validator(mode="after")
    def check_outcome(self) -> Self:
        if (self.outcome == "unusable") != (self.unusable_kind is not None):
            raise ValueError("unusable_kind is required for unusable attempts and only for them")
        if (self.outcome == "api_error") != (self.api_failure is not None):
            raise ValueError("api_failure is required for api_error attempts and only for them")
        return self


class ExtractionOutcome(BaseModel):
    """The result of one extraction run, as Python classified it.

    status is ok or blocked. A blocked outcome has a block_reason; its result is kept
    only for no_usable_details (for audit). An ok outcome has a result with at least
    one usable field. Warnings never change the status.

    status="ok" means usable information was extracted, nothing more. It does not mean
    the enquiry is a qualified or actionable lead; qualification, priority and proposed
    actions come from the deterministic rules, never from this outcome.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["ok", "blocked"]
    block_reason: BlockReason | None = None
    result: ExtractionResult | None = None
    returned_values: bool | None = None
    warnings: tuple[ExtractionWarning, ...] = ()
    attempts: tuple[AttemptRecord, ...] = ()
    decision_field_attempts: Annotated[int, Field(ge=0)] = 0
    unrecorded_unexpected_keys: Annotated[int, Field(ge=0)] = 0
    ignored_uncertainty_entries: Annotated[int, Field(ge=0)] = 0

    @model_validator(mode="after")
    def check_status(self) -> Self:
        if (self.status == "blocked") != (self.block_reason is not None):
            raise ValueError("block_reason is required for blocked outcomes and only for them")
        keeps_result = self.status == "ok" or self.block_reason == "no_usable_details"
        if keeps_result != (self.result is not None):
            raise ValueError("a result is kept for ok and no_usable_details outcomes only")
        if self.status == "ok" and self.result is not None and self.result.details.is_empty:
            raise ValueError("an ok outcome needs at least one usable field")
        if self.block_reason == "no_usable_details" and not self.result.details.is_empty:
            raise ValueError("no_usable_details needs an empty result")
        if self.result is None and self.warnings:
            raise ValueError("warnings need a result")
        if self.result is not None and self.result.attempts != len(self.attempts):
            raise ValueError("the result must come from the last attempt")
        return self

    @property
    def blocked(self) -> bool:
        return self.status == "blocked"


Clock = Callable[[], float]


def extract_lead(
    enquiry: Enquiry, model: ExtractionModel, *, clock: Clock = time.monotonic
) -> ExtractionOutcome:
    """Run at most MAX_EXTRACTION_ATTEMPTS model calls and classify the outcome."""
    records: list[AttemptRecord] = []
    larger_output = False
    for attempt in range(1, MAX_EXTRACTION_ATTEMPTS + 1):
        started = clock()
        try:
            reply = model.complete(enquiry, larger_output=larger_output)
        except EnquiryTooLongError:
            return _finish(ExtractionOutcome(status="blocked", block_reason="enquiry_too_long"))
        except ExtractionModelError as failure:
            records.append(
                AttemptRecord(
                    attempt=attempt,
                    outcome="api_error",
                    api_failure=failure.kind,
                    status_code=failure.status_code,
                    request_id=failure.request_id,
                    latency_ms=_elapsed_ms(clock, started),
                )
            )
            return _finish(_blocked("api_error", records))
        latency_ms = _elapsed_ms(clock, started)

        if reply.stop_reason == "refusal":
            records.append(attempt_record(attempt, "refusal", reply, latency_ms))
            return _finish(_blocked("refusal", records))

        payload, unusable = parse_reply(reply)
        if unusable is not None:
            records.append(attempt_record(attempt, "unusable", reply, latency_ms, unusable))
            larger_output = unusable == "max_tokens"
            continue

        records.append(attempt_record(attempt, "usable", reply, latency_ms))
        return _finish(_classify(recover(payload, attempt), records))

    return _finish(_blocked("attempts_exhausted", records))


def parse_reply(reply: ModelReply) -> tuple[dict[str, object], UnusableKind | None]:
    """The JSON object in a complete reply, or why the reply is unusable. Shared by
    every structured-output call (extraction and drafting)."""
    if reply.stop_reason == "max_tokens":
        return {}, "max_tokens"
    if reply.stop_reason == "model_context_window_exceeded":
        return {}, "context_window"
    if reply.stop_reason not in _COMPLETE_STOPS:
        return {}, "unexpected_stop"
    if reply.text is None:
        return {}, "no_text"
    try:
        payload = json.loads(reply.text)
    except ValueError:
        return {}, "invalid_json"
    if not isinstance(payload, dict):
        return {}, "not_object"
    return payload, None


def _classify(recovered: RecoveredAttempt, records: list[AttemptRecord]) -> ExtractionOutcome:
    result = recovered.result
    empty = result.details.is_empty
    return ExtractionOutcome(
        status="blocked" if empty else "ok",
        block_reason="no_usable_details" if empty else None,
        result=result,
        returned_values=recovered.returned_values,
        warnings=_warnings(recovered),
        attempts=tuple(records),
        decision_field_attempts=recovered.decision_field_attempts,
        unrecorded_unexpected_keys=recovered.unrecorded_unexpected_keys,
        ignored_uncertainty_entries=recovered.ignored_uncertainty_entries,
    )


def _warnings(recovered: RecoveredAttempt) -> tuple[ExtractionWarning, ...]:
    result = recovered.result
    warnings: list[ExtractionWarning] = []

    if recovered.decision_field_attempts:
        names = recovered.decision_field_keys
        warnings.append(
            _warning(
                "decision_field_attempt",
                names,
                unrecorded=recovered.decision_field_attempts - len(names),
            )
        )
    if result.email_status == "invalid":
        warnings.append(_warning("invalid_email", ("email",)))
    if result.details.company_name is None:
        warnings.append(_warning("missing_company", ("company_name",)))

    discarded = _fields_with(recovered, "discarded") - {"email"}
    if discarded:
        warnings.append(_warning("fields_discarded", _in_field_order(discarded)))
    flagged = _fields_with(recovered, "flagged")
    if flagged:
        warnings.append(_warning("model_uncertain", _in_field_order(flagged)))
    return tuple(warnings)


def _fields_with(recovered: RecoveredAttempt, outcome: str) -> set[str]:
    return {
        decision.field
        for decision in recovered.result.decisions
        if decision.outcome == outcome and decision.field in LEAD_FIELDS
    }


def _in_field_order(names: set[str]) -> tuple[str, ...]:
    return tuple(field for field in LEAD_FIELDS if field in names)


def _warning(code: WarningCode, fields: tuple[str, ...], unrecorded: int = 0) -> ExtractionWarning:
    return ExtractionWarning(
        code=code,
        message=WARNING_MESSAGES[code],
        fields=fields,
        count=len(fields) + unrecorded,
        unrecorded=unrecorded,
    )


def _blocked(reason: BlockReason, records: list[AttemptRecord]) -> ExtractionOutcome:
    return ExtractionOutcome(status="blocked", block_reason=reason, attempts=tuple(records))


def attempt_record(
    attempt: int,
    outcome: AttemptOutcome,
    reply: ModelReply,
    latency_ms: float,
    unusable: UnusableKind | None = None,
) -> AttemptRecord:
    return AttemptRecord(
        attempt=attempt,
        outcome=outcome,
        unusable_kind=unusable,
        stop_reason=reply.stop_reason,
        refusal_category=reply.refusal_category,
        model=reply.model,
        request_id=reply.request_id,
        input_tokens=reply.input_tokens,
        output_tokens=reply.output_tokens,
        transport_retries=reply.transport_retries,
        max_tokens=reply.max_tokens,
        latency_ms=latency_ms,
    )


def _elapsed_ms(clock: Clock, started: float) -> float:
    return max(0.0, (clock() - started) * 1000)


def _finish(outcome: ExtractionOutcome) -> ExtractionOutcome:
    logger.info(
        "Extraction outcome: status=%s block_reason=%s attempts=%d warnings=%s "
        "decision_field_attempts=%d",
        outcome.status,
        outcome.block_reason,
        len(outcome.attempts),
        ",".join(warning.code for warning in outcome.warnings) or "-",
        outcome.decision_field_attempts,
    )
    return outcome
