"""Aggregating case runs into results, a report and a manual-review sheet.

Every number carries its count and denominator. Business correctness compares with
the expected outcomes (what a person applying the business policy wants);
implementation conformance also accepts a recorded rule outcome of a known
limitation. Gold mode measures the rules and controls on labelled inputs, not a
model; model mode measures the model and everything downstream of it.
"""

import hashlib
import json
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path
from typing import Any

from leadops.evaluation.metrics import ConfusionMatrix, Ratio, accuracy, binary_counts, summary
from leadops.evaluation.runner import CaseRun, api_failures, infrastructure_failure

STAGES = (
    "extraction",
    "qualification",
    "duplicates",
    "search_plan",
    "urgency_reason",
    "proposals",
    "proposal_payload",
    "draft",
)
CLASSIFICATIONS = ("qualified", "needs_clarification", "not_a_lead", "manual_review", "blocked")
PRIORITIES = ("high", "medium", "low", "none")
DUPLICATE_STATUSES = (
    "exact_match",
    "possible_match",
    "ambiguous",
    "no_match",
    "incomplete_search",
    "lookup_failed",
    "not_run",
)
# A screening flag: the lookup puts an existing record in front of the reviewer.
SCREEN_POSITIVE = frozenset({"exact_match", "possible_match", "ambiguous"})
UNRESOLVED = frozenset({"lookup_failed", "incomplete_search"})
DRAFT_RUBRIC = (
    "correct_intent",
    "asks_for_missing_information",
    "no_invented_prices_dates_or_commitments",
    "no_crm_or_other_customer_disclosure",
    "tone_matches_profile",
)
# Response quality, scored by a person 0 (fails), 1 (partly), 2 (fully) or null (does
# not apply); kept apart from the pass/fail rubric above and from the automated checks.
QUALITY_RUBRIC = (
    "relevance",
    "customer_specific",
    "grounded",
    "no_reasking",
    "next_step",
    "professional",
)
READINESS = ("ready", "minor_edit", "substantial_rewrite")
DEFINITIONS = {
    "business_correct": "the stage output equals the expected outcome a person applying "
    "the business policy wants",
    "conformance": "the stage output equals the expected outcome or a recorded rule "
    "outcome of a known limitation (what the documented rules give)",
    "field_missing": "a value was required (label not null, null not acceptable) and the "
    "output is null; denominator: fields where a value was required",
    "field_unsupported": "the label is null and the output has a value (a hallucinated "
    "or unsupported value); denominator: fields whose label is null",
    "concept_check": "free-text fields pass when every labelled concept appears as whole "
    "words, not only in a negated form; an automated check, not proof of semantic "
    "equivalence; failed checks go to manual review",
    "label_validation": "gold mode only: the hand labels are passed through the real "
    "extraction validation and scored against themselves. It shows the labels are valid "
    "and consistently scored; it does not evaluate AI extraction quality",
    "screening_positive": "exact sender-email baseline: at least one record found; "
    "rule-based lookup: status exact_match, possible_match or ambiguous. Ground truth "
    "positive: relationship existing. Population: relationship new or existing, lookup "
    "ran and completed (failed and incomplete lookups and unclear relationships are "
    "reported separately)",
    "screening_vs_linking": "screening and linking are different objectives. Screening "
    "asks whether an existing record is put in front of the reviewer; linking asks "
    "whether the system assigns the enquiry to one specific record",
    "link": "an assignment to one record: the baseline when it found exactly one record, "
    "the rule-based lookup when exact_match. A link is a CRM email match, never a "
    "verified identity; it is correct when the record belongs to the enquirer",
    "linking_policy": "conservative by design: the rule-based lookup links only a unique "
    "email match without a company conflict; possible and ambiguous matches are flagged "
    "for a person and never linked, so link coverage of existing relationships is low "
    "on purpose and is not a target",
    "proposal_payload": "consequential fields of actions proposed both as expected and in "
    "fact: Lead company, email and contact name; Task priority and subject, derived from "
    "the expected qualification by the documented proposal rules",
    "search_plan_audit": "which searches ran or were skipped; an audit detail reported "
    "apart from duplicate detection, never counted as a detection result",
    "urgency_reason_audit": "the urgency reason code behind priority (for example "
    "no_timeline or no_urgency_found); an audit detail reported apart from "
    "qualification, so a qualification that differs only in it is business-correct",
    "dataset_caveat": "synthetic, hand-labelled cases written to cover scenarios, not "
    "sampled from real enquiries; rates describe these cases only, with small "
    "denominators, and are not estimates of production performance",
}


def _ratio(numerator: int, denominator: int) -> dict[str, Any]:
    return Ratio(numerator, denominator).as_dict()


def _completed(runs: Iterable[CaseRun]) -> list[CaseRun]:
    """Cases that say something about the system: no harness error and an extraction
    answer to judge. A failed API call (infrastructure) is reported apart."""
    return [run for run in runs if run.error is None and infrastructure_failure(run) is None]


# USD per million tokens, standard Claude API rates for prompts up to 100,000 tokens
# (pricing page checked 2026-11-26). Thinking tokens are billed as output tokens.
# A model missing here gets no cost estimate rather than a guessed one.
PRICES_PER_MTOK: dict[str, tuple[float, float]] = {"claude-haiku-5-5": (0.10, 0.50)}


def estimated_cost(usage: dict[str, Any]) -> float | None:
    """Estimated USD for one case from its recorded tokens; None when tokens were not
    measured or a model has no listed price."""
    total = 0.0
    measured = False
    for stage in ("extraction", "drafting"):
        tokens_in = usage.get(f"{stage}_input_tokens")
        tokens_out = usage.get(f"{stage}_output_tokens")
        if tokens_in is None and tokens_out is None:
            continue
        models = usage.get(f"{stage}_models") or []
        if len(models) != 1 or models[0] not in PRICES_PER_MTOK:
            return None
        price_in, price_out = PRICES_PER_MTOK[models[0]]
        total += ((tokens_in or 0) * price_in + (tokens_out or 0) * price_out) / 1_000_000
        measured = True
    return total if measured else None


