"""Model usage, estimated AI cost and operational metrics.

Usage and prices are shared by the application (real processing, stored with each
enquiry) and the evaluation (the cost of a run), so both sum tokens and price them the
same way. Every number read from the store is measured; cost is an estimate from
measured tokens and the dated prices below. Records without measurements (from before
measurements were stored, or attempts that failed before any model answered) are never
counted as zero: they are left out of averages and totals, and the coverage says how
many were measured.
"""

import logging
import sqlite3
import statistics
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Protocol

logger = logging.getLogger(__name__)

# USD per million tokens, standard Claude API rates for prompts up to 100,000 tokens.
# Source: Anthropic's Claude API pricing page, checked 2026-11-26. Thinking tokens are
# billed as output tokens. A model missing here gets no cost estimate, never a guess.
PRICES_CHECKED = "2026-11-26"
PRICES_PER_MTOK: dict[str, tuple[float, float]] = {"claude-haiku-5-5": (0.10, 0.50)}
PRICE_BASIS = (
    f"USD per million tokens (Claude API pricing page, checked {PRICES_CHECKED}): "
    + ", ".join(
        f"{model} {p_in} input / {p_out} output" for model, (p_in, p_out) in PRICES_PER_MTOK.items()
    )
)


def token_cost(model: str | None, input_tokens: int, output_tokens: int) -> float | None:
    """Estimated USD for the given tokens of one model; None when it has no price."""
    if model not in PRICES_PER_MTOK:
        return None
    price_in, price_out = PRICES_PER_MTOK[model]
    return (input_tokens * price_in + output_tokens * price_out) / 1_000_000


# --- Usage of one processing attempt ----------------------------------------------


class _Call(Protocol):
    model: str | None
    input_tokens: int | None
    output_tokens: int | None


@dataclass(frozen=True)
class StageUsage:
    """The model calls of one stage (extraction or drafting) in one processing attempt.
    Tokens are summed over the calls that reported them; a call without token counts
    (a request that failed before the model answered) is counted as untracked."""

    calls: int = 0
    input_tokens: int | None = None
    output_tokens: int | None = None
    untracked_calls: int = 0
    model: str | None = None


def stage_usage(calls: Sequence[_Call]) -> StageUsage:
    inputs = [call.input_tokens for call in calls if call.input_tokens is not None]
    outputs = [call.output_tokens for call in calls if call.output_tokens is not None]
    models = sorted({call.model for call in calls if call.model})
    return StageUsage(
        calls=len(calls),
        input_tokens=sum(inputs) if inputs else None,
        output_tokens=sum(outputs) if outputs else None,
        untracked_calls=sum(
            1 for call in calls if call.input_tokens is None and call.output_tokens is None
        ),
        model=models[0] if len(models) == 1 else None,
    )


@dataclass(frozen=True)
class ProcessingUsage:
    """What one processing attempt of an enquiry used. processing_ms is the wall time
    from fetching the message to the pipeline's result (no human time), when measured."""

    processing_ms: float | None
    extraction: StageUsage = field(default_factory=StageUsage)
    drafting: StageUsage = field(default_factory=StageUsage)


def processing_usage(result: Any, processing_ms: float | None) -> ProcessingUsage | None:
    """The usage of a pipeline result, or None if it cannot be read. Never raises:
    monitoring must not stop an enquiry from being recorded."""
    try:
        drafting = getattr(result.drafting, "attempts", ()) or ()
        ms = None if processing_ms is None else max(0.0, float(processing_ms))
        return ProcessingUsage(ms, stage_usage(result.extraction.attempts), stage_usage(drafting))
    except Exception:  # noqa: BLE001 - measurement must never fail the workflow
        logger.warning("Processing usage could not be read; the enquiry is recorded without it")
        return None


# --- Operational metrics read from the store ---------------------------------------

# Action statuses grouped into the outcomes people care about. Superseded versions (an
# edited reply's earlier text) are not outcomes and are left out.
OUTCOMES: dict[str, tuple[str, ...]] = {
    "succeeded": ("succeeded",),
    "failed": ("failed", "not_sent", "retry_allowed"),
    "blocked": ("needs_review",),
    "uncertain": ("outcome_unknown",),
    "declined": ("rejected",),
    "pending": ("proposed", "approved", "expired", "executing"),
}
ACTION_KINDS = ("crm.create_lead", "crm.create_followup_task", "mail.create_reply_draft")
WINDOW_DAYS = 30


@dataclass(frozen=True)
class Latency:
    measured: int
    mean_ms: float | None
    median_ms: float | None


@dataclass(frozen=True)
class Cost:
    enquiries: int  # enquiries in the window
    fully_measured: int  # every processing attempt measured
    partly_measured: int  # some attempts measured
    unmeasured: int  # no attempt measured
    input_tokens: int
    output_tokens: int
    untracked_calls: int
    estimated_cost_usd: float | None  # over measured, priced enquiries; None when none
    cost_per_enquiry_usd: float | None
    priced_enquiries: int
    unpriced_enquiries: int  # measured, but a model without a price

    @property
    def partial(self) -> bool:
        return self.fully_measured < self.enquiries or self.unpriced_enquiries > 0


@dataclass(frozen=True)
class WindowMetrics:
    since: str | None  # None for all time
    processed: int
    retrying: int
    given_up: int
    latency: Latency
    cost: Cost
    actions: dict[str, dict[str, int]]
    extraction_blocked: int
    ai_drafts_blocked: int


