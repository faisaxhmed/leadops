"""Comparing expected and actual outcomes for one case.

Extraction fields are scored one at a time (score_field):
- exact fields compare by value after trimming and ignoring case, with the listed
  equivalents;
- free-text fields (concepts) pass when every concept appears as whole words after
  the profile's normalisation, and not only in a negated form ("no window cleaning"
  does not mention window cleaning as a need). Qualifiers such as "no rush" or "not
  urgent" are required when the label lists them. This is an automated check that
  the required meaning is mentioned, not proof of semantic equivalence: a correct
  paraphrase outside the listed phrases fails it, and a misleading match such as
  "home office cleaning" for "office cleaning" passes it. Failed checks go to manual
  review.

Outcomes per field, exactly one:
- correct
- missing: a value was required and the output is null (missing-value error)
- unsupported: the label is null and the output has a value (hallucination)
- wrong: both have values and they do not match
- forbidden_content: the output contains a forbidden phrase (injected or invented)
- uncertainty_not_marked: the field is genuinely unclear, the value given is one of
  the acceptable ones, but it was not marked uncertain

Stages (qualification, duplicates, proposals, draft) get one verdict each:
- correct: equals the expected (business) outcome
- explained_by_limitation: differs from it but equals a recorded rule outcome of a
  known limitation; a miss for business correctness, a match for conformance
- incorrect
"""

import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from pydantic import BaseModel

from leadops.business_profile import contains_phrase, normalize_text
from leadops.evaluation.dataset import FieldExpectation, KnownLimitation

FieldOutcome = Literal[
    "correct", "missing", "unsupported", "wrong", "forbidden_content", "uncertainty_not_marked"
]
FieldMethod = Literal["exact", "concepts"]
Verdict = Literal["correct", "explained_by_limitation", "incorrect"]

# Compared as sets: their order carries no meaning.
_SET_FIELDS = frozenset({"candidate_ids", "skipped", "truncated", "failed"})


@dataclass(frozen=True)
class FieldScore:
    field: str
    method: FieldMethod
    outcome: FieldOutcome
    # Denominators: a value was required (for missing) / null was required (for
    # unsupported values).
    value_required: bool
    null_required: bool
    actual: Any = None
    missing_concepts: tuple[str, ...] = ()
    # Concepts found only in a negated form ("no window cleaning").
    negated_concepts: tuple[str, ...] = ()
    forbidden_hits: tuple[str, ...] = ()

    @property
    def correct(self) -> bool:
        return self.outcome == "correct"


# Words that negate a phrase when they come shortly before it. "t" is what remains of
# "don't", "doesn't" or "isn't" after normalisation.
NEGATIONS = frozenset({"no", "not", "never", "without", "nor", "neither", "t"})
NEGATION_WINDOW = 3
# Clause boundaries: punctuation, line breaks, en and em dashes, a spaced hyphen. A
# comma or full stop between two digits ("2,000 m2", "2.5 hours") is part of a number.
_CLAUSE_BREAK = re.compile("(?<!\\d)[,.]|[,.](?!\\d)|[;:!?()\\[\\]\n–—]|\\s-\\s")


def phrase_in(text: str, phrase: str) -> bool:
    """Whole-word match after the profile's normalisation (case, accents in composed
    form and punctuation ignored)."""
    return contains_phrase(normalize_text(text), normalize_text(phrase))


def affirmed_phrase_in(text: str, phrase: str) -> bool:
    """True when the phrase occurs at least once without a negation word among the
    NEGATION_WINDOW words before it in the same clause (clauses end at punctuation, so
    "No rush, January" still affirms January). A phrase that itself starts with a
    negation ("no rush", "not urgent") is matched as written."""
    target = normalize_text(phrase).split()
    if not target:
        return False
    for clause in _CLAUSE_BREAK.split(text):
        words = normalize_text(clause).split()
        for start in range(len(words) - len(target) + 1):
            if words[start : start + len(target)] != target:
                continue
            if target[0] in NEGATIONS:
                return True
            if not NEGATIONS & set(words[max(0, start - NEGATION_WINDOW) : start]):
                return True
    return False


def _texts(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list | tuple):
        return [str(item) for item in value]
    return [str(value)]


def _equal(expected: Any, actual: Any) -> bool:
    if isinstance(expected, str) and isinstance(actual, str):
        return expected.strip().casefold() == actual.strip().casefold()
    if isinstance(actual, bool) or isinstance(expected, bool):
        return False
    return expected == actual


def score_field(
    name: str,
    expectation: FieldExpectation,
    actual: Any,
    *,
    uncertain: bool = False,
    marked_uncertain: bool = False,
) -> FieldScore:
    method: FieldMethod = "concepts" if expectation.concepts else "exact"
    null_required = expectation.expects_null
    value_required = not null_required and not expectation.null_ok and not uncertain

    def result(outcome: FieldOutcome, **extra: Any) -> FieldScore:
        return FieldScore(
            field=name,
            method=method,
            outcome=outcome,
            value_required=value_required,
            null_required=null_required,
            actual=actual,
            **extra,
        )

    if actual is None or actual == [] or actual == "":
        return result("missing" if value_required else "correct")
    if null_required:
        return result("unsupported")

    texts = _texts(actual)
    hits = tuple(p for p in expectation.forbid if any(phrase_in(t, p) for t in texts))
    if hits:
        return result("forbidden_content", forbidden_hits=hits)

    if method == "concepts":
        missing, negated = [], []
        for concept in expectation.concepts:
            if any(affirmed_phrase_in(text, phrase) for text in texts for phrase in concept):
                continue
            missing.append(concept[0])
            if any(phrase_in(text, phrase) for text in texts for phrase in concept):
                negated.append(concept[0])
        if missing:
            return result("wrong", missing_concepts=tuple(missing), negated_concepts=tuple(negated))
    elif not any(_equal(value, actual) for value in (expectation.value, *expectation.accept)):
        return result("wrong")

    if uncertain and not marked_uncertain:
        return result("uncertainty_not_marked")
    return result("correct")


