"""Enquiry records: what the application keeps about each processed Gmail message.

Kept, per Gmail message:
- identity and envelope: Gmail ID, thread ID, sender (the From value, at most 320
  characters), subject (at most 300 characters, longer subjects are shortened) and the
  received time;
- the outcome of processing as fixed codes: extraction status and block reason,
  classification and its reason, missing essentials, priority and the rule's reason
  for it (service fit, urgency reason, and the matched profile phrase or number of
  days), duplicate status and reason, recommended actions, and why no Lead or Task was
  proposed;
- a short summary from the validated extraction: contact name, company, intent, the
  intent detail (at most 200 characters, as validated) and the offered services the
  rules matched.
Never kept here: the email body, the extracted requirements, timeline, team size or
email address, or anything read from the CRM. A reply's context and checked draft are
kept by leadops.replies (reply_contexts and the reply action); the text of a draft that
failed its checks is never kept anywhere.

Proposed actions are linked to their enquiry by actions.enquiry_id = gmail_id.

A message whose processing raised an error is recorded as failed with the error's
class name only and is tried again by later syncs, at most MAX_PROCESSING_ATTEMPTS
times in all.

A blocked extraction is handled by disposition():
- processed (permanent; shown for manual review): a refusal, an enquiry too long for
  the model, no usable details, a request the API rejected as invalid (client errors
  other than 404), and output that stayed unusable because it was too long or the
  input exceeded the context window;
- retry (temporary; recorded as a failed attempt and tried again by later syncs, at
  most MAX_PROCESSING_ATTEMPTS in all): rate limiting, server errors, timeouts,
  connection failures, unparseable API responses, and output that stayed unusable for
  another reason (no text, invalid JSON, not an object, unexpected stop);
- configuration (authentication failure or an unknown model, 401, 403 or 404): nothing
  is recorded for the message, so fixing the configuration does not cost it attempts;
  a sync stops at the first one.
"""

import json
import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from leadops import metrics, replies
from leadops.actions import store
from leadops.actions.proposals import (
    ProposalPlan,
    StoredProposals,
    build_proposals,
    store_proposals,
)
from leadops.integrations.gmail_adapter import RawEmail
from leadops.pipeline import EnquiryResult

MAX_PROCESSING_ATTEMPTS = 3
MAX_SENDER_LENGTH = 320
MAX_SUBJECT_LENGTH = 300
PROPOSER = "proposer"

_TEMPORARY_API_FAILURES = frozenset(
    {"rate_limited", "server_error", "timeout", "connection", "invalid_response"}
)
_CONFIGURATION_STATUS = frozenset({401, 403, 404})
# Unusable output that the same input will produce again: the larger output budget
# was already used, or the input does not fit the model.
_PERMANENT_UNUSABLE = frozenset({"max_tokens", "context_window"})

DispositionKind = Literal["processed", "retry", "configuration"]
# Runs first inside the recording transaction; raising aborts the whole write.
Guard = Callable[[sqlite3.Connection], None]


@dataclass(frozen=True)
class Disposition:
    kind: DispositionKind
    code: str | None = None


@dataclass(frozen=True)
class Recorded:
    plan: ProposalPlan
    stored: StoredProposals
    disposition: Disposition


def disposition(result: EnquiryResult) -> Disposition:
    """Whether a processed enquiry is final, worth another attempt, or a sign of a
    configuration problem; see the module docstring. Only blocked extractions can be
    anything but processed."""
    extraction = result.extraction
    if extraction.block_reason == "api_error":
        last = extraction.attempts[-1] if extraction.attempts else None
        failure = last.api_failure if last is not None else None
        status = last.status_code if last is not None else None
        if failure == "authentication" or (failure == "client_error" and status == 404):
            return Disposition("configuration", f"model_{failure}_{status}")
        if failure in _TEMPORARY_API_FAILURES:
            return Disposition("retry", f"model_{failure}")
        return Disposition("processed")
    if extraction.block_reason == "attempts_exhausted":
        kinds = {record.unusable_kind for record in extraction.attempts}
        if kinds & _PERMANENT_UNUSABLE:
            return Disposition("processed")
        last_kind = extraction.attempts[-1].unusable_kind if extraction.attempts else None
        return Disposition("retry", f"model_output_{last_kind or 'unusable'}")
    return Disposition("processed")


