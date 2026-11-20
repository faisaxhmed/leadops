"""Deterministic follow-up recommendations for one processed enquiry.

recommend() reads the outcomes the pipeline already produced (extraction,
qualification, duplicate assessment, drafting) and returns what a person should look
at next. It makes no model call and reads no email.

A recommendation is advice for the reviewer, never an action: nothing here writes to
the CRM, creates or schedules a task, creates a draft or sends anything. A
recommendation does not approve anything either; every write still needs human
approval of its exact payload and a fresh duplicate check before it runs. An exact CRM
match is cited as evidence only, never as permission to update that record. No
deadline or customer commitment is produced: urgency is a label derived from the
lead's priority.

Rules, in this order (each action appears at most once):
1. Blocked extraction: handle_manually only.
2. not_a_lead: route_to_support for support requests, otherwise no_lead_action. Nothing
   else.
3. manual_review: manual_review, plus a duplicate recommendation (rule 4b).
4. qualified and needs_clarification:
   a. review_high_priority when the priority is high;
   b. investigate_duplicate for an ambiguous or possible match; retry_crm_lookup for a
      failed search, a truncated search or a lookup that did not run (each can succeed
      when repeated or narrowed); collect_crm_identifiers when nothing could be searched
      (no usable email, sender or company), because repeating that search cannot help;
   c. request_missing_information for needs_clarification, listing what is missing;
   d. only when a reply is appropriate (qualified, or needs_clarification with a
      contact): review_draft for a draft that passed its checks, write_reply_manually
      for a blocked draft or when drafting did not run. An enquiry that was never
      eligible for a draft (no contact, manual review, not a lead) gets no draft
      recommendation, and passing a draft for it is an error;
   e. consider_followup_task for qualified enquiries whose duplicate status is
      exact_match or no_match, never while a duplicate question is open.

Evidence holds codes, statuses, field names and record IDs only, never customer text.
"""

from typing import Literal, Self, get_args

from pydantic import BaseModel, ConfigDict, Field, model_validator

from leadops.drafting import DraftOutcome, DraftSkip
from leadops.duplicates import DuplicateAssessment
from leadops.extraction_pipeline import ExtractionOutcome
from leadops.qualification import QualificationResult

Action = Literal[
    "handle_manually",
    "manual_review",
    "route_to_support",
    "no_lead_action",
    "review_high_priority",
    "investigate_duplicate",
    "retry_crm_lookup",
    "collect_crm_identifiers",
    "request_missing_information",
    "write_reply_manually",
    "review_draft",
    "consider_followup_task",
]
Urgency = Literal["high", "normal", "low"]
EvidenceSource = Literal["extraction", "qualification", "duplicates", "drafting"]

ACTION_ORDER: tuple[Action, ...] = get_args(Action)
# Each action stands alone: nothing else may be recommended with it.
_EXCLUSIVE = frozenset({"handle_manually", "route_to_support", "no_lead_action"})
_LEAD_ONLY = frozenset(
    {
        "review_high_priority",
        "request_missing_information",
        "write_reply_manually",
        "review_draft",
        "consider_followup_task",
    }
)
_URGENCY_FOR_PRIORITY: dict[str | None, Urgency] = {
    "high": "high",
    "medium": "normal",
    "low": "low",
    None: "normal",
}
_UNRESOLVED_DUPLICATES = frozenset({"ambiguous", "possible_match"})
# Reasons for which repeating or narrowing the lookup can help.
_RETRYABLE_REASONS = frozenset({"search_failed", "search_truncated"})
_CLEAR_DUPLICATES = frozenset({"exact_match", "no_match"})
# At most one of these: they describe one duplicate assessment.
_DUPLICATE_ACTIONS = frozenset(
    {"investigate_duplicate", "retry_crm_lookup", "collect_crm_identifiers"}
)
# Which DraftSkip reason fits an enquiry that is not eligible for a draft.
_SKIP_FOR = {"not_a_lead": "not_a_lead", "manual_review": "manual_review"}


