"""Application operations shared by every interface (the command line and the web API).

Read operations:
- prepare(): bring stored state up to date before showing or changing it: approvals
  past their expiry are marked expired, and executions claimed too long ago are
  settled (voided if the server never consumed them, otherwise given their recorded
  outcome or outcome_unknown). Nothing is retried and nothing is sent to Salesforce.
- list_actions(): stored action rows, newest state, oldest row first.
- action_detail(): one action as a reviewer must see it before deciding: the exact
  Salesforce fields, the CRM evidence the proposal was based on, review flags, its
  dependency and the current valid approval.
- action_history(): the append-only status history of one action.
- overview(), enquiries(), enquiry() and activity(): what the screens show: counts by
  status, the stored enquiry records with their proposed actions, and the most recent
  status changes of all actions. Stored columns only, like list_actions.

Decisions and execution:
- approve(), reject(), revoke(): record a person's decision through the authorization
  service, bound to the full payload hash the person was shown.
- execute(): one attempt of an approved action, started by a person.
- reconcile(): compare Salesforce with an action whose outcome is uncertain or whose
  create met an existing key.
- allow_retry() and retry(): another attempt, only where the rules allow one.
Every one of them takes the full 64-character payload hash of the action as the
caller displayed it and refuses with hash_mismatch if it is not exactly the stored
hash, so a decision or attempt always concerns the verified action the person saw.
Execution and reconciliation open a write session only after that check, through the
open_tools factory the caller passes in; refusals before it start no CRM server. The
claim, the server-side gate and the settlement are the executor's and the CRM
server's, unchanged; nothing here runs automatically.

Results are typed values with fixed codes, never display text; each interface words
them for its own users. Errors are ServiceError with a fixed code.

Integrity: action_detail loads the action through the same verification as approval
and execution (load_verified_action): the stored canonical text must parse canonically,
hash to the stored hash and agree with the row, otherwise integrity_failure. The
approval shown is computed by the same valid-grant rule that claim and consume apply.
list_actions and action_history return stored columns without parsing envelopes; they
only display state and never feed a decision.
"""

import sqlite3
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from leadops import enquiries as enquiry_records
from leadops import sync
from leadops.actions import store
from leadops.actions.authorization import (
    AuthorizationError,
    AuthorizationService,
    Grant,
    Reviewer,
    check_presented_hash,
    load_verified_action,
)
from leadops.actions.envelope import LeadAction, LeadRef, RecordRef
from leadops.actions.executor import Executor, Report, WriteTools
from leadops.actions.gate import lead_fields

# Opens a write-mode CRM session for one execution or reconciliation.
OpenTools = Callable[[], AbstractAsyncContextManager[WriteTools]]

# Statuses list_actions leaves out unless closed actions are asked for.
CLOSED_STATUSES = ("superseded", "rejected")


class ServiceError(Exception):
    """An operation was refused; nothing was changed. code is a fixed reason code.

    status and error_code, when set, are the action's stored status and error code at
    the time of the refusal, so an interface can say why without reading again.
    """

    def __init__(
        self,
        code: str,
        row_id: int | None = None,
        *,
        status: str | None = None,
        error_code: str | None = None,
    ) -> None:
        target = f" for action row {row_id}" if row_id is not None else ""
        super().__init__(f"Refused{target}: {code}")
        self.code = code
        self.row_id = row_id
        self.status = status
        self.error_code = error_code


@dataclass(frozen=True)
class ActionSummary:
    row_id: int
    kind: str
    version: int
    status: str
    attempts: int
    depends_on: int | None
    enquiry_id: str
    payload_hash: str
    error_code: str | None
    external_id: str | None


@dataclass(frozen=True)
class TaskWho:
    """Who a Task is for.

    Either an existing Salesforce person record (record_id), or the Lead that a LeadOps
    action creates (lead_key, and lead_action_row: the newest stored action holding
    that key, None if no stored action holds it).
    """

    record_id: str | None
    lead_key: str | None
    lead_action_row: int | None


@dataclass(frozen=True)
class BasisSearchView:
    criterion: str
    value: str