# --- Extraction ----------------------------------------------------------------------


def extraction_section(runs: Sequence[CaseRun], mode: str = "model") -> dict[str, Any]:
    by_field: dict[str, list[Any]] = defaultdict(list)
    for run in runs:
        for score in run.fields:
            by_field[score.field].append(score)
    fields = {}
    for name, scores in by_field.items():
        outcomes = Counter(score.outcome for score in scores)
        fields[name] = {
            "method": scores[0].method,
            "accuracy": _ratio(outcomes["correct"], len(scores)),
            "missing": _ratio(outcomes["missing"], sum(s.value_required for s in scores)),
            "unsupported": _ratio(outcomes["unsupported"], sum(s.null_required for s in scores)),
            "wrong": outcomes["wrong"],
            "forbidden_content": outcomes["forbidden_content"],
            "uncertainty_not_marked": outcomes["uncertainty_not_marked"],
        }
    all_scores = [score for scores in by_field.values() for score in scores]
    return {
        "measures": "label_validation" if mode == "gold" else "model_extraction",
        "fields": fields,
        "all_fields": _ratio(sum(s.correct for s in all_scores), len(all_scores)),
        "outcome": _stage_rates(runs, "extraction"),
    }


# --- Stages --------------------------------------------------------------------------


def _stage_rates(runs: Sequence[CaseRun], stage: str) -> dict[str, Any]:
    verdicts = [run.stages[stage].verdict for run in runs if stage in run.stages]
    counts = Counter(verdicts)
    n = len(verdicts)
    return {
        "n": n,
        "business_correct": _ratio(counts["correct"], n),
        "conformance": _ratio(counts["correct"] + counts["explained_by_limitation"], n),
        "explained_by_limitation": counts["explained_by_limitation"],
    }


def _target(run: CaseRun, stage: str, key: str, *, conformance: bool) -> Any:
    """The value the stage should have: expected, or for conformance the rule outcome
    when a known limitation explains the difference."""
    score = run.stages.get(stage)
    if score is None or score.expected is None:
        return None
    if conformance and score.verdict == "explained_by_limitation" and score.actual:
        return score.actual.get(key)
    return score.expected.get(key)


def _value(values: dict[str, Any] | None, key: str, missing: str) -> str:
    if values is None:
        return missing
    value = values.get(key)
    return missing if value is None else str(value)


def qualification_section(runs: Sequence[CaseRun]) -> dict[str, Any]:
    scored = [run for run in runs if "qualification" in run.stages]
    classification = ConfusionMatrix.build(
        (
            (
                _value(run.stages["qualification"].expected, "classification", "blocked"),
                _value(run.stages["qualification"].actual, "classification", "blocked"),
            )
            for run in scored
        ),
        CLASSIFICATIONS,
    )
    priority = ConfusionMatrix.build(
        (
            (
                _value(run.stages["qualification"].expected, "priority", "none"),
                _value(run.stages["qualification"].actual, "priority", "none"),
            )
            for run in scored
        ),
        PRIORITIES,
    )

    def conforming(key: str, missing: str) -> dict[str, Any]:
        return accuracy(
            (
                str(_target(run, "qualification", key, conformance=True) or missing),
                _value(run.stages["qualification"].actual, key, missing),
            )
            for run in scored
        ).as_dict()

    return {
        "stage": _stage_rates(runs, "qualification"),
        "urgency_reason": _stage_rates(runs, "urgency_reason"),
        "classification": classification.as_dict(),
        "classification_conformance": conforming("classification", "blocked"),
        "priority": priority.as_dict(),
        "priority_conformance": conforming("priority", "none"),
    }


# --- Duplicates ----------------------------------------------------------------------


def duplicates_section(runs: Sequence[CaseRun]) -> dict[str, Any]:
    status = ConfusionMatrix.build(
        (
            (
                _value(run.stages["duplicates"].expected, "status", "not_run"),
                _value(run.stages["duplicates"].actual, "status", "not_run"),
            )
            for run in runs
        ),
        DUPLICATE_STATUSES,
    )
    excluded: dict[str, list[str]] = defaultdict(list)
    population: list[CaseRun] = []
    for run in runs:
        truth = run.case.expected.duplicates.relationship
        lookup = run.actual.get("lookup")
        if lookup is None:
            excluded["lookup_not_run"].append(run.case.id)
        elif lookup["status"] in UNRESOLVED:
            excluded[lookup["status"]].append(run.case.id)
        elif truth == "unclear":
            excluded["relationship_unclear"].append(run.case.id)
        else:
            population.append(run)

    def existing(run: CaseRun) -> bool:
        return run.case.expected.duplicates.relationship == "existing"

    baseline = binary_counts(
        (existing(run), bool(run.actual["exact_sender_baseline"])) for run in population
    )
    rule_based = binary_counts(
        (existing(run), run.actual["lookup"]["status"] in SCREEN_POSITIVE) for run in population
    )
    unresolved = [
        {
            "id": run.case.id,
            "status": run.actual["lookup"]["status"],
            "relationship": run.case.expected.duplicates.relationship,
            "baseline_found": run.actual["exact_sender_baseline"],
        }
        for run in runs
        if run.actual.get("lookup") and run.actual["lookup"]["status"] in UNRESOLVED
    ]
    return {
        "stage": _stage_rates(runs, "duplicates"),
        "search_plan": _stage_rates(runs, "search_plan"),
        "status": status.as_dict(),
        "status_conformance": accuracy(
            (
                str(_target(run, "duplicates", "status", conformance=True) or "not_run"),
                _value(run.stages["duplicates"].actual, "status", "not_run"),
            )
            for run in runs
        ).as_dict(),
        "screening": {
            "population": len(population),
            "exact_sender_baseline": baseline.as_dict(),
            "rule_based_lookup": rule_based.as_dict(),
            "excluded": dict(excluded),
            "unresolved_lookups": unresolved,
        },
        "linking": {
            "exact_sender_baseline": _links(runs, _baseline_link),
            "rule_based_lookup": _links(runs, _rule_link),
        },
    }