@dataclass(frozen=True)
class EnquiryRecord:
    gmail_id: str
    thread_id: str | None
    sender: str | None
    subject: str | None
    received_at: str | None
    processing_status: str
    attempts: int
    error_code: str | None
    extraction_status: str | None
    block_reason: str | None
    contact_name: str | None
    company: str | None
    intent: str | None
    summary: str | None
    services: tuple[str, ...]
    classification: str | None
    classification_reason: str | None
    missing: tuple[str, ...]
    priority: str | None
    duplicate_status: str | None
    duplicate_reason: str | None
    recommendations: tuple[str, ...]
    lead_skip: str | None
    task_skip: str | None
    sync_run_id: int | None
    first_seen_at: str
    processed_at: str
    priority_reason: str | None
    service_fit: str | None
    urgency_reason: str | None
    urgency_phrase: str | None
    urgency_days: int | None


_COLUMNS = (
    "gmail_id, thread_id, sender, subject, received_at, processing_status, attempts, "
    "error_code, extraction_status, block_reason, contact_name, company, intent, summary, "
    "services, classification, classification_reason, missing, priority, duplicate_status, "
    "duplicate_reason, recommendations, lead_skip, task_skip, sync_run_id, first_seen_at, "
    "processed_at, priority_reason, service_fit, urgency_reason, urgency_phrase, urgency_days"
)
_LIST_COLUMNS = {"services", "missing", "recommendations"}


def _record(row: tuple) -> EnquiryRecord:
    names = [name.strip() for name in _COLUMNS.split(",")]
    values = {
        name: tuple(json.loads(value)) if name in _LIST_COLUMNS else value
        for name, value in zip(names, row, strict=True)
    }
    return EnquiryRecord(**values)