@dataclass(frozen=True)
class ActionDetail:
    """One verified action and everything a reviewer must see before deciding.

    fields are the Salesforce fields the create writes, in a stable order; for a Task
    the WhoId is given separately in who, because for a new Lead it is only known once
    that Lead exists.
    """

    action: store.ActionRow
    sobject: Literal["Lead", "Task"]
    key_field: str
    key: str
    fields: tuple[tuple[str, str], ...]
    who: TaskWho | None
    allow_duplicate_save: bool | None
    duplicate_status: str
    candidate_ids: tuple[str, ...]
    searches: tuple[BasisSearchView, ...]
    review_flags: tuple[str, ...]
    dependency: ActionSummary | None
    grant: Grant | None


@dataclass(frozen=True)
class HistoryEvent:
    from_status: str | None
    to_status: str
    actor: str
    attempt: int
    error_code: str | None
    at: str


@dataclass(frozen=True)
class Preparation:
    expired: tuple[int, ...]
    recovered: tuple[Report, ...]


@dataclass(frozen=True)
class EnquiryView:
    """A stored enquiry record and every action proposed for it, oldest first."""

    record: enquiry_records.EnquiryRecord
    actions: tuple[ActionSummary, ...]


@dataclass(frozen=True)
class ActivityEvent:
    """One status change of an action, with what the action is."""

    event_id: int
    row_id: int
    kind: str
    enquiry_id: str
    from_status: str | None
    to_status: str
    actor: str
    attempt: int
    error_code: str | None
    at: str


@dataclass(frozen=True)
class Overview:
    """Counts by stored status. Enquiries: processed, failed with attempts left
    (tried again by the next sync) and failed with none left."""

    actions_by_status: tuple[tuple[str, int], ...]
    enquiries_processed: int
    enquiries_retrying: int
    enquiries_given_up: int
    latest_sync: sync.SyncRun | None


@dataclass(frozen=True)
class RetryResult:
    """allowed_now: a person moved the action to retry_allowed in this call (false when it
    was already retry_allowed after reconciliation found no record)."""

    allowed_now: bool
    report: Report


# Statuses from which a person may allow another attempt; the executor applies the
# remaining conditions (temporary failure codes, attempts left).
_ALLOW_RETRY_FROM = ("not_sent", "failed")


_SUMMARY_COLUMNS = """row_id, kind, version, status, attempts, depends_on, enquiry_id,
                      payload_hash, error_code, external_id"""