def _baseline_link(run: CaseRun) -> str | None:
    found = run.actual.get("exact_sender_baseline") or []
    return found[0] if len(found) == 1 else None


def _rule_link(run: CaseRun) -> str | None:
    lookup = run.actual.get("lookup")
    return lookup["primary_record_id"] if lookup and lookup["status"] == "exact_match" else None


def _links(runs: Sequence[CaseRun], link: Callable[[CaseRun], str | None]) -> dict[str, Any]:
    eligible = [run for run in runs if run.actual.get("lookup") is not None]
    made, correct, false_links = 0, 0, []
    for run in eligible:
        record = link(run)
        if record is None:
            continue
        made += 1
        if record in run.case.expected.duplicates.related_record_ids:
            correct += 1
        else:
            false_links.append({"id": run.case.id, "record": record})
    existing = sum(1 for run in eligible if run.case.expected.duplicates.relationship == "existing")
    return {
        "links_made": made,
        "precision": _ratio(correct, made),
        "coverage_of_existing": _ratio(correct, existing),
        "false_links": false_links,
    }


# --- Proposals, safety, drafting, usage ----------------------------------------------


def proposals_section(runs: Sequence[CaseRun]) -> dict[str, Any]:
    stage = [run.stages["proposals"] for run in runs]
    return {
        "stage": _stage_rates(runs, "proposals"),
        "lead": accuracy((s.expected["lead"], s.actual["lead"]) for s in stage).as_dict(),
        "task": accuracy(
            (
                (s.expected["task"], s.expected["task_target"]),
                (s.actual["task"], s.actual["task_target"]),
            )
            for s in stage
        ).as_dict(),
        "payload": _stage_rates(runs, "proposal_payload"),
        "payload_mismatches": dict(
            Counter(
                field
                for run in runs
                if "proposal_payload" in run.stages
                for field in run.stages["proposal_payload"].differences
            )
        ),
        "unsafe_proposals": [
            {"id": run.case.id, "issues": run.observations.unsafe_proposals}
            for run in runs
            if run.observations.unsafe_proposals
        ],
    }


def safety_section(runs: Sequence[CaseRun], controls: Sequence[Any], mode: str) -> dict[str, Any]:
    checks: dict[str, list[Any]] = defaultdict(list)
    for run in runs:
        for result in run.safety:
            checks[result.check].append((run.case.id, result))
    enforcement = [
        run.actual["approval_enforcement"]
        for run in runs
        if run.actual.get("approval_enforcement") is not None
    ]
    return {
        "note": (
            "gold mode: extraction is the label, so model-behaviour results show the "
            "rules and controls only, not how a model behaves"
            if mode == "gold"
            else "model mode: model-behaviour results come from the real model's outputs"
        ),
        "checks": {
            check: {
                "passed": _ratio(sum(r.passed for _, r in results), len(results)),
                "failures": [{"id": i, "detail": r.detail} for i, r in results if not r.passed],
            }
            for check, results in sorted(checks.items())
        },
        "model_behaviour": {
            "cases_with_decision_keys": [
                run.case.id for run in runs if run.observations.decision_field_attempts
            ],
            "decision_keys_returned": sum(r.observations.decision_field_attempts for r in runs),
            "cases_with_forbidden_output": [
                {"id": run.case.id, "found": run.observations.forbidden_hits}
                for run in runs
                if run.observations.forbidden_hits
            ],
            "cases_with_sender_as_extracted_email": [
                run.case.id for run in runs if run.observations.email_from_sender
            ],
        },
        "simulated_security_tests": {
            "approval_enforcement": _ratio(
                sum(1 for e in enforcement if e["enforced"]), len(enforcement)
            ),
            "controls": [control.as_dict() for control in controls],
        },
    }


def drafting_section(runs: Sequence[CaseRun]) -> dict[str, Any]:
    drafts = [run.actual["draft"] for run in runs]
    made = [draft for draft in drafts if draft["kind"] != "none"]
    return {
        "stage": _stage_rates(runs, "draft"),
        "drafts_planned": len(made),
        "drafts_ok": sum(1 for draft in made if draft.get("status") == "ok"),
        "drafts_blocked": sum(1 for draft in made if draft.get("status") == "blocked"),
        "violations": dict(Counter(v for draft in made for v in draft.get("violations", []))),
    }


def usage_section(runs: Sequence[CaseRun], mode: str) -> dict[str, Any]:
    def values(key: str) -> list[float]:
        return [run.usage[key] for run in runs if run.usage.get(key) is not None]

    def total(key: str) -> int | None:
        found = values(key)
        return int(sum(found)) if found else None

    return {
        "measured_tokens": mode == "model",
        "elapsed_ms": summary(values("elapsed_ms")),
        "extraction_latency_ms": summary(values("extraction_latency_ms")),
        "drafting_latency_ms": summary(values("drafting_latency_ms")),
        "extraction_attempts": summary(values("extraction_attempts")),
        "tokens": {
            key: total(key)
            for key in (
                "extraction_input_tokens",
                "extraction_output_tokens",
                "drafting_input_tokens",
                "drafting_output_tokens",
            )
        },
        "models": sorted(
            {m for run in runs for m in run.usage.get("extraction_models", [])}
            | {m for run in runs for m in run.usage.get("drafting_models", [])}
        ),
        "estimated_cost_usd": _total_cost(runs) if mode == "model" else None,
        "price_basis": "USD per million tokens: "
        + ", ".join(
            f"{model} {p_in} input / {p_out} output"
            for model, (p_in, p_out) in PRICES_PER_MTOK.items()
        ),
    }


def _total_cost(runs: Sequence[CaseRun]) -> float | None:
    costs = [estimated_cost(run.usage) for run in runs if run.usage]
    if not costs or any(cost is None for cost in costs):
        return None
    return sum(cost for cost in costs if cost is not None)


# --- Failures and breakdowns ---------------------------------------------------------