class Evidence(BaseModel):
    """One fact a recommendation rests on: where it comes from, a code, and an
    optional value (a status, field name or record ID; never customer text)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source: EvidenceSource
    code: str = Field(min_length=1, max_length=64)
    value: str | None = Field(default=None, max_length=64)


class Recommendation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    action: Action
    reason: str = Field(min_length=1, max_length=64)
    urgency: Urgency
    evidence: tuple[Evidence, ...] = Field(min_length=1)


class RecommendationSet(BaseModel):
    """Recommendations in ACTION_ORDER, without contradictions. Advice only."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    recommendations: tuple[Recommendation, ...] = Field(min_length=1)

    @model_validator(mode="after")
    def check_consistency(self) -> Self:
        actions = [item.action for item in self.recommendations]
        if len(set(actions)) != len(actions):
            raise ValueError("an action is recommended more than once")
        if actions != sorted(actions, key=ACTION_ORDER.index):
            raise ValueError("recommendations must follow ACTION_ORDER")
        if _EXCLUSIVE & set(actions) and len(actions) > 1:
            raise ValueError(f"{actions[0]} cannot be combined with other recommendations")
        if "manual_review" in actions and _LEAD_ONLY & set(actions):
            raise ValueError("manual_review is not combined with lead recommendations")
        if len(_DUPLICATE_ACTIONS & set(actions)) > 1:
            raise ValueError("a duplicate assessment has one status")
        if {"review_draft", "write_reply_manually"} <= set(actions):
            raise ValueError("a draft is either ready for review or not available")
        if "consider_followup_task" in actions and (
            (_DUPLICATE_ACTIONS | {"request_missing_information"}) & set(actions)
        ):
            raise ValueError("no follow-up task while duplicates or missing information are open")
        return self

    @property
    def actions(self) -> tuple[Action, ...]:
        return tuple(item.action for item in self.recommendations)


def recommend(
    extraction: ExtractionOutcome,
    qualification: QualificationResult | None = None,
    duplicates: DuplicateAssessment | None = None,
    drafting: DraftOutcome | DraftSkip | None = None,
) -> RecommendationSet:
    """Recommendations for one enquiry from the outcomes that exist for it.

    qualification is required for an ok extraction and must be None for a blocked one.
    duplicates and drafting are None when that step did not run.
    """
    if extraction.blocked:
        if qualification is not None or duplicates is not None or drafting is not None:
            raise ValueError("a blocked extraction has no later outcomes")
        return _set(_blocked_extraction(extraction))
    if qualification is None:
        raise ValueError("an ok extraction needs its qualification result")
    _check_drafting_fits(qualification, drafting)

    classification = qualification.classification
    if classification == "not_a_lead":
        return _set(_not_a_lead(qualification))

    urgency = _URGENCY_FOR_PRIORITY[qualification.priority]
    items: list[Recommendation] = []
    if classification == "manual_review":
        items.append(
            Recommendation(
                action="manual_review",
                reason=qualification.reason,
                urgency="normal",
                evidence=(_qualification_evidence(qualification),),
            )
        )
        items += _duplicate_items(duplicates, "normal")
        return _set(items)

    if qualification.priority == "high":
        items.append(
            Recommendation(
                action="review_high_priority",
                reason=qualification.priority_reason or "high_priority",
                urgency="high",
                evidence=(
                    Evidence(source="qualification", code="priority", value="high"),
                    Evidence(
                        source="qualification", code="urgency", value=qualification.urgency.reason
                    ),
                ),
            )
        )
    items += _duplicate_items(duplicates, urgency)
    if classification == "needs_clarification":
        items.append(
            Recommendation(
                action="request_missing_information",
                reason="essentials_missing",
                urgency=urgency,
                evidence=tuple(
                    Evidence(source="qualification", code="missing", value=essential)
                    for essential in qualification.missing
                ),
            )
        )
    if reply_appropriate(qualification):
        items += _draft_items(drafting, urgency)
    if (
        classification == "qualified"
        and duplicates is not None
        and duplicates.status in _CLEAR_DUPLICATES
    ):
        items.append(_followup_item(duplicates, urgency))
    return _set(items)


def reply_appropriate(qualification: QualificationResult) -> bool:
    """True when the enquiry should get a reply: the same rule plan_draft applies."""
    return (
        qualification.classification in ("qualified", "needs_clarification")
        and qualification.contact.source != "none"
    )


def _check_drafting_fits(
    qualification: QualificationResult, drafting: DraftOutcome | DraftSkip | None
) -> None:
    """Reject a drafting result that cannot belong to this enquiry, so a missing or
    ineligible draft is never mistaken for a failed one."""
    if drafting is None:
        return
    if reply_appropriate(qualification):
        if isinstance(drafting, DraftSkip):
            raise ValueError("an enquiry that needs a reply cannot have a skipped draft")
        return
    if isinstance(drafting, DraftOutcome):
        raise ValueError("an enquiry that gets no reply cannot have a draft")
    expected = _SKIP_FOR.get(qualification.classification, "no_contact")
    if drafting.reason != expected:
        raise ValueError(f"draft skipped as {drafting.reason}, expected {expected}")