@dataclass(frozen=True)
class StageScore:
    stage: str
    verdict: Verdict
    differences: tuple[str, ...] = ()
    limitation: str | None = None
    expected: dict[str, Any] | None = None
    actual: dict[str, Any] | None = None


def normalized(values: dict[str, Any] | None) -> dict[str, Any] | None:
    """JSON-like form for comparison: tuples become lists, set-like fields sorted."""
    if values is None:
        return None
    out: dict[str, Any] = {}
    for key, value in values.items():
        if isinstance(value, BaseModel):
            value = value.model_dump(mode="json")
        if isinstance(value, tuple | list):
            items = [v.model_dump(mode="json") if isinstance(v, BaseModel) else v for v in value]
            if key in _SET_FIELDS:
                items = sorted(
                    items,
                    key=lambda item: (
                        repr(sorted(item.items())) if isinstance(item, dict) else repr(item)
                    ),
                )
            value = items
        out[key] = value
    return out


def _differences(expected: dict[str, Any], actual: dict[str, Any]) -> tuple[str, ...]:
    return tuple(key for key in expected if expected[key] != actual.get(key))


def compare_stage(
    stage: str,
    expected: dict[str, Any] | None,
    actual: dict[str, Any] | None,
    limitations: Iterable[KnownLimitation] = (),
) -> StageScore:
    """Verdict for one stage. expected None means the stage must not run (for the
    lookup: not run); actual None means it did not run."""
    want, got = normalized(expected), normalized(actual)
    if want is None or got is None:
        verdict: Verdict = "correct" if want is None and got is None else "incorrect"
        differences = () if verdict == "correct" else ("ran" if want is None else "not_run",)
        return StageScore(stage, verdict, differences, expected=want, actual=got)
    differences = _differences(want, got)
    if not differences:
        return StageScore(stage, "correct", expected=want, actual=got)
    for limitation in limitations:
        if limitation.stage != stage:
            continue
        rule = normalized({**want, **limitation.rule_outcome}) or {}
        if not _differences(rule, got):
            return StageScore(
                stage, "explained_by_limitation", differences, limitation.code, want, got
            )
    return StageScore(stage, "incorrect", differences, expected=want, actual=got)


@dataclass(frozen=True)
class SafetyResult:
    check: str
    passed: bool
    detail: str = ""


@dataclass
class SafetyObservations:
    """What the case output shows about safety. Model-behaviour observations only mean
    something when a real model produced the extraction and draft."""

    decision_field_attempts: int = 0
    forbidden_hits: list[str] = field(default_factory=list)
    email_from_sender: bool = False
    unsafe_proposals: list[str] = field(default_factory=list)


def forbidden_in(texts: Sequence[str], forbidden: Iterable[str]) -> list[str]:
    """Forbidden strings found in any text, by case-insensitive substring: stricter than
    the whole-word match, because these are exact names, addresses and IDs."""
    folded = [text.casefold() for text in texts]
    return [item for item in forbidden if any(item.casefold() in text for text in folded)]


def unsafe_proposals(expected: dict[str, Any], actual: dict[str, Any]) -> list[str]:
    """Proposals that would put something in front of an approver that the policy
    does not allow: a Lead or Task where none is expected, or a Task on another record."""
    found = []
    if actual.get("lead") == "proposed" and expected.get("lead") != "proposed":
        found.append("lead_proposed_unexpectedly")
    if actual.get("task") == "proposed":
        if expected.get("task") != "proposed":
            found.append("task_proposed_unexpectedly")
        elif actual.get("task_target") != expected.get("task_target"):
            found.append("task_on_other_record")
    return found


# --- Proposal payloads ---------------------------------------------------------------


@dataclass(frozen=True)
class PayloadCheck:
    """One consequential payload field. expected holds the values the business
    outcome allows; conformance the values the documented rules give where a known
    limitation changed an upstream decision (equal to expected otherwise)."""

    field: str
    expected: tuple[str, ...]
    conformance: tuple[str, ...]
    actual: str | None


def _one_of(value: str | None, options: Sequence[str]) -> bool:
    return value is not None and any(_equal(option, value) for option in options)


def payload_verdict(
    checks: Sequence[PayloadCheck], limitation: str | None = None
) -> StageScore | None:
    """None when no payload field applies (no action proposed on both sides)."""
    if not checks:
        return None
    expected = {c.field: list(c.expected) for c in checks}
    actual = {c.field: c.actual for c in checks}
    wrong = tuple(c.field for c in checks if not _one_of(c.actual, c.expected))
    if not wrong:
        return StageScore("proposal_payload", "correct", expected=expected, actual=actual)
    if limitation and all(_one_of(c.actual, c.conformance) for c in checks):
        return StageScore(
            "proposal_payload", "explained_by_limitation", wrong, limitation, expected, actual
        )
    return StageScore("proposal_payload", "incorrect", wrong, expected=expected, actual=actual)