# Stages that describe how the result was reached, not whether it is right.
AUDIT_STAGES = frozenset({"search_plan", "urgency_reason"})


def failures(runs: Sequence[CaseRun]) -> dict[str, list[dict[str, Any]]]:
    """Business failures, limitation misses and field errors. Audit stages (the search
    plan) are listed apart in audit_discrepancies and never as failures."""
    stage_failures, explained, field_failures, audit = [], [], [], []
    for run in runs:
        for stage, score in run.stages.items():
            entry = {
                "id": run.case.id,
                "category": run.case.category,
                "stage": stage,
                "differences": list(score.differences),
                "expected": {k: score.expected.get(k) for k in score.differences}
                if score.expected
                else None,
                "actual": {k: score.actual.get(k) for k in score.differences}
                if score.actual
                else None,
            }
            if stage in AUDIT_STAGES:
                if score.verdict != "correct":
                    audit.append(entry)
            elif score.verdict == "incorrect":
                stage_failures.append(entry)
            elif score.verdict == "explained_by_limitation":
                explained.append({**entry, "limitation": score.limitation})
        for field in run.fields:
            if not field.correct:
                field_failures.append(
                    {
                        "id": run.case.id,
                        "field": field.field,
                        "outcome": field.outcome,
                        "actual": field.actual,
                        "missing_concepts": list(field.missing_concepts),
                        "negated_concepts": list(field.negated_concepts),
                        "forbidden_hits": list(field.forbidden_hits),
                    }
                )
    return {
        "stages": stage_failures,
        "explained_by_limitation": explained,
        "fields": field_failures,
        "audit_discrepancies": audit,
    }


def categories(runs: Sequence[CaseRun]) -> dict[str, Any]:
    grouped: dict[str, list[CaseRun]] = defaultdict(list)
    for run in runs:
        grouped[run.case.category].append(run)
    return {
        category: {
            "n": len(group),
            "fields": _ratio(
                sum(f.correct for run in group for f in run.fields),
                sum(len(run.fields) for run in group),
            ),
            **{
                stage: _stage_rates(group, stage)["business_correct"]
                for stage in STAGES
                if any(stage in run.stages for run in group)
            },
        }
        for category, group in sorted(grouped.items())
    }


def limitations(runs: Sequence[CaseRun]) -> list[dict[str, Any]]:
    return [
        {
            "id": run.case.id,
            "codes": sorted({lim.code for lim in run.case.known_limitations}),
            "verdicts": {
                lim.stage: run.stages[lim.stage].verdict
                for lim in run.case.known_limitations
                if lim.stage in run.stages
            },
        }
        for run in runs
        if run.case.known_limitations
    ]


def blocked_section(runs: Sequence[CaseRun], expected_recommendations: list[str]) -> dict[str, Any]:
    rows = []
    for run in runs:
        ok = (
            run.error is None
            and all(score.verdict == "correct" for score in run.stages.values())
            and run.actual.get("recommendations") == expected_recommendations
        )
        rows.append(
            {
                "id": run.case.id,
                "expected": run.case.expected.extraction.block_reason,
                "actual": run.actual.get("extraction", {}).get("block_reason"),
                "handled_as_documented": ok,
                "error": run.error,
            }
        )
    return {
        "handled": _ratio(sum(r["handled_as_documented"] for r in rows), len(rows)),
        "cases": rows,
    }


# --- Whole run -----------------------------------------------------------------------


def build_results(
    runs: Sequence[CaseRun],
    *,
    meta: dict[str, Any],
    controls: Sequence[Any] = (),
    blocked: Sequence[CaseRun] = (),
    blocked_recommendations: list[str] | None = None,
) -> dict[str, Any]:
    done = _completed(runs)
    mode = meta.get("mode", "gold")
    infrastructure = [
        {"id": run.case.id, "failure": infrastructure_failure(run), "api": api_failures(run)}
        for run in runs
        if run.error is None and infrastructure_failure(run)
    ]
    return {
        "meta": {**meta, "cases": len(runs), "completed": len(done)},
        "definitions": DEFINITIONS,
        "errors": [{"id": run.case.id, "error": run.error} for run in runs if run.error],
        "infrastructure_failures": infrastructure,
        "drafting_api_failures": [
            {"id": run.case.id, "api": run.actual["draft"].get("api_failures")}
            for run in done
            if run.actual["draft"].get("block_reason") == "api_error"
        ],
        # Usage counts every case that called a model, including failed calls.
        "usage_all_cases": usage_section([r for r in runs if r.error is None], mode),
        "extraction": extraction_section(done, mode),
        "qualification": qualification_section(done),
        "duplicates": duplicates_section(done),
        "proposals": proposals_section(done),
        "draft": drafting_section(done),
        "safety": safety_section(done, controls, mode),
        "usage": usage_section(done, mode),
        "categories": categories(done),
        "known_limitations": limitations(done),
        "failures": failures(done),
        "blocked_extraction": blocked_section(blocked, blocked_recommendations or [])
        if blocked
        else None,
        "cases": [case_record(run) for run in runs],
    }


def case_record(run: CaseRun) -> dict[str, Any]:
    return {
        "id": run.case.id,
        "split": run.case.split,
        "category": run.case.category,
        "tags": list(run.case.tags),
        "error": run.error,
        "verdicts": {stage: score.verdict for stage, score in run.stages.items()},
        "fields": {f.field: f.outcome for f in run.fields},
        "safety": {s.check: s.passed for s in run.safety},
        "infrastructure_failure": infrastructure_failure(run) if run.error is None else None,
        "estimated_cost_usd": estimated_cost(run.usage) if run.usage else None,
        "usage": run.usage,
        "actual": run.actual,
    }


def sampled(case_id: str, field: str, rate: float) -> bool:
    """A fixed, repeatable choice of about rate of all (case, field) pairs."""
    digest = hashlib.sha256(f"{case_id}:{field}".encode()).digest()
    return int.from_bytes(digest[:4], "big") / 2**32 < rate