class AppService:
    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        ttl: timedelta,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._conn = conn
        self._clock = clock
        self._authorization = AuthorizationService(conn, ttl=ttl, clock=clock)

    def prepare(self) -> Preparation:
        expired = store.expire_approvals(self._conn, now=self._clock())
        recovered = Executor(self._conn, None, clock=self._clock).recover_stale()
        return Preparation(tuple(expired), tuple(recovered))

    def list_actions(self, *, include_closed: bool = False) -> tuple[ActionSummary, ...]:
        where = "" if include_closed else "WHERE status NOT IN (?, ?)"
        parameters = () if include_closed else CLOSED_STATUSES
        rows = self._conn.execute(
            f"SELECT {_SUMMARY_COLUMNS} FROM actions {where} ORDER BY row_id", parameters
        ).fetchall()
        return tuple(ActionSummary(*row) for row in rows)

    def action_detail(self, row_id: int) -> ActionDetail:
        try:
            item = self._authorization.review(row_id)
        except AuthorizationError as exc:
            raise ServiceError(exc.code, row_id) from None
        action, envelope = item.action, item.envelope
        basis = envelope.basis
        if isinstance(envelope, LeadAction):
            sobject: Literal["Lead", "Task"] = "Lead"
            fields = tuple(lead_fields(envelope).items())
            who = None
            allow = envelope.payload.allow_duplicate_save
        else:
            sobject = "Task"
            payload = envelope.payload
            fields = (
                ("Subject", payload.subject),
                ("Priority", payload.priority),
                ("Status", payload.status),
                ("LeadOps_Action_Key__c", envelope.target.key),
            )
            who = self._task_who(payload.who)
            allow = None
        dependency = None
        if action.depends_on is not None:
            dependency = self._summary(action.depends_on)
        return ActionDetail(
            action=action,
            sobject=sobject,
            key_field=envelope.target.key_field,
            key=envelope.target.key,
            fields=fields,
            who=who,
            allow_duplicate_save=allow,
            duplicate_status=basis.duplicate_status,
            candidate_ids=tuple(basis.candidate_ids),
            searches=tuple(BasisSearchView(s.criterion, s.value) for s in basis.searches),
            review_flags=tuple(envelope.review_flags),
            dependency=dependency,
            grant=item.grant,
        )

    def action_history(self, row_id: int) -> tuple[HistoryEvent, ...]:
        self._summary(row_id)
        rows = self._conn.execute(
            """SELECT from_status, to_status, actor, attempt, error_code, at
               FROM action_events WHERE action_row = ? ORDER BY event_id""",
            (row_id,),
        ).fetchall()
        return tuple(HistoryEvent(*row) for row in rows)

    def overview(self) -> Overview:
        by_status = self._conn.execute(
            "SELECT status, count(*) FROM actions GROUP BY status ORDER BY status"
        ).fetchall()
        processed, retrying, given_up = self._conn.execute(
            """SELECT
                   count(*) FILTER (WHERE processing_status = 'processed'),
                   count(*) FILTER (WHERE processing_status = 'failed' AND attempts < ?),
                   count(*) FILTER (WHERE processing_status = 'failed' AND attempts >= ?)
               FROM enquiries""",
            (enquiry_records.MAX_PROCESSING_ATTEMPTS, enquiry_records.MAX_PROCESSING_ATTEMPTS),
        ).fetchone()
        latest = sync.recent_runs(self._conn, limit=1)
        return Overview(
            actions_by_status=tuple((status, count) for status, count in by_status),
            enquiries_processed=processed,
            enquiries_retrying=retrying,
            enquiries_given_up=given_up,
            latest_sync=latest[0] if latest else None,
        )

    def enquiries(self, limit: int = 50) -> tuple[EnquiryView, ...]:
        """The newest enquiry records (by received time) with their actions."""
        records = enquiry_records.recent(self._conn, limit)
        actions = self._actions_for([record.gmail_id for record in records])
        return tuple(EnquiryView(record, actions.get(record.gmail_id, ())) for record in records)

    def enquiry(self, gmail_id: str) -> EnquiryView:
        record = enquiry_records.get(self._conn, gmail_id)
        if record is None:
            raise ServiceError("not_found")
        return EnquiryView(record, self._actions_for([gmail_id]).get(gmail_id, ()))

    def activity(self, limit: int = 100) -> tuple[ActivityEvent, ...]:
        """The most recent status changes of all actions, newest first."""
        rows = self._conn.execute(
            """SELECT e.event_id, a.row_id, a.kind, a.enquiry_id, e.from_status, e.to_status,
                      e.actor, e.attempt, e.error_code, e.at
               FROM action_events e JOIN actions a ON a.row_id = e.action_row
               ORDER BY e.event_id DESC LIMIT ?""",
            (limit,),
        ).fetchall()
        return tuple(ActivityEvent(*row) for row in rows)

    def verified_action(self, row_id: int) -> store.ActionRow:
        """The stored action after the integrity check (not_found, integrity_failure)."""
        try:
            action, _ = load_verified_action(self._conn, row_id)
        except AuthorizationError as exc:
            raise ServiceError(exc.code, row_id) from None
        return action

    # Decisions

    def approve(self, row_id: int, payload_hash: str, reviewer: Reviewer) -> Grant:
        """Authorize exactly the shown version; nothing is executed."""
        try:
            return self._authorization.grant(row_id, payload_hash, reviewer)
        except AuthorizationError as exc:
            raise ServiceError(exc.code, row_id) from None

    def reject(self, row_id: int, payload_hash: str, reviewer: Reviewer) -> None:
        """Reject a proposed action."""
        try:
            self._authorization.deny(row_id, payload_hash, reviewer)
        except AuthorizationError as exc:
            raise ServiceError(exc.code, row_id) from None

    def revoke(self, row_id: int, payload_hash: str, reviewer: Reviewer) -> None:
        """Withdraw the approval of an action that is not executing."""
        try:
            self._authorization.revoke(row_id, payload_hash, reviewer)
        except AuthorizationError as exc:
            raise ServiceError(exc.code, row_id) from None

    # Execution

    async def execute(
        self, row_id: int, payload_hash: str, reviewer: Reviewer, open_tools: OpenTools
    ) -> Report:
        """Run one attempt, started by this person. The outcome is in the report: a
        refused claim (not_claimable) or server refusal is a report, not an error."""
        self._current(row_id, payload_hash)
        async with open_tools() as tools:
            return await Executor(self._conn, tools, clock=self._clock).execute(row_id, reviewer)

    async def reconcile(self, row_id: int, payload_hash: str, open_tools: OpenTools) -> Report:
        """Ask Salesforce what it holds under the action's key; only for an uncertain
        outcome or a key conflict (otherwise the report's code is not_reconcilable)."""
        self._current(row_id, payload_hash)
        async with open_tools() as tools:
            return await Executor(self._conn, tools, clock=self._clock).reconcile(row_id)

    def allow_retry(self, row_id: int, payload_hash: str, reviewer: Reviewer) -> bool:
        """Make the action ready for another attempt, if the rules allow one.

        - not_sent or failed: this person allows a retry (the executor accepts only
          not_sent and temporary Salesforce failures with attempts left); returns True.
          Otherwise retry_refused.
        - retry_allowed (reconciliation found no record): nothing to allow; False.
        - outcome_unknown: reconcile_first, because the last attempt may have succeeded.
        - any other status: not_retryable.
        Refusals carry the action's status and error code and change nothing.
        """
        action = self._current(row_id, payload_hash)
        refusal = {"status": action.status, "error_code": action.error_code}
        if action.status in _ALLOW_RETRY_FROM:
            report = Executor(self._conn, None, clock=self._clock).allow_retry(row_id, reviewer)
            if report.status != "retry_allowed":
                raise ServiceError("retry_refused", row_id, **refusal)
            return True
        if action.status == "outcome_unknown":
            raise ServiceError("reconcile_first", row_id, **refusal)
        if action.status != "retry_allowed":
            raise ServiceError("not_retryable", row_id, **refusal)
        return False

    async def retry(
        self, row_id: int, payload_hash: str, reviewer: Reviewer, open_tools: OpenTools
    ) -> RetryResult:
        """allow_retry, then one attempt by the same person."""
        allowed_now = self.allow_retry(row_id, payload_hash, reviewer)
        report = await self.execute(row_id, payload_hash, reviewer, open_tools)
        return RetryResult(allowed_now, report)

    # Helpers

    def _current(self, row_id: int, payload_hash: str) -> store.ActionRow:
        """The verified stored action, if payload_hash is exactly its stored hash."""
        action = self.verified_action(row_id)
        try:
            check_presented_hash(action, payload_hash)
        except AuthorizationError as exc:
            raise ServiceError(exc.code, row_id) from None
        return action

    def _actions_for(self, gmail_ids: list[str]) -> dict[str, tuple[ActionSummary, ...]]:
        if not gmail_ids:
            return {}
        rows = self._conn.execute(
            f"""SELECT {_SUMMARY_COLUMNS} FROM actions
                WHERE enquiry_id IN ({", ".join("?" for _ in gmail_ids)}) ORDER BY row_id""",
            gmail_ids,
        ).fetchall()
        found: dict[str, list[ActionSummary]] = {}
        for row in rows:
            summary = ActionSummary(*row)
            found.setdefault(summary.enquiry_id, []).append(summary)
        return {gmail_id: tuple(summaries) for gmail_id, summaries in found.items()}

    def _summary(self, row_id: int) -> ActionSummary:
        row = self._conn.execute(
            f"SELECT {_SUMMARY_COLUMNS} FROM actions WHERE row_id = ?", (row_id,)
        ).fetchone()
        if row is None:
            raise ServiceError("not_found", row_id)
        return ActionSummary(*row)

    def _task_who(self, who: LeadRef | RecordRef) -> TaskWho:
        if isinstance(who, LeadRef):
            row = self._conn.execute(
                "SELECT max(row_id) FROM actions WHERE idempotency_key = ?", (who.lead_key,)
            ).fetchone()[0]
            return TaskWho(record_id=None, lead_key=who.lead_key, lead_action_row=row)
        return TaskWho(record_id=who.record_id, lead_key=None, lead_action_row=None)