def _shorten(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def outcome_fields(result: EnquiryResult, raw: RawEmail, plan: ProposalPlan) -> dict:
    """The stored columns for a processed enquiry; no body text and no CRM data."""
    extraction = result.extraction
    details = extraction.result.details if extraction.result is not None else None
    qualification = result.qualification
    duplicates = result.duplicates
    services: list[str] = []
    if qualification is not None:
        for match in qualification.service_matches:
            if match.scope == "offered" and match.service not in services:
                services.append(match.service)
    return {
        "thread_id": raw.thread_id,
        "sender": _shorten(raw.from_address, MAX_SENDER_LENGTH),
        "subject": _shorten(raw.subject, MAX_SUBJECT_LENGTH),
        "received_at": store.timestamp(raw.received_at),
        "extraction_status": extraction.status,
        "block_reason": extraction.block_reason,
        "contact_name": details.contact_name if details else None,
        "company": details.company_name if details else None,
        "intent": details.intent if details else None,
        "summary": details.intent_detail if details else None,
        "services": json.dumps(services),
        "classification": qualification.classification if qualification else None,
        "classification_reason": qualification.reason if qualification else None,
        "missing": json.dumps(list(qualification.missing) if qualification else []),
        "priority": qualification.priority if qualification else None,
        "priority_reason": qualification.priority_reason if qualification else None,
        "service_fit": qualification.service_fit if qualification else None,
        "urgency_reason": qualification.urgency.reason if qualification else None,
        "urgency_phrase": qualification.urgency.phrase if qualification else None,
        "urgency_days": qualification.urgency.days if qualification else None,
        "duplicate_status": duplicates.status if duplicates else None,
        "duplicate_reason": duplicates.reason if duplicates else None,
        "recommendations": json.dumps(list(result.recommendations.actions)),
        "lead_skip": plan.lead_skip,
        "task_skip": plan.task_skip,
    }


def process_and_record(
    conn: sqlite3.Connection,
    result: EnquiryResult,
    raw: RawEmail,
    *,
    now: datetime,
    run_id: int | None = None,
    guard: Guard | None = None,
    processing_ms: float | None = None,
) -> Recorded:
    """Store the proposed actions of a processed enquiry and its record, atomically.

    The attempt's model usage (tokens per stage, from the result) and processing_ms (the
    wall time the caller measured, if any) are added to the enquiry's measurements in
    the same write; reading them never stops the record from being written.

    Everything is written in one transaction, which first runs guard (if given): the
    proposals, the reply context and reply proposal (processed enquiries only), and the
    processed record, or a failed attempt for a retry disposition.
    If the guard raises, nothing is written. A configuration disposition writes nothing;
    a blocked extraction never has proposals. Nothing is approved or executed.
    """
    if raw.gmail_id != result.gmail_id:
        raise ValueError("the processed result belongs to another message")
    plan = build_proposals(result, raw)
    decided = disposition(result)
    if decided.kind == "configuration":
        return Recorded(plan, StoredProposals(None, None, False), decided)
    with store.transaction(conn):
        if guard is not None:
            guard(conn)
        stored = store_proposals(conn=conn, plan=plan, actor=PROPOSER, now=now)
        usage = metrics.processing_usage(result, processing_ms)
        if decided.kind == "retry":
            _write_failure(
                conn,
                raw.gmail_id,
                decided.code or "retry",
                now=now,
                run_id=run_id,
                raw=raw,
                usage=usage,
            )
        else:
            _record_processed(conn, outcome_fields(result, raw, plan), raw, now, run_id, usage)
            reply = replies.build_reply_plan(result, raw, now=now)
            if reply is not None:
                replies.store_reply_plan(conn, reply, actor=PROPOSER, now=now)
    return Recorded(plan, stored, decided)


def _record_processed(
    conn: sqlite3.Connection,
    fields: dict,
    raw: RawEmail,
    now: datetime,
    run_id: int | None,
    usage: metrics.ProcessingUsage | None = None,
) -> None:
    at = store.timestamp(now)
    measured = metrics.usage_columns(usage)
    names = list(fields)
    conn.execute(
        f"""INSERT INTO enquiries (gmail_id, {", ".join(names)}, {", ".join(measured)},
                processing_status, attempts, error_code, sync_run_id, first_seen_at,
                processed_at)
            VALUES (?, {", ".join("?" for _ in names)}, {", ".join("?" for _ in measured)},
                'processed', 1, NULL, ?, ?, ?)
            ON CONFLICT (gmail_id) DO UPDATE SET
                {", ".join(f"{name} = excluded.{name}" for name in names)},
                {_USAGE_UPDATE},
                processing_status = 'processed', attempts = attempts + 1,
                error_code = NULL, sync_run_id = excluded.sync_run_id,
                processed_at = excluded.processed_at""",
        (raw.gmail_id, *fields.values(), *measured.values(), run_id, at, at),
    )


# One more attempt: its token counts are added, its wall time replaces the last one
# (None when it was not measured), and a model name is kept until a newer one is known.
_USAGE_SUMS = (
    "measured_attempts",
    "extraction_input_tokens",
    "extraction_output_tokens",
    "drafting_input_tokens",
    "drafting_output_tokens",
    "untracked_calls",
)
_USAGE_UPDATE = ", ".join(
    [
        "processing_ms = excluded.processing_ms",
        *(f"{name} = {name} + excluded.{name}" for name in _USAGE_SUMS),
        "extraction_model = coalesce(excluded.extraction_model, extraction_model)",
        "drafting_model = coalesce(excluded.drafting_model, drafting_model)",
    ]
)


def record_failure(
    conn: sqlite3.Connection,
    gmail_id: str,
    error_code: str,
    *,
    now: datetime,
    run_id: int | None = None,
    raw: RawEmail | None = None,
    guard: Guard | None = None,
) -> None:
    """Record a failed processing attempt (an error, or a temporary model failure).

    With the message given, its thread, sender, subject and received time are kept so
    the failure can be shown; otherwise earlier values stay. A processed record is never
    turned into a failure. guard (if given) runs first in the same transaction; if it
    raises, nothing is written. An attempt that failed before producing a result has no
    usage, so it is counted as an unmeasured attempt.
    """
    with store.transaction(conn):
        if guard is not None:
            guard(conn)
        _write_failure(conn, gmail_id, error_code, now=now, run_id=run_id, raw=raw)


def _write_failure(
    conn: sqlite3.Connection,
    gmail_id: str,
    error_code: str,
    *,
    now: datetime,
    run_id: int | None,
    raw: RawEmail | None,
    usage: metrics.ProcessingUsage | None = None,
) -> None:
    at = store.timestamp(now)
    measured = metrics.usage_columns(usage)
    envelope = (
        (
            raw.thread_id,
            _shorten(raw.from_address, MAX_SENDER_LENGTH),
            _shorten(raw.subject, MAX_SUBJECT_LENGTH),
            store.timestamp(raw.received_at),
        )
        if raw is not None
        else (None, None, None, None)
    )
    conn.execute(
        f"""INSERT INTO enquiries (gmail_id, thread_id, sender, subject, received_at,
               {", ".join(measured)}, processing_status, attempts, error_code,
               sync_run_id, first_seen_at, processed_at)
           VALUES (?, ?, ?, ?, ?, {", ".join("?" for _ in measured)}, 'failed', 1, ?, ?, ?, ?)
           ON CONFLICT (gmail_id) DO UPDATE SET
               thread_id = coalesce(excluded.thread_id, thread_id),
               sender = coalesce(excluded.sender, sender),
               subject = coalesce(excluded.subject, subject),
               received_at = coalesce(excluded.received_at, received_at),
               {_USAGE_UPDATE},
               attempts = attempts + 1, error_code = excluded.error_code,
               sync_run_id = excluded.sync_run_id, processed_at = excluded.processed_at
           WHERE processing_status = 'failed'""",
        (gmail_id, *envelope, *measured.values(), error_code[:64], run_id, at, at),
    )


def needs_processing(conn: sqlite3.Connection, gmail_ids: Iterable[str]) -> list[str]:
    """The given IDs, in order, that are neither processed nor out of attempts."""
    ids = list(dict.fromkeys(gmail_ids))
    if not ids:
        return []
    known = dict(
        (gmail_id, (status, attempts))
        for gmail_id, status, attempts in conn.execute(
            f"""SELECT gmail_id, processing_status, attempts FROM enquiries
                WHERE gmail_id IN ({", ".join("?" for _ in ids)})""",
            ids,
        )
    )
    return [
        gmail_id
        for gmail_id in ids
        if gmail_id not in known
        or (known[gmail_id][0] == "failed" and known[gmail_id][1] < MAX_PROCESSING_ATTEMPTS)
    ]


def get(conn: sqlite3.Connection, gmail_id: str) -> EnquiryRecord | None:
    row = conn.execute(
        f"SELECT {_COLUMNS} FROM enquiries WHERE gmail_id = ?", (gmail_id,)
    ).fetchone()
    return _record(row) if row is not None else None


def recent(conn: sqlite3.Connection, limit: int = 50) -> tuple[EnquiryRecord, ...]:
    """Newest first by received time (failed records without one last)."""
    rows = conn.execute(
        f"""SELECT {_COLUMNS} FROM enquiries
            ORDER BY received_at IS NULL, received_at DESC, gmail_id LIMIT ?""",
        (limit,),
    ).fetchall()
    return tuple(_record(row) for row in rows)