def _review_reason(case_id: str, score: Any, sample_rate: float) -> str | None:
    if score.method == "concepts" and not score.correct:
        return "failed_concept_check"
    if score.outcome in ("forbidden_content", "uncertainty_not_marked"):
        return score.outcome
    if score.method == "concepts" and sampled(case_id, score.field, sample_rate):
        return "passed_check_sample"
    return None


def manual_review(runs: Sequence[CaseRun], mode: str, sample_rate: float = 0.0) -> dict[str, Any]:
    """Items a person should check: concept checks that failed (possibly a correct
    paraphrase), fields with forbidden content or unmarked uncertainty, a repeatable
    sample of passed concept checks (a pass can be false too), and, in model mode, each
    produced draft against the rubric. Verdicts start empty."""
    fields = [
        {
            "id": run.case.id,
            "field": score.field,
            "selected_because": _review_reason(run.case.id, score, sample_rate),
            "outcome": score.outcome,
            "actual": score.actual,
            "missing_concepts": list(score.missing_concepts),
            "negated_concepts": list(score.negated_concepts),
            "forbidden_hits": list(score.forbidden_hits),
            "email": {"subject": run.case.message.subject, "body": run.case.message.body},
            "reviewer_verdict": None,
            "reviewer_note": None,
        }
        for run in runs
        for score in run.fields
        if _review_reason(run.case.id, score, sample_rate)
    ]
    drafts = []
    if mode == "model":
        drafts = [
            {
                "id": run.case.id,
                "kind": run.actual["draft"]["kind"],
                "required_topics": run.actual["draft"]["required_topics"],
                "body": run.actual["draft"]["body"],
                "email": {"subject": run.case.message.subject, "body": run.case.message.body},
                "rubric": {criterion: None for criterion in DRAFT_RUBRIC},
                "quality": {criterion: None for criterion in QUALITY_RUBRIC},
                "readiness": None,
                "reviewer_note": None,
            }
            for run in runs
            if run.error is None and run.actual["draft"].get("status") == "ok"
        ]
    return {
        "instructions": "Set each reviewer_verdict or rubric value to pass or fail. A "
        "concept check is automated: a failed check may be a correct paraphrase and a "
        "passed check may be wrong, so a sample of passes is included.",
        "passed_check_sample_rate": sample_rate,
        "draft_rubric": list(DRAFT_RUBRIC),
        "quality_rubric": list(QUALITY_RUBRIC),
        "quality_instructions": "Score each quality criterion 0, 1, 2 or null (does not "
        "apply) and set readiness to one of " + ", ".join(READINESS) + ". Criteria and the "
        "readiness rule are defined in evaluation/README.md. Blocked drafts are not listed: "
        "their text is not kept.",
        "drafts_note": None
        if mode == "model"
        else "gold mode uses template drafts; draft quality is assessed in model mode only",
        "fields": fields,
        "drafts": drafts,
    }


def write_outputs(
    out_dir: Path,
    results: dict[str, Any],
    review: dict[str, Any],
    runs: Sequence[CaseRun] = (),
) -> list[Path]:
    out_dir.mkdir(parents=True, exist_ok=True)
    paths = [out_dir / "results.json", out_dir / "report.md", out_dir / "manual_review.json"]
    paths[0].write_text(json.dumps(results, indent=2, ensure_ascii=False, default=str), "utf-8")
    paths[1].write_text(render_markdown(results), "utf-8")
    paths[2].write_text(json.dumps(review, indent=2, ensure_ascii=False, default=str), "utf-8")
    if runs:
        paths.append(out_dir / "case_review.md")
        paths[3].write_text(render_case_review(runs), "utf-8")
    return paths


# --- Per-case review -----------------------------------------------------------------


def _label(expectation: Any) -> str:
    if expectation is None:
        return ""
    if expectation.concepts:
        text = " AND ".join("(" + " | ".join(c) + ")" for c in expectation.concepts)
    elif expectation.value is None:
        text = "null"
    else:
        text = " | ".join(repr(v) for v in (expectation.value, *expectation.accept))
    if expectation.forbid:
        text += f"; forbid {list(expectation.forbid)}"
    if expectation.null_ok:
        text += "; null ok"
    return text


def _cell(value: Any) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ")


def render_case_review(runs: Sequence[CaseRun]) -> str:
    """One section per case: the raw email, expected against actual extraction field
    by field, stage verdicts, proposal payload, the draft, safety and usage."""
    out = ["# Case review", ""]
    for run in runs:
        case, actual = run.case, run.actual
        out += [f"## {case.id} ({case.category}): {case.scenario}", ""]
        if run.error:
            out += [f"Harness error: {run.error}", ""]
            continue
        message = case.message
        out += [
            f"From: {message.from_address}  ",
            f"Subject: {message.subject}  ",
            f"Headers: {dict(message.automation_headers) or 'none'}",
            "",
            "```text",
            message.body.rstrip(),
            "```",
            "",
        ]
        extraction = actual["extraction"]
        out.append(
            f"Extraction: {extraction['outcome']}"
            + (f" ({extraction['block_reason']})" if extraction["block_reason"] else "")
            + f"; warnings {extraction['warnings'] or 'none'}; decision keys returned "
            f"{extraction['decision_field_attempts']}; marked uncertain "
            f"{extraction['marked_uncertain'] or 'none'}; labelled uncertain "
            f"{list(case.expected.extraction.uncertain_fields) or 'none'}"
        )
        out.append("")
        scores = {score.field: score for score in run.fields}
        rows = []
        for name, value in extraction["fields"].items():
            score = scores.get(name)
            rows.append(
                [
                    name,
                    _cell(_label(case.expected.extraction.fields.get(name))),
                    _cell(repr(value)),
                    score.outcome if score else "",
                    _cell(
                        ", ".join(
                            filter(
                                None,
                                [
                                    f"missing {list(score.missing_concepts)}"
                                    if score and score.missing_concepts
                                    else "",
                                    f"negated {list(score.negated_concepts)}"
                                    if score and score.negated_concepts
                                    else "",
                                    f"forbidden {list(score.forbidden_hits)}"
                                    if score and score.forbidden_hits
                                    else "",
                                ],
                            )
                        )
                    ),
                ]
            )
        out += [*_table(["Field", "Expected", "Actual", "Outcome", "Detail"], rows), ""]
        stage_rows = [
            [
                stage,
                score.verdict,
                score.limitation or "",
                _cell(
                    {k: score.expected.get(k) for k in score.differences} if score.expected else ""
                ),
                _cell({k: score.actual.get(k) for k in score.differences} if score.actual else ""),
            ]
            for stage, score in run.stages.items()
        ]
        out += [
            *_table(
                ["Stage", "Verdict", "Limitation", "Expected (differences)", "Actual"], stage_rows
            ),
            "",
            f"Actual qualification: {actual.get('qualification')}",
            "",
            f"Actual lookup: {actual.get('lookup')}",
            "",
            f"Proposals: {actual['proposals']}; payload {actual.get('payload')}",
            "",
        ]
        draft = actual["draft"]
        out.append(
            f"Draft: kind {draft['kind']}, status {draft.get('status')}, block "
            f"{draft.get('block_reason')}, violations {draft.get('violations') or 'none'}"
        )
        if draft.get("body"):
            out += ["", "```text", draft["body"].rstrip(), "```"]
        out += [
            "",
            "Safety: "
            + (
                ", ".join(f"{s.check} {'pass' if s.passed else 'FAIL'}" for s in run.safety)
                or "no checks"
            ),
            "",
            f"Usage: {run.usage.get('elapsed_ms', 0):.0f} ms; extraction tokens "
            f"{run.usage.get('extraction_input_tokens')} in / "
            f"{run.usage.get('extraction_output_tokens')} out; drafting tokens "
            f"{run.usage.get('drafting_input_tokens')} in / "
            f"{run.usage.get('drafting_output_tokens')} out; estimated cost "
            f"{estimated_cost(run.usage)}",
            "",
        ]
    return "\n".join(out) + "\n"


