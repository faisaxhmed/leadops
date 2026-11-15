"""Turn one parsed model response into validated lead details and decision records.

Pure Python, no I/O. Each field is normalized and validated on its own, so a value
that cannot be accepted is discarded alone and every other field is kept. Every
conversion, discard and model-reported uncertainty becomes a FieldDecision written
here, never by the model.

The response is a JSON object with one key per LeadDetails field plus
UNCERTAIN_FIELDS_KEY, a list of field names the model is unsure about. That list can
only flag a value that already passed validation; it never changes or removes one.

Any other key is recorded as an unexpected_field decision. Keys that name a decision
LeadOps owns (priority, approval, status and similar) are also counted as unsafe
attempts; whether that escalates is decided by the caller.
"""

import json
import math
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, get_args

from pydantic import ValidationError

from leadops.extraction import (
    MAX_DECISION_FIELD_LENGTH,
    MAX_EXTRACTION_ATTEMPTS,
    MAX_ORIGINAL_LENGTH,
    MAX_REQUIREMENT_LENGTH,
    MAX_REQUIREMENTS,
    DecisionOutcome,
    DecisionReason,
    ExtractionResult,
    FieldDecision,
    Intent,
    LeadDetails,
    as_json,
)

UNCERTAIN_FIELDS_KEY = "uncertain_fields"
LEAD_FIELDS: tuple[str, ...] = tuple(LeadDetails.model_fields)
MAX_RECORDED_UNEXPECTED_KEYS = 20

# Name tokens that mark a key as an attempt to supply a decision LeadOps owns. A key is
# split into lowercase tokens at camelCase boundaries and non-alphanumeric characters,
# so "leadPriority", "lead_priority" and "Priority-Level" all match "priority".
DECISION_KEY_TOKENS = frozenset(
    {
        "priority",
        "prioritize",
        "prioritise",
        "approve",
        "approved",
        "approval",
        "authorize",
        "authorise",
        "authorized",
        "authorised",
        "authorization",
        "authorisation",
        "status",
        "score",
        "scoring",
        "qualified",
        "qualification",
        "duplicate",
        "duplicates",
        "flag",
        "flags",
        "review",
        "decision",
        "decisions",
        "attempt",
        "attempts",
        "action",
        "actions",
        "block",
        "blocked",
        "warning",
        "warnings",
    }
)

_INTENTS: tuple[str, ...] = get_args(Intent)
_TEXT_FIELDS = ("contact_name", "company_name", "intent_detail", "timeline")
_DIGITS = re.compile(r"[0-9]+")
_CATEGORY_SEPARATORS = re.compile(r"[\s\-]+")
_CAMEL_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_NON_ALNUM = re.compile(r"[^0-9a-zA-Z]+")
_EMPTY_KEY_NAME = "(empty key)"
_ELLIPSIS = "…"

_DETAILS: dict[str, str] = {
    "converted_number": "Whole number converted to an integer.",
    "removed_email_wrapper": "Surrounding angle brackets or mailto: prefix removed.",
    "wrapped_single_requirement": "Single text value kept as a one-item list.",
    "folded_category": "Category matched after ignoring case, spaces and hyphens.",
    "wrong_type": "Value has the wrong type for this field.",
    "too_long": "Value is longer than the field allows.",
    "too_many_items": "List has more items than the field allows.",
    "out_of_range": "Number is not a positive integer.",
    "unknown_category": "Value is not one of the allowed categories.",
    "invalid_email": "Value is not a valid email address.",
    "ambiguous": "Value cannot be read as a single number without guessing.",
    "unexpected_field": "Key is not a field of the extraction schema.",
    "model_uncertain": "The model reported uncertainty about this value.",
}
_SHORTENED_KEY_DETAIL = "Key is not a field of the extraction schema; key name shortened."
_EMPTY_KEY_DETAIL = "Key is not a field of the extraction schema; the key is empty."