@dataclass(frozen=True)
class OperationalMetrics:
    generated_at: str
    price_basis: str
    all_time: WindowMetrics
    last_30_days: WindowMetrics


def operational_metrics(
    conn: sqlite3.Connection, now: datetime, max_attempts: int
) -> OperationalMetrics:
    from leadops.actions.store import timestamp

    since = timestamp(now - timedelta(days=WINDOW_DAYS))
    return OperationalMetrics(
        generated_at=timestamp(now),
        price_basis=PRICE_BASIS,
        all_time=_window(conn, None, max_attempts),
        last_30_days=_window(conn, since, max_attempts),
    )


def _window(conn: sqlite3.Connection, since: str | None, max_attempts: int) -> WindowMetrics:
    where, args = ("WHERE processed_at >= ?", (since,)) if since else ("", ())
    rows = conn.execute(
        f"""SELECT processing_status, attempts, processing_ms, measured_attempts,
                   extraction_input_tokens, extraction_output_tokens, extraction_model,
                   drafting_input_tokens, drafting_output_tokens, drafting_model,
                   untracked_calls, extraction_status
            FROM enquiries {where}""",
        args,
    ).fetchall()
    processed = sum(1 for row in rows if row[0] == "processed")
    retrying = sum(1 for row in rows if row[0] == "failed" and row[1] < max_attempts)
    given_up = sum(1 for row in rows if row[0] == "failed" and row[1] >= max_attempts)

    timings = [row[2] for row in rows if row[0] == "processed" and row[2] is not None]
    latency = Latency(
        measured=len(timings),
        mean_ms=statistics.fmean(timings) if timings else None,
        median_ms=statistics.median(timings) if timings else None,
    )

    full = partly = none = untracked = priced = unpriced = 0
    tokens_in = tokens_out = 0
    total = 0.0
    for row in rows:
        attempts, measured = row[1], row[3]
        if measured <= 0:
            none += 1
            continue
        if measured >= attempts:
            full += 1
        else:
            partly += 1
        untracked += row[10]
        tokens_in += row[4] + row[7]
        tokens_out += row[5] + row[8]
        costs = [
            token_cost(model, t_in, t_out) if (t_in or t_out) else 0.0
            for model, t_in, t_out in ((row[6], row[4], row[5]), (row[9], row[7], row[8]))
        ]
        if any(cost is None for cost in costs):
            unpriced += 1
            continue
        priced += 1
        total += sum(cost for cost in costs if cost is not None)
    cost = Cost(
        enquiries=len(rows),
        fully_measured=full,
        partly_measured=partly,
        unmeasured=none,
        input_tokens=tokens_in,
        output_tokens=tokens_out,
        untracked_calls=untracked,
        estimated_cost_usd=total if priced else None,
        cost_per_enquiry_usd=total / priced if priced else None,
        priced_enquiries=priced,
        unpriced_enquiries=unpriced,
    )

    action_where, action_args = ("AND created_at >= ?", (since,)) if since else ("", ())
    counts = group_outcomes(
        conn.execute(
            f"""SELECT kind, status, count(*) FROM actions
                WHERE status != 'superseded' {action_where} GROUP BY kind, status""",
            action_args,
        ).fetchall()
    )

    extraction_blocked = sum(1 for row in rows if row[11] == "blocked")
    context_where = "WHERE created_at >= ? AND " if since else "WHERE "
    (drafts_blocked,) = conn.execute(
        f"SELECT count(*) FROM reply_contexts {context_where}ai_draft_status = 'blocked'",
        (since,) if since else (),
    ).fetchone()
    return WindowMetrics(
        since=since,
        processed=processed,
        retrying=retrying,
        given_up=given_up,
        latency=latency,
        cost=cost,
        actions=counts,
        extraction_blocked=extraction_blocked,
        ai_drafts_blocked=drafts_blocked,
    )


def group_outcomes(rows: Sequence[tuple[str, str, int]]) -> dict[str, dict[str, int]]:
    """(kind, status, count) rows as outcome counts per action kind. A status outside
    OUTCOMES (superseded) and an unknown kind are left out."""
    counts = {kind: dict.fromkeys(OUTCOMES, 0) for kind in ACTION_KINDS}
    for kind, status, count in rows:
        for outcome, statuses in OUTCOMES.items():
            if status in statuses and kind in counts:
                counts[kind][outcome] += count
    return counts


def usage_columns(usage: ProcessingUsage | None) -> dict[str, Any]:
    """The values one processing attempt adds to the enquiry's stored usage."""
    if usage is None:
        return {
            "processing_ms": None,
            "measured_attempts": 0,
            "extraction_input_tokens": 0,
            "extraction_output_tokens": 0,
            "drafting_input_tokens": 0,
            "drafting_output_tokens": 0,
            "untracked_calls": 0,
            "extraction_model": None,
            "drafting_model": None,
        }
    e, d = usage.extraction, usage.drafting
    return {
        "processing_ms": usage.processing_ms,
        "measured_attempts": 1,
        "extraction_input_tokens": e.input_tokens or 0,
        "extraction_output_tokens": e.output_tokens or 0,
        "drafting_input_tokens": d.input_tokens or 0,
        "drafting_output_tokens": d.output_tokens or 0,
        "untracked_calls": e.untracked_calls + d.untracked_calls,
        "extraction_model": e.model,
        "drafting_model": d.model,
    }