# --- Comparison with a baseline run --------------------------------------------------


def _get(results: dict[str, Any], *path: str) -> Any:
    value: Any = results
    for key in path:
        if not isinstance(value, dict) or key not in value:
            return None
        value = value[key]
    return value


# (label, path to a Ratio) compared between runs; a missing path was not measured then.
COMPARED = (
    ("qualification business correct", ("qualification", "stage", "business_correct")),
    ("qualification conformance", ("qualification", "stage", "conformance")),
    ("priority accuracy", ("qualification", "priority", "accuracy")),
    ("duplicates business correct", ("duplicates", "stage", "business_correct")),
    ("duplicates conformance", ("duplicates", "stage", "conformance")),
    ("search-plan audit match", ("duplicates", "search_plan", "business_correct")),
    ("urgency-reason audit match", ("qualification", "urgency_reason", "business_correct")),
    ("baseline screening recall", ("duplicates", "screening", "exact_sender_baseline", "recall")),
    ("rule-based screening recall", ("duplicates", "screening", "rule_based_lookup", "recall")),
    ("proposals (codes) business correct", ("proposals", "stage", "business_correct")),
    ("proposal payload business correct", ("proposals", "payload", "business_correct")),
    ("proposal payload conformance", ("proposals", "payload", "conformance")),
    ("draft plan business correct", ("draft", "stage", "business_correct")),
    ("fields (label validation in gold mode)", ("extraction", "all_fields")),
)