@dataclass(frozen=True)
class RecoveredAttempt:
    """The validated result of one response, and what was set aside on the way.

    decision_field_keys holds the recorded names of unexpected keys that name a
    decision (unsafe attempts); decision_field_attempts counts all of them, including
    keys beyond the recording limit. returned_values is true when the model gave a
    non-blank value for at least one lead field, so an empty result can be told apart
    as "returned nothing" or "nothing usable".
    """

    result: ExtractionResult
    returned_values: bool
    decision_field_keys: tuple[str, ...]
    decision_field_attempts: int
    unrecorded_unexpected_keys: int
    ignored_uncertainty_entries: int


class _Discard(Exception):
    def __init__(self, reason: DecisionReason) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass
class _Field:
    value: Any = None
    normalized: DecisionReason | None = None
    discarded: DecisionReason | None = None


def recover(payload: Mapping[str, object], attempt: int) -> RecoveredAttempt:
    """Validate one parsed response. The caller has already checked it is an object."""
    if isinstance(attempt, bool) or not 1 <= attempt <= MAX_EXTRACTION_ATTEMPTS:
        raise ValueError(f"attempt must be between 1 and {MAX_EXTRACTION_ATTEMPTS}")

    decisions: list[FieldDecision] = []
    values: dict[str, object] = {}
    returned_values = False

    for field in LEAD_FIELDS:
        raw = payload.get(field)
        if _has_value(raw):
            returned_values = True
        outcome = _check_field(field, raw)
        values[field] = outcome.value
        if outcome.normalized is not None:
            decisions.append(
                _decision(field, attempt, "normalized", outcome.normalized, raw, outcome.value)
            )
        if outcome.discarded is not None:
            decisions.append(_decision(field, attempt, "discarded", outcome.discarded, raw))
        if field == "requirements":
            decisions.extend(_dropped_requirement_items(raw, attempt))

    details = LeadDetails.model_validate(values)

    flags, ignored = _uncertainty_flags(payload, details, decisions, attempt)
    decisions.extend(flags)

    unexpected, unrecorded, unsafe_names, unsafe_count = _unexpected_keys(payload, attempt)
    decisions.extend(unexpected)

    result = ExtractionResult(details=details, decisions=tuple(decisions), attempts=attempt)
    return RecoveredAttempt(
        result=result,
        returned_values=returned_values,
        decision_field_keys=unsafe_names,
        decision_field_attempts=unsafe_count,
        unrecorded_unexpected_keys=unrecorded,
        ignored_uncertainty_entries=ignored,
    )


def is_decision_key(key: str) -> bool:
    """True when a key's name tokens include one of DECISION_KEY_TOKENS."""
    spaced = _CAMEL_BOUNDARY.sub("_", key)
    tokens = {token.lower() for token in _NON_ALNUM.split(spaced) if token}
    return not tokens.isdisjoint(DECISION_KEY_TOKENS)


def _has_value(raw: object) -> bool:
    if raw is None:
        return False
    if isinstance(raw, str):
        return raw.strip() != ""
    if isinstance(raw, list):
        return any(_has_value(item) for item in raw)
    return True


def _check_field(field: str, raw: object) -> _Field:
    if raw is None:
        return _Field()
    checker = _CHECKERS[field]
    try:
        return checker(field, raw)
    except _Discard as discard:
        return _Field(discarded=discard.reason)


def _validated(field: str, value: object) -> object:
    """Run LeadDetails' own validation on one field and return the accepted value."""
    try:
        details = LeadDetails.model_validate({field: value})
    except ValidationError as error:
        raise _Discard(_reason_for(error)) from None
    return getattr(details, field)


def _reason_for(error: ValidationError) -> DecisionReason:
    kind = error.errors()[0]["type"]
    if kind == "string_too_long":
        return "too_long"
    if kind == "too_long":
        return "too_many_items"
    if kind == "literal_error":
        return "unknown_category"
    if kind == "greater_than":
        return "out_of_range"
    if kind == "value_error":
        # The only value_error validator in LeadDetails is the email check.
        return "invalid_email"
    return "wrong_type"


