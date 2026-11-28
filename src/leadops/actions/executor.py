"""Executor: runs approved CRM actions through the write-mode CRM server.

Every execution and retry is started by a named person (the claim records them as the
actor); nothing here runs on its own, approves anything or retries automatically.

execute(row_id, requested_by):
1. Claim the action atomically (one winner). The claim needs a valid human grant, attempts
   left and, for a task, a succeeded Lead action.
2. Call the server's write tool with the execution ID, claim token and payload hash.
3. Settle the action from the execution row the server wrote, not from the tool's
   reply. A refusal (nothing consumed) is voided: back to approved for transient
   reasons, needs_review otherwise. If the call failed or its reply was lost, the
   execution is voided when the server never consumed it (the void proves no write
   can happen); if it was consumed, the recorded outcome is used, and without one the
   action becomes outcome_unknown.

Action statuses after an attempt:
- succeeded: the record exists.
- failed: Salesforce rejected the create; nothing was written (never retried
  automatically). DUPLICATE_VALUE and key_exists failures are reconciled.
- not_sent: consumed, but the gate sent nothing because it could not finish its
  checks. A person may allow a retry or abandon it.
- outcome_unknown: the create may have been applied. Reconcile before anything else.
- needs_review: CRM data changed or is ambiguous, or the request was refused for a
  reason a retry cannot fix. The old payload is not retried; a person reviews it or
  makes a new proposal.

reconcile(row_id) asks the server what Salesforce holds under the action's key:
absent (outcome_unknown becomes retry_allowed while attempts remain), match (the
approved fields equal the record's, so succeeded), differs or multiple (needs_review).
A failed lookup changes nothing and is never read as absence.

allow_retry(row_id, decided_by) moves not_sent, or a failure Salesforce reports as
temporary, to retry_allowed. The retry itself is another execute() by a person, with
a valid grant and at most three attempts in total.

A Lead that succeeded is never rolled back when its Task fails; they are separate
actions with separate outcomes.
"""

import logging
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Protocol

from mcp import ClientSession

from leadops.actions import store
from leadops.actions.authorization import Reviewer
from leadops.actions.gate import ExecutionResult, ReconcileResult

logger = logging.getLogger(__name__)

TOOLS = {
    "crm.create_lead": "create_lead",
    "crm.create_followup_task": "create_followup_task",
    "mail.create_reply_draft": "create_reply_draft",
}
RECORD_PREFIXES = {"crm.create_lead": "00Q", "crm.create_followup_task": "00T"}
# Gmail draft IDs (for example r-1234567890123456789).
_DRAFT_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")

# Refusals that may clear without changing the action; the claim is voided back to the
# status it came from. Any other refusal needs a person.
TRANSIENT_REFUSALS = frozenset(
    {"crm_unavailable", "store_unavailable", "expired", "key_field_not_unique", "gmail_unavailable"}
)
# Gate results that mean CRM data changed or a retry would send the same problem again.
REVIEW_CODES = frozenset(
    {"crm_changed", "target_missing", "target_ambiguous", "invalid_fields", "message_missing"}
)
# Failures that say a record with the action's key may already exist.
# draft_exists: a reply draft with the action's key is already in the Gmail thread.
KEY_CONFLICT_CODES = frozenset({"DUPLICATE_VALUE", "key_exists", "draft_exists"})
# Salesforce failures that are temporary; a person may allow a retry. Validation and
# duplicate-rule failures are permanent and never retried.
RETRYABLE_FAILURES = frozenset({"REQUEST_LIMIT_EXCEEDED", "UNABLE_TO_LOCK_ROW"})

DEFAULT_STALE_AFTER = timedelta(minutes=5)
TOOL_TIMEOUT = timedelta(seconds=60)


class ToolCallFailed(Exception):
    """The tool reported an error or returned no usable result."""


class WriteTools(Protocol):
    async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]: ...


class McpWriteTools:
    """WriteTools over a client session to a write-mode crm server."""

    def __init__(self, session: ClientSession, timeout: timedelta = TOOL_TIMEOUT) -> None:
        self._session = session
        self._timeout = timeout

    async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        result = await self._session.call_tool(name, arguments, read_timeout_seconds=self._timeout)
        if result.isError or not isinstance(result.structuredContent, dict):
            raise ToolCallFailed(name)
        return result.structuredContent