def _set(items: list[Recommendation]) -> RecommendationSet:
    ordered = sorted(items, key=lambda item: ACTION_ORDER.index(item.action))
    return RecommendationSet(recommendations=tuple(ordered))


def _blocked_extraction(extraction: ExtractionOutcome) -> list[Recommendation]:
    return [
        Recommendation(
            action="handle_manually",
            reason=extraction.block_reason or "extraction_blocked",
            urgency="normal",
            evidence=(
                Evidence(source="extraction", code="block_reason", value=extraction.block_reason),
            ),
        )
    ]


def _not_a_lead(qualification: QualificationResult) -> list[Recommendation]:
    support = qualification.reason == "support_request"
    return [
        Recommendation(
            action="route_to_support" if support else "no_lead_action",
            reason=qualification.reason,
            urgency="normal" if support else "low",
            evidence=(_qualification_evidence(qualification),),
        )
    ]


def _qualification_evidence(qualification: QualificationResult) -> Evidence:
    return Evidence(source="qualification", code="classification", value=qualification.reason)


def _duplicate_items(
    duplicates: DuplicateAssessment | None, urgency: Urgency
) -> list[Recommendation]:
    if duplicates is None:
        return [
            Recommendation(
                action="retry_crm_lookup",
                reason="lookup_not_run",
                urgency=urgency,
                evidence=(Evidence(source="duplicates", code="status", value="not_run"),),
            )
        ]
    status_evidence = Evidence(source="duplicates", code="status", value=duplicates.status)
    if duplicates.status in _UNRESOLVED_DUPLICATES:
        candidates = tuple(
            Evidence(source="duplicates", code="candidate", value=candidate.record_id)
            for candidate in duplicates.candidates
        )
        return [
            Recommendation(
                action="investigate_duplicate",
                reason=duplicates.reason,
                urgency=urgency,
                evidence=(status_evidence, *candidates),
            )
        ]
    if duplicates.reason == "nothing_searchable":
        skipped = tuple(
            Evidence(source="duplicates", code="skipped", value=f"{item.kind}:{item.reason}")
            for item in duplicates.skipped
        )
        return [
            Recommendation(
                action="collect_crm_identifiers",
                reason="nothing_searchable",
                urgency=urgency,
                evidence=(status_evidence, *skipped),
            )
        ]
    if duplicates.reason in _RETRYABLE_REASONS:
        affected = tuple(
            Evidence(source="duplicates", code=code, value=kind)
            for code, kinds in (("failed", duplicates.failed), ("truncated", duplicates.truncated))
            for kind in kinds
        )
        return [
            Recommendation(
                action="retry_crm_lookup",
                reason=duplicates.reason,
                urgency=urgency,
                evidence=(status_evidence, *affected),
            )
        ]
    return []


def _draft_items(
    drafting: DraftOutcome | DraftSkip | None, urgency: Urgency
) -> list[Recommendation]:
    # Called only when a reply is appropriate, so a skip cannot reach here.
    if drafting is None or isinstance(drafting, DraftSkip):
        return [
            Recommendation(
                action="write_reply_manually",
                reason="draft_not_run",
                urgency=urgency,
                evidence=(Evidence(source="drafting", code="status", value="not_run"),),
            )
        ]
    if drafting.status == "ok":
        evidence = [Evidence(source="drafting", code="kind", value=drafting.kind)]
        evidence += [
            Evidence(source="drafting", code="warning", value=warning)
            for warning in drafting.warnings
        ]
        return [
            Recommendation(
                action="review_draft",
                reason=f"{drafting.kind}_drafted",
                urgency=urgency,
                evidence=tuple(evidence),
            )
        ]
    evidence = [Evidence(source="drafting", code="block_reason", value=drafting.block_reason)]
    evidence += [
        Evidence(source="drafting", code="violation", value=violation)
        for violation in drafting.violations
    ]
    return [
        Recommendation(
            action="write_reply_manually",
            reason=drafting.block_reason or "draft_blocked",
            urgency=urgency,
            evidence=tuple(evidence),
        )
    ]


def _followup_item(duplicates: DuplicateAssessment, urgency: Urgency) -> Recommendation:
    evidence = [Evidence(source="duplicates", code="status", value=duplicates.status)]
    if duplicates.primary_record_id is not None:
        # Evidence only: which record a task might relate to, not permission to update it.
        evidence.append(
            Evidence(
                source="duplicates", code="existing_record", value=duplicates.primary_record_id
            )
        )
    reason = "qualified_existing_record" if duplicates.status == "exact_match" else "qualified_new"
    return Recommendation(
        action="consider_followup_task", reason=reason, urgency=urgency, evidence=tuple(evidence)
    )