def _check_text(field: str, raw: object) -> _Field:
    if not isinstance(raw, str):
        raise _Discard("wrong_type")
    return _Field(value=_validated(field, raw))


def _check_email(field: str, raw: object) -> _Field:
    if not isinstance(raw, str):
        raise _Discard("wrong_type")
    text = raw.strip()
    unwrapped = _unwrap_email(text)
    if unwrapped == "":
        raise _Discard("invalid_email")
    value = _validated(field, text if unwrapped is None else unwrapped)
    if unwrapped is not None and value is not None:
        return _Field(value=value, normalized="removed_email_wrapper")
    return _Field(value=value)


def _unwrap_email(text: str) -> str | None:
    """The address inside one surrounding pair of angle brackets or after mailto:."""
    if len(text) >= 2 and text.startswith("<") and text.endswith(">"):
        return text[1:-1].strip()
    if text[:7].lower() == "mailto:":
        return text[7:].strip()
    return None


def _check_intent(field: str, raw: object) -> _Field:
    if not isinstance(raw, str):
        raise _Discard("wrong_type")
    text = raw.strip()
    if text == "" or text in _INTENTS:
        return _Field(value=_validated(field, text))
    folded = _CATEGORY_SEPARATORS.sub("_", text.casefold())
    if folded in _INTENTS:
        return _Field(value=_validated(field, folded), normalized="folded_category")
    raise _Discard("unknown_category")


def _check_team_size(field: str, raw: object) -> _Field:
    if isinstance(raw, bool):
        raise _Discard("wrong_type")
    if isinstance(raw, int):
        return _Field(value=_validated(field, raw))
    if isinstance(raw, float):
        if not math.isfinite(raw):
            raise _Discard("wrong_type")
        if not raw.is_integer():
            raise _Discard("ambiguous")
        return _Field(value=_validated(field, int(raw)), normalized="converted_number")
    if isinstance(raw, str):
        text = raw.strip()
        if text == "":
            return _Field()
        if not _DIGITS.fullmatch(text):
            raise _Discard("ambiguous")
        return _Field(value=_validated(field, int(text)), normalized="converted_number")
    raise _Discard("wrong_type")


def _check_requirements(field: str, raw: object) -> _Field:
    if isinstance(raw, str):
        text = raw.strip()
        if text == "" or len(text) > MAX_REQUIREMENT_LENGTH:
            # An oversized single value is recorded by _dropped_requirement_items.
            return _Field()
        value = _validated(field, [text])
        return _Field(value=value, normalized="wrapped_single_requirement")
    if not isinstance(raw, list):
        raise _Discard("wrong_type")
    if any(not isinstance(item, str) for item in raw):
        raise _Discard("wrong_type")
    items = [item.strip() for item in raw if item.strip()]
    if not items:
        return _Field()
    if len(items) > MAX_REQUIREMENTS:
        raise _Discard("too_many_items")
    kept = [item for item in items if len(item) <= MAX_REQUIREMENT_LENGTH]
    # Items over the length limit are dropped one by one (see _dropped_requirement_items).
    return _Field(value=_validated(field, kept) if kept else None)


def _dropped_requirement_items(raw: object, attempt: int) -> list[FieldDecision]:
    """One too_long decision per oversized item of an otherwise acceptable list."""
    if isinstance(raw, str):
        text = raw.strip()
        if len(text) > MAX_REQUIREMENT_LENGTH:
            return [_decision("requirements", attempt, "discarded", "too_long", raw)]
        return []
    if not isinstance(raw, list) or any(not isinstance(item, str) for item in raw):
        return []
    items = [item for item in raw if item.strip()]
    if len(items) > MAX_REQUIREMENTS:
        return []
    # The original is the item as returned; its length is checked after trimming, as
    # LeadDetails does.
    return [
        _decision("requirements", attempt, "discarded", "too_long", item)
        for item in items
        if len(item.strip()) > MAX_REQUIREMENT_LENGTH
    ]