@dataclass(frozen=True)
class Report:
    """What happened to one action: its status afterwards and a fixed code."""

    row_id: int
    status: str
    code: str | None = None
    record_id: str | None = None
    attempt: int | None = None


class Executor:
    def __init__(
        self,
        conn: sqlite3.Connection,
        tools: WriteTools | None,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        stale_after: timedelta = DEFAULT_STALE_AFTER,
    ) -> None:
        self._conn = conn
        self._tools = tools
        self._clock = clock
        self._stale_after = stale_after

    # Execution

    async def execute(self, row_id: int, requested_by: Reviewer) -> Report:
        """Run one attempt of an approved or retry_allowed action, started by a person."""
        action = store.get_action(self._conn, row_id)
        if action.kind not in TOOLS:
            return self._report(row_id, "unknown_kind")
        tools = self._write_tools()
        try:
            claim = store.claim(
                self._conn, row_id, now=self._clock(), actor=f"human:{requested_by.reviewer_id}"
            )
        except store.StateConflict:
            return self._report(row_id, "not_claimable")
        arguments = {
            "execution_id": claim.execution_id,
            "claim_token": claim.token,
            "payload_hash": action.payload_hash,
        }
        try:
            reply = await tools.call(TOOLS[action.kind], arguments)
            result = ExecutionResult.model_validate(reply)
        except Exception as exc:
            logger.warning("Write tool call failed: %s", type(exc).__name__)
            return self._settle(claim.execution_id, "tool_call_failed")
        if result.status == "refused":
            return self._refused(claim.execution_id, result.code or "refused")
        return self._settle(claim.execution_id, "outcome_not_recorded")

    def _refused(self, execution_id: str, code: str) -> Report:
        transient = code in TRANSIENT_REFUSALS
        voided = store.void(
            self._conn,
            execution_id,
            now=self._clock(),
            to_status=None if transient else "needs_review",
            error_code=code,
        )
        if not voided:
            # Consumed by another call after all; its recorded outcome decides.
            return self._settle(execution_id, "outcome_not_recorded")
        return self._report(self._row_of(execution_id), code)

    def _settle(self, execution_id: str, missing_code: str) -> Report:
        """Set the action's status from its execution row (the server's record)."""
        row_id, attempt, consumed, voided, outcome, record_id, code = self._execution(execution_id)
        if voided:
            return self._report(row_id, "claim_voided")
        if not consumed:
            if store.void(self._conn, execution_id, now=self._clock(), error_code=missing_code):
                # The void proves the server can no longer consume this attempt.
                return self._report(row_id, missing_code)
            row_id, attempt, consumed, voided, outcome, record_id, code = self._execution(
                execution_id
            )
        kind = store.get_action(self._conn, row_id).kind
        status, code = _status_for(kind, outcome, code)
        if status == "succeeded" and not _record_of(kind, record_id):
            status, code = "outcome_unknown", "record_mismatch"
        if status == "outcome_unknown" and outcome is None:
            code = missing_code
        return self._move(
            row_id,
            status,
            code,
            record_id if status == "succeeded" else None,
            expected=("executing",),
        )

    # Recovery

    def recover_stale(self) -> list[Report]:
        """Settle executions claimed longer ago than stale_after (crash recovery).

        An unconsumed execution is voided; a consumed one takes its recorded outcome or
        becomes outcome_unknown. Nothing is retried.
        """
        cutoff = store.timestamp(self._clock() - self._stale_after)
        stale = self._conn.execute(
            """SELECT e.execution_id FROM executions e
               JOIN actions a ON a.row_id = e.action_row AND a.attempts = e.attempt
               WHERE a.status = 'executing' AND e.voided_at IS NULL AND e.claimed_at < ?
               ORDER BY e.claimed_at""",
            (cutoff,),
        ).fetchall()
        return [self._settle(execution_id, "stale_execution") for (execution_id,) in stale]

    # Reconciliation

    async def reconcile(self, row_id: int) -> Report:
        """Compare Salesforce with an uncertain or key-conflicting action, before any retry."""
        action = store.get_action(self._conn, row_id)
        if not (
            action.status == "outcome_unknown"
            or (action.status == "failed" and action.error_code in KEY_CONFLICT_CODES)
        ):
            return self._report(row_id, "not_reconcilable")
        tools = self._write_tools()
        try:
            reply = await tools.call(
                "reconcile_action", {"action_row": row_id, "payload_hash": action.payload_hash}
            )
            result = ReconcileResult.model_validate(reply)
        except Exception as exc:
            logger.warning("Reconcile tool call failed: %s", type(exc).__name__)
            return self._report(row_id, "lookup_failed")
        if result.status == "refused":
            return self._report(row_id, "lookup_failed")
        if result.status == "match":
            if not _record_of(action.kind, result.record_id):
                return self._move(row_id, "needs_review", "record_mismatch")
            return self._move(row_id, "succeeded", None, result.record_id)
        if result.status == "differs":
            return self._move(row_id, "needs_review", "record_differs", result.record_id)
        if result.status == "multiple":
            return self._move(row_id, "needs_review", "multiple_records")
        # absent
        if action.status == "failed":
            # Salesforce said the key was taken, but no record holds it now.
            return self._move(row_id, "needs_review", "key_not_found")
        if action.attempts >= store.MAX_ATTEMPTS:
            return self._move(row_id, "needs_review", "attempts_exhausted")
        return self._move(row_id, "retry_allowed", "record_absent")

    # Human decisions

    def allow_retry(self, row_id: int, decided_by: Reviewer) -> Report:
        """A person allows another attempt of a not_sent or temporarily failed action."""
        action = store.get_action(self._conn, row_id)
        retryable = action.status == "not_sent" or (
            action.status == "failed" and action.error_code in RETRYABLE_FAILURES
        )
        if not retryable or action.attempts >= store.MAX_ATTEMPTS:
            return self._report(row_id, "retry_not_allowed")
        return self._move(
            row_id,
            "retry_allowed",
            action.error_code,
            actor=f"human:{decided_by.reviewer_id}",
            expected=(action.status,),
        )

    # Helpers

    def _write_tools(self) -> WriteTools:
        # Recovery and retry decisions need no server; execution and reconciliation do.
        if self._tools is None:
            raise RuntimeError("This executor has no write tools")
        return self._tools

    def _execution(self, execution_id: str) -> tuple:
        return self._conn.execute(
            """SELECT action_row, attempt, consumed_at IS NOT NULL, voided_at IS NOT NULL,
                   outcome, sf_record_id, sf_error_code
               FROM executions WHERE execution_id = ?""",
            (execution_id,),
        ).fetchone()

    def _row_of(self, execution_id: str) -> int:
        return self._execution(execution_id)[0]

    def _move(
        self,
        row_id: int,
        status: store.Status,
        code: str | None,
        record_id: str | None = None,
        *,
        actor: str = "executor",
        expected: tuple[str, ...] | None = None,
    ) -> Report:
        current = store.get_action(self._conn, row_id).status
        try:
            store.transition(
                self._conn,
                row_id,
                expected or (current,),
                status,
                actor=actor,
                now=self._clock(),
                error_code=code,
                external_id=record_id if status == "succeeded" else None,
            )
        except (store.StateConflict, sqlite3.IntegrityError):
            # Another process settled the action first; report what it is now.
            return self._report(row_id, code)
        return self._report(row_id, code, record_id)

    def _report(self, row_id: int, code: str | None, record_id: str | None = None) -> Report:
        action = store.get_action(self._conn, row_id)
        report = Report(
            row_id,
            action.status,
            code,
            record_id or action.external_id,
            action.attempts or None,
        )
        logger.info(
            "Action %s: status=%s code=%s attempt=%s",
            row_id,
            report.status,
            report.code,
            report.attempt,
        )
        return report


def _record_of(kind: str, record_id: str | None) -> bool:
    if not record_id:
        return False
    if kind in RECORD_PREFIXES:
        return record_id.startswith(RECORD_PREFIXES[kind])
    return bool(_DRAFT_ID.fullmatch(record_id))


def _status_for(
    kind: str, outcome: str | None, code: str | None
) -> tuple[store.Status, str | None]:
    """The action status for a consumed execution's recorded outcome."""
    if outcome is None or outcome == "unknown":
        return "outcome_unknown", code
    if outcome == "succeeded":
        return ("succeeded", None) if code is None else ("outcome_unknown", code)
    if outcome == "failed":
        return "failed", code
    # not_sent: the gate sent nothing.
    if code in KEY_CONFLICT_CODES:
        return "failed", code
    if code in REVIEW_CODES:
        return "needs_review", code
    return "not_sent", code