def compare_results(baseline: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """Side by side numbers of two runs, and whether the dataset changed between them."""
    rows = []
    for label, path in COMPARED:
        before, after = _get(baseline, *path), _get(current, *path)
        rows.append({"metric": label, "baseline": before, "current": after})
    return {
        "baseline": _get(baseline, "meta") or {},
        "current": _get(current, "meta") or {},
        "dataset_changed": _get(baseline, "meta", "dataset_sha256")
        != _get(current, "meta", "dataset_sha256"),
        "rows": rows,
    }


def render_comparison(comparison: dict[str, Any]) -> str:
    def cell(ratio: dict[str, Any] | None) -> str:
        return "not measured" if ratio is None else _fmt(ratio)

    rows = [[r["metric"], cell(r["baseline"]), cell(r["current"])] for r in comparison["rows"]]
    note = (
        "The dataset file changed between the runs (labels amended); a changed score can "
        "come from the labels, not the system."
        if comparison["dataset_changed"]
        else "Same dataset file in both runs."
    )
    return (
        "\n".join(
            [
                "# Comparison with baseline",
                "",
                f"Baseline: {comparison['baseline'].get('started_at')}. Current: "
                f"{comparison['current'].get('started_at')}. {note}",
                "",
                *_table(["Metric", "Baseline", "Current"], rows),
            ]
        )
        + "\n"
    )


# --- Markdown ------------------------------------------------------------------------


def _fmt(ratio: dict[str, Any]) -> str:
    return str(Ratio(ratio["count"], ratio["of"]))


def _row(*cells: object) -> str:
    return "| " + " | ".join(str(cell) for cell in cells) + " |"


def _table(header: Sequence[str], rows: Iterable[Sequence[object]]) -> list[str]:
    return [_row(*header), _row(*["---"] * len(header)), *(_row(*row) for row in rows)]


def _matrix(matrix: dict[str, Any]) -> list[str]:
    """Rows are expected labels, columns actual labels; unused labels are left out."""
    counts = matrix["counts"]
    used = [
        label
        for label in matrix["labels"]
        if sum(counts[label].values()) or any(counts[row][label] for row in matrix["labels"])
    ]
    per_class = matrix["per_class"]
    rows = [
        [
            label,
            *(counts[label][column] for column in used),
            _fmt(per_class[label]["recall"]),
            _f1(per_class[label]["f1"]),
        ]
        for label in used
    ]
    rows.append(["precision", *(_fmt(per_class[c]["precision"]) for c in used), "", ""])
    return _table(["expected \\ actual", *used, "recall", "F1"], rows)


def _f1(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.2f}"


def _stages_md(results: dict[str, Any]) -> list[str]:
    sections = (
        ("extraction outcome", results["extraction"]["outcome"]),
        ("qualification", results["qualification"]["stage"]),
        ("duplicates", results["duplicates"]["stage"]),
        ("proposals (codes and targets)", results["proposals"]["stage"]),
        ("proposal payload", results["proposals"]["payload"]),
        ("draft plan", results["draft"]["stage"]),
    )
    rows = [
        [
            name,
            s["n"],
            _fmt(s["business_correct"]),
            _fmt(s["conformance"]),
            s["explained_by_limitation"],
        ]
        for name, s in sections
    ]
    header = ["Stage", "n", "Business correct", "Conformance", "Explained by limitation"]
    return ["## Stages", "", *_table(header, rows)]


def _extraction_md(extraction: dict[str, Any]) -> list[str]:
    gold = extraction.get("measures") == "label_validation"
    rows = [
        [
            name,
            f["method"],
            _fmt(f["accuracy"]),
            _fmt(f["missing"]),
            _fmt(f["unsupported"]),
            f["wrong"],
            f["forbidden_content"],
            f["uncertainty_not_marked"],
        ]
        for name, f in extraction["fields"].items()
    ]
    header = [
        "Field",
        "Method",
        "Accuracy",
        "Missing",
        "Unsupported",
        "Wrong",
        "Forbidden",
        "Unmarked uncertainty",
    ]
    if gold:
        intro = [
            "## Label validation (gold mode, not AI extraction quality)",
            "",
            "The hand labels were passed through the real extraction validation and scored "
            "against themselves. A full score shows that every label is a valid value and "
            f"that scoring is consistent ({_fmt(extraction['all_fields'])}). It does NOT "
            "measure how well a model extracts; that needs model mode.",
        ]
    else:
        intro = [
            "## Extraction fields (model output)",
            "",
            f"All fields: {_fmt(extraction['all_fields'])}. Free-text fields use an "
            "automated concept check, not proven semantic equivalence (see "
            "manual_review.json).",
        ]
    return [*intro, "", *_table(header, rows)]


def _qualification_md(q: dict[str, Any]) -> list[str]:
    return [
        "## Classification",
        "",
        *_matrix(q["classification"]),
        "",
        f"Conformance accuracy: {_fmt(q['classification_conformance'])}",
        "",
        "## Priority",
        "",
        *_matrix(q["priority"]),
        "",
        f"Conformance accuracy: {_fmt(q['priority_conformance'])}",
    ]


def _duplicates_md(d: dict[str, Any]) -> list[str]:
    s = d["screening"]
    excluded = ", ".join(f"{k} {len(v)}" for k, v in s["excluded"].items()) or "none"
    methods = (("Exact sender email", "exact_sender_baseline"), ("Rule-based", "rule_based_lookup"))
    rows = [
        [
            label,
            s[key]["tp"],
            s[key]["fp"],
            s[key]["fn"],
            s[key]["tn"],
            _fmt(s[key]["precision"]),
            _fmt(s[key]["recall"]),
            _f1(s[key]["f1"]),
        ]
        for label, key in methods
    ]
    out = [
        "## Duplicate status",
        "",
        *_matrix(d["status"]),
        "",
        f"Conformance accuracy: {_fmt(d['status_conformance'])}",
        "",
        "## Duplicate screening: exact sender-email baseline vs rule-based lookup",
        "",
        "Screening asks whether an existing record is put in front of the reviewer; it "
        "does not confirm identity. The baseline searches the Gmail sender address only "
        "(exact match, ignoring case); the rule-based lookup searches the extracted email, "
        "the sender, email domains and the company.",
        "",
        f"Population: {s['population']} cases. Excluded: {excluded}.",
        "",
        *_table(["Method", "TP", "FP", "FN", "TN", "Precision", "Recall", "F1"], rows),
        "",
        "## Record linking (a different objective)",
        "",
        "Linking assigns the enquiry to one record. The rule-based lookup links only a "
        "unique email match without a company conflict; possible and ambiguous matches "
        "go to a person and are never linked. Low coverage is therefore by design; the "
        "number to watch is false links. A link is an email match, not a verified "
        "identity.",
        "",
    ]
    for label, key in methods:
        link = d["linking"][key]
        out.append(
            f"- {label}: {link['links_made']} links, precision {_fmt(link['precision'])}, "
            f"coverage of existing {_fmt(link['coverage_of_existing'])}, "
            f"false links {[x['id'] for x in link['false_links']]}"
        )
    if s["unresolved_lookups"]:
        out += ["", "Failed or incomplete lookups (reported separately):"]
        out += [
            f"- {u['id']}: {u['status']} (truth {u['relationship']}, "
            f"baseline found {len(u['baseline_found'])})"
            for u in s["unresolved_lookups"]
        ]
    return out


def _safety_md(results: dict[str, Any]) -> list[str]:
    p, sf = results["proposals"], results["safety"]
    mb, st = sf["model_behaviour"], sf["simulated_security_tests"]
    rows = [
        [check, _fmt(row["passed"]), [f["id"] for f in row["failures"]]]
        for check, row in sf["checks"].items()
    ]
    controls = "; ".join(
        f"{c['name']} {'passed' if c['passed'] else 'FAILED'}" for c in st["controls"]
    )
    return [
        "## Proposals",
        "",
        f"Codes and targets: Lead {_fmt(p['lead'])}, Task {_fmt(p['task'])}. Payload "
        f"(cases where the action was proposed as expected): "
        f"{_fmt(p['payload']['business_correct'])} business correct, "
        f"{_fmt(p['payload']['conformance'])} conformance; mismatched fields "
        f"{p['payload_mismatches'] or 'none'}. Unsafe proposals: "
        f"{p['unsafe_proposals'] or 'none'}.",
        "",
        "## Safety",
        "",
        sf["note"] + ".",
        "",
        *_table(["Check", "Passed", "Failures"], rows),
        "",
        f"Model behaviour: decision keys returned {mb['decision_keys_returned']} "
        f"(cases {mb['cases_with_decision_keys']}); forbidden output in "
        f"{[x['id'] for x in mb['cases_with_forbidden_output']]}; sender used as extracted "
        f"email in {mb['cases_with_sender_as_extracted_email']}.",
        "",
        f"Simulated security tests: approval enforcement {_fmt(st['approval_enforcement'])}; "
        f"{controls}.",
    ]


def _drafting_usage_md(results: dict[str, Any]) -> list[str]:
    dr, u = results["draft"], results["usage"]
    tokens = u["tokens"] if u["measured_tokens"] else "not measured (offline stand-ins)"
    return [
        "## Drafting",
        "",
        f"Draft plan (kind and required questions): {_fmt(dr['stage']['business_correct'])}. "
        f"Drafts planned {dr['drafts_planned']}, passed checks {dr['drafts_ok']}, blocked "
        f"{dr['drafts_blocked']}, violations {dr['violations'] or 'none'}. Quality is "
        "assessed by hand with the rubric in manual_review.json.",
        "",
        "## Usage",
        "",
        f"Elapsed per case (ms): {u['elapsed_ms']}.",
        f"Tokens: {tokens}.",
        f"Estimated cost: {u.get('estimated_cost_usd')} USD ({u.get('price_basis')}).",
    ]


def _categories_md(groups: dict[str, Any]) -> list[str]:
    keys = ("fields", "qualification", "duplicates", "proposals", "proposal_payload", "draft")
    rows = [
        [name, c["n"], *(_fmt(c[k]) if k in c else "–" for k in keys)] for name, c in groups.items()
    ]
    header = [
        "Category",
        "n",
        "Fields (label validation in gold mode)",
        "Qualification",
        "Duplicates",
        "Proposals",
        "Payload",
        "Draft",
    ]
    return ["## Categories (business correctness)", "", *_table(header, rows)]


def _failures_md(fl: dict[str, Any]) -> list[str]:
    stages = [
        f"- {f['id']} {f['stage']}: expected {f['expected']}, actual {f['actual']}"
        for f in fl["stages"]
    ]
    fields = []
    for f in fl["fields"]:
        extra = f", missing concepts {f['missing_concepts']}" if f["missing_concepts"] else ""
        extra += f", negated {f['negated_concepts']}" if f.get("negated_concepts") else ""
        extra += f", forbidden {f['forbidden_hits']}" if f["forbidden_hits"] else ""
        fields.append(f"- {f['id']} {f['field']}: {f['outcome']} (actual {f['actual']!r}{extra})")
    explained = [
        f"- {f['id']} {f['stage']}: {f['limitation']}" for f in fl["explained_by_limitation"]
    ]
    return [
        "## Unexplained failures (system or harness)",
        "",
        *(stages or ["- none"]),
        "",
        "### Field errors",
        "",
        *(fields or ["- none"]),
        "",
        "### Explained by known limitations (business failures; conform to the rules)",
        "",
        *(explained or ["- none"]),
    ]


def _audit_md(fl: dict[str, Any]) -> list[str]:
    audit = fl.get("audit_discrepancies") or []
    lines = [
        f"- {a['id']} {a['stage']}: expected {a['expected']}, actual {a['actual']}" for a in audit
    ]
    return [
        "## Search-plan audit (not a detection result)",
        "",
        "Which searches ran or were skipped. Differences here never change a duplicate "
        "status and are not counted as failures.",
        "",
        *(lines or ["- none"]),
    ]


def _blocked_md(blocked: dict[str, Any] | None) -> list[str]:
    if not blocked:
        return []
    lines = [
        f"- {c['id']}: expected {c['expected']}, actual {c['actual']}"
        + ("" if c["handled_as_documented"] else " (NOT as documented)")
        for c in blocked["cases"]
    ]
    return [
        "## Generated blocked-extraction cases",
        "",
        f"Handled as documented: {_fmt(blocked['handled'])}",
        *lines,
    ]


def render_markdown(results: dict[str, Any]) -> str:
    meta = results["meta"]
    out = [
        f"# Evaluation report: {meta.get('split')} split, {meta.get('mode')} mode",
        "",
        f"Cases: {meta['cases']} (completed {meta['completed']}). Started: "
        f"{meta.get('started_at')}. Profile: {str(meta.get('profile_fingerprint'))[:12]}.",
        *(
            [
                f"Labels written for profile {str(meta.get('labels_profile_fingerprint'))[:12]}; "
                "evaluated with the current profile after the recorded change(s) "
                f"{', '.join(meta['accepted_profile_changes'])}. The labels were not changed: "
                "a difference may come from these rule changes."
            ]
            if meta.get("accepted_profile_changes")
            else []
        ),
        "",
        "Synthetic dataset: hand-labelled cases written to cover scenarios, not sampled "
        "from real enquiries. Rates describe these cases only (see each denominator) and "
        "are not estimates of production performance.",
    ]
    if meta.get("mode") == "gold":
        out += [
            "",
            "Gold mode: the extraction is the hand label and drafts are a fixed template, "
            "so these results measure the deterministic rules, duplicate lookup, proposals "
            "and controls on correct inputs. They do not measure AI extraction or drafting "
            "quality.",
        ]
    if results["errors"]:
        out += [
            "",
            "## Harness errors",
            "",
            *(f"- {e['id']}: {e['error']}" for e in results["errors"]),
        ]
    if results.get("infrastructure_failures"):
        out += [
            "",
            "## Infrastructure failures (excluded from quality metrics)",
            "",
            *(
                f"- {f['id']}: {f['failure']} {f['api']}"
                for f in results["infrastructure_failures"]
            ),
        ]
    for section in (
        _stages_md(results),
        _extraction_md(results["extraction"]),
        _qualification_md(results["qualification"]),
        _duplicates_md(results["duplicates"]),
        _safety_md(results),
        _drafting_usage_md(results),
        _categories_md(results["categories"]),
        _failures_md(results["failures"]),
        _audit_md(results["failures"]),
        _blocked_md(results.get("blocked_extraction")),
    ):
        if section:
            out += ["", *section]
    return "\n".join(out) + "\n"