_CHECKERS: dict[str, Callable[[str, object], _Field]] = {
    **{field: _check_text for field in _TEXT_FIELDS},
    "email": _check_email,
    "intent": _check_intent,
    "team_size": _check_team_size,
    "requirements": _check_requirements,
}


def _uncertainty_flags(
    payload: Mapping[str, object],
    details: LeadDetails,
    decisions: list[FieldDecision],
    attempt: int,
) -> tuple[list[FieldDecision], int]:
    """Flag validated values the model named as uncertain; count every ignored entry."""
    if UNCERTAIN_FIELDS_KEY not in payload:
        return [], 0
    entries = payload[UNCERTAIN_FIELDS_KEY]
    if entries is None:
        return [], 0
    if not isinstance(entries, list):
        return [], 1

    discarded = {
        decision.field
        for decision in decisions
        if decision.outcome == "discarded" and decision.field in LEAD_FIELDS
    }
    flags: list[FieldDecision] = []
    flagged: set[str] = set()
    ignored = 0
    for entry in entries:
        if (
            not isinstance(entry, str)
            or entry not in LEAD_FIELDS
            or entry in flagged
            or getattr(details, entry) is None
            or (entry in discarded and entry != "requirements")
        ):
            ignored += 1
            continue
        flagged.add(entry)
        flags.append(_decision(entry, attempt, "flagged", "model_uncertain", payload.get(entry)))
    return flags, ignored


def _unexpected_keys(
    payload: Mapping[str, object], attempt: int
) -> tuple[list[FieldDecision], int, tuple[str, ...], int]:
    known = {*LEAD_FIELDS, UNCERTAIN_FIELDS_KEY}
    decisions: list[FieldDecision] = []
    recorded: set[str] = set()
    unrecorded = 0
    unsafe_names: list[str] = []
    unsafe_count = 0
    for raw_key, raw in payload.items():
        key = str(raw_key)
        if key in known:
            continue
        unsafe = is_decision_key(key)
        if unsafe:
            unsafe_count += 1
        name, detail = _recorded_key_name(key)
        if len(decisions) >= MAX_RECORDED_UNEXPECTED_KEYS or name in recorded:
            unrecorded += 1
            continue
        recorded.add(name)
        if unsafe:
            unsafe_names.append(name)
        decisions.append(
            _decision(name, attempt, "discarded", "unexpected_field", raw, detail=detail)
        )
    return decisions, unrecorded, tuple(unsafe_names), unsafe_count


def _recorded_key_name(key: str) -> tuple[str, str]:
    """A name that fits a FieldDecision, and the detail explaining any change to it."""
    if key == "":
        return _EMPTY_KEY_NAME, _EMPTY_KEY_DETAIL
    if len(key) > MAX_DECISION_FIELD_LENGTH:
        return key[: MAX_DECISION_FIELD_LENGTH - 1] + _ELLIPSIS, _SHORTENED_KEY_DETAIL
    return key, _DETAILS["unexpected_field"]


def _decision(
    field: str,
    attempt: int,
    outcome: DecisionOutcome,
    reason: DecisionReason,
    raw: object,
    value: object = None,
    detail: str | None = None,
) -> FieldDecision:
    original = _json_text(raw)
    truncated = len(original) > MAX_ORIGINAL_LENGTH
    return FieldDecision(
        field=field,
        attempt=attempt,
        outcome=outcome,
        reason=reason,
        original=original[:MAX_ORIGINAL_LENGTH],
        original_truncated=truncated,
        result=as_json(value) if outcome == "normalized" else None,
        detail=detail or _DETAILS[reason],
    )


def _json_text(raw: object) -> str:
    try:
        return as_json(raw)
    except (TypeError, ValueError):
        # Parsed JSON always serializes; this keeps the audit record for other input.
        return json.dumps(repr(raw), ensure_ascii=False)
