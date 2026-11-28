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
  status and by stage, the stored enquiry records with their proposed actions and
  stage, and the most recent status changes (of all actions or of one enquiry's).
  Stored columns only, like list_actions.

Enquiry stages (enquiry_stage): where an enquiry stands for the person, from its stored
record and the statuses of its actions (superseded versions ignored). Checked in this
order; the first that applies wins:
1. needs_attention: processing failed (processing_retrying while attempts are left,
   otherwise processing_failed).
2. needs_attention: an action needs a person outside the normal flow, most urgent
   first: check_salesforce (outcome unknown, or Salesforce reported the key as taken),
   review_in_salesforce (needs_review), not_added (a Salesforce failure that will not
   be retried), retry_possible (not sent, or a temporary Salesforce failure with
   attempts left), adding_in_progress (executing).
3. to_decide: the first open action in row order (a Lead before its Task): approve
   (proposed), approve_again (expired), add_to_salesforce (approved), try_again
   (retry_allowed).
4. done: every action succeeded or was rejected. resolution is added (all succeeded),
   partly_added (some succeeded, some rejected) or declined (none succeeded: nothing
   was added to Salesforce).
5. No action was proposed: done with resolution not_a_lead or existing_customer, or
   needs_attention with read_manually (extraction blocked), clarify_with_customer,
   manual_review, check_possible_match or crm_check_incomplete. Anything else without
   proposals is needs_attention with manual_review, never done.
row_id names the action the next step concerns, when there is one.

The customer reply (a mail.create_reply_draft action, approved on its own) joins these
rules without changing the CRM ones: rules 3 to 5 look at CRM actions only, and rule 2
also covers reply problems (check_gmail for an unknown outcome, review_in_gmail,
not_saved, retry_possible, saving_in_progress). After the CRM rules find nothing to
decide, an open reply gives to_decide with review_reply (proposed or expired),
save_reply (approved) or try_again (retry_allowed), and an eligible reply without a
checked draft gives write_reply. needs_attention from rule 5 still comes first, except
clarify_with_customer: the reply is how the customer is asked. A clarification
enquiry whose reply was saved as a Gmail draft is done with resolution reply_saved.

Decisions and execution:
- approve(), reject(), revoke(): record a person's decision through the authorization
  service, bound to the full payload hash the person was shown.
- execute(): one attempt of an approved action, started by a person.
- reconcile(): compare Salesforce with an action whose outcome is uncertain or whose
  create met an existing key.
- allow_retry() and retry(): another attempt, only where the rules allow one.
- run_plan(): one explicit request approves and executes one enquiry's plan:
  every open action of the enquiry, each with the full hash the person was shown. The
  plan is verified and a plan run started in one transaction (at most one running run
  per enquiry). Each action is then granted just before its own attempt and executed
  through the unchanged executor and gate, in row order (a Lead before its Task); the
  run stops at the first action that does not succeed, so a dependent action is never
  granted unless its dependency succeeded. An action left approved but unclaimed is
  expired, so no unused grant stays executable. Nothing is retried or reconciled.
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
from collections.abc import Callable, Sequence
from contextlib import AbstractAsyncContextManager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from leadops import enquiries as enquiry_records
from leadops import metrics, replies, sync
from leadops.actions import store
from leadops.actions.authorization import (
    AuthorizationError,
    AuthorizationService,
    Grant,
    Reviewer,
    check_presented_hash,
    load_verified_action,
)
from leadops.actions.envelope import (
    REPLY_KIND,
    LeadAction,
    LeadRef,
    RecordRef,
    ReplyDraftAction,
    parse_canonical,
)
from leadops.actions.executor import (
    KEY_CONFLICT_CODES,
    RETRYABLE_FAILURES,
    Executor,
    Report,
    WriteTools,
)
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
    created_at: str
    updated_at: str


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
class ReplyView:
    """An enquiry's customer reply: the stored context and the current version (the
    latest), with its text. A model draft that failed its checks has no text here: the
    context says so and can_compose lets a person write the reply."""

    context: replies.ReplyContext
    action: "ActionSummary | None"
    body: str | None
    source: str | None
    warnings: tuple[str, ...]
    can_compose: bool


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


Stage = Literal["to_decide", "needs_attention", "done"]
STAGES: tuple[Stage, ...] = ("to_decide", "needs_attention", "done")


@dataclass(frozen=True)
class EnquiryStage:
    """Where an enquiry stands (see the module docstring). next_step is set unless the
    stage is done; resolution is set only when it is done."""

    stage: Stage
    next_step: str | None
    row_id: int | None = None
    resolution: str | None = None


@dataclass(frozen=True)
class EnquiryView:
    """A stored enquiry record, every action proposed for it (oldest first) and its stage."""

    record: enquiry_records.EnquiryRecord
    actions: tuple[ActionSummary, ...]
    stage: EnquiryStage


# Action problems in order of urgency (rule 2 of the stage rules).
_ATTENTION_ORDER = (
    "check_salesforce",
    "check_gmail",
    "review_in_salesforce",
    "review_in_gmail",
    "not_added",
    "not_saved",
    "retry_possible",
    "adding_in_progress",
    "saving_in_progress",
)
_TO_DECIDE = {
    "proposed": "approve",
    "expired": "approve_again",
    "approved": "add_to_salesforce",
    "retry_allowed": "try_again",
}
_REPLY_TO_DECIDE = {
    "proposed": "review_reply",
    "expired": "review_reply",
    "approved": "save_reply",
    "retry_allowed": "try_again",
}
# Reply problems, by the same status rules as CRM problems, worded for Gmail.
_REPLY_ATTENTION = {
    "check_salesforce": "check_gmail",
    "review_in_salesforce": "review_in_gmail",
    "not_added": "not_saved",
    "retry_possible": "retry_possible",
    "adding_in_progress": "saving_in_progress",
}
_NO_PROPOSAL_ATTENTION = {
    "needs_clarification": "clarify_with_customer",
    "manual_review": "manual_review",
}
_POSSIBLE_MATCH = frozenset({"possible_match", "ambiguous"})
_LOOKUP_INCOMPLETE = frozenset({"lookup_failed", "incomplete_search"})


def _attention(action: ActionSummary) -> str | None:
    status, code = action.status, action.error_code
    if status == "outcome_unknown" or (status == "failed" and code in KEY_CONFLICT_CODES):
        return "check_salesforce"
    if status == "needs_review":
        return "review_in_salesforce"
    if status == "not_sent" or (
        status == "failed" and code in RETRYABLE_FAILURES and action.attempts < store.MAX_ATTEMPTS
    ):
        return "retry_possible"
    if status == "failed":
        return "not_added"
    if status == "executing":
        return "adding_in_progress"
    return None


def enquiry_stage(
    record: enquiry_records.EnquiryRecord,
    actions: tuple[ActionSummary, ...],
    reply: replies.ReplyContext | None = None,
) -> EnquiryStage:
    """The stage of an enquiry; the rules are in the module docstring."""
    if record.processing_status == "failed":
        retrying = record.attempts < enquiry_records.MAX_PROCESSING_ATTEMPTS
        return EnquiryStage(
            "needs_attention", "processing_retrying" if retrying else "processing_failed"
        )
    everything = [action for action in actions if action.status != "superseded"]
    problems = []
    for action in everything:
        step = _attention(action)
        if step is not None and action.kind == REPLY_KIND:
            step = _REPLY_ATTENTION[step]
        if step is not None:
            problems.append((_ATTENTION_ORDER.index(step), action.row_id, step))
    if problems:
        _, row_id, step = min(problems)
        return EnquiryStage("needs_attention", step, row_id)
    current = [action for action in everything if action.kind != REPLY_KIND]
    reply_step = _reply_step(reply, [a for a in everything if a.kind == REPLY_KIND])
    for action in current:
        if action.status in _TO_DECIDE:
            return EnquiryStage("to_decide", _TO_DECIDE[action.status], action.row_id)
    if reply_step is not None and current:
        return reply_step
    if current:
        succeeded = sum(action.status == "succeeded" for action in current)
        if succeeded == len(current):
            resolution = "added"
        elif succeeded:
            resolution = "partly_added"
        else:
            resolution = "declined"
        return EnquiryStage("done", None, resolution=resolution)
    base = _without_proposals(record)
    asks_customer = base.next_step == "clarify_with_customer"
    if base.stage == "needs_attention" and not asks_customer:
        return base
    if reply_step is not None:
        return reply_step
    saved = any(a.status == "succeeded" for a in everything if a.kind == REPLY_KIND)
    if asks_customer and saved:
        return EnquiryStage("done", None, resolution="reply_saved")
    return base


def _reply_step(
    reply: replies.ReplyContext | None, actions: list[ActionSummary]
) -> EnquiryStage | None:
    """The open decision about the customer reply, if there is one."""
    for action in actions:
        if action.status in _REPLY_TO_DECIDE:
            return EnquiryStage("to_decide", _REPLY_TO_DECIDE[action.status], action.row_id)
    if actions or reply is None or reply.recipient is None:
        return None
    # Eligible for a reply, with no checked model draft: the person writes it.
    return EnquiryStage("to_decide", "write_reply")


def _without_proposals(record: enquiry_records.EnquiryRecord) -> EnquiryStage:
    if record.extraction_status != "ok":
        return EnquiryStage("needs_attention", "read_manually")
    if record.classification in _NO_PROPOSAL_ATTENTION:
        return EnquiryStage("needs_attention", _NO_PROPOSAL_ATTENTION[record.classification])
    if record.classification == "not_a_lead":
        return EnquiryStage("done", None, resolution="not_a_lead")
    if record.duplicate_status in _POSSIBLE_MATCH:
        return EnquiryStage("needs_attention", "check_possible_match")
    if record.duplicate_status == "exact_match":
        return EnquiryStage("done", None, resolution="existing_customer")
    if record.duplicate_status is None or record.duplicate_status in _LOOKUP_INCOMPLETE:
        return EnquiryStage("needs_attention", "crm_check_incomplete")
    return EnquiryStage("needs_attention", "manual_review")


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
    enquiries_by_stage: tuple[tuple[Stage, int], ...]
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

# A plan run not updated for this long is treated as abandoned (its process ended);
# longer than an execution's own stale limit.
PLAN_STALE_AFTER = timedelta(minutes=10)

# Statuses a plan approves and runs; every other action of the enquiry must be finished.
_PLAN_OPEN = ("proposed", "expired")
_PLAN_FINISHED = ("succeeded", "rejected", "superseded")


@dataclass(frozen=True)
class PlanItem:
    """One action of a plan as the person was shown it."""

    row_id: int
    payload_hash: str


@dataclass(frozen=True)
class PlanResult:
    """outcome: completed (every action succeeded), stopped (an action did not
    succeed; later actions were not granted or attempted). reports: one per attempted
    action, in order; not_attempted: the plan's actions that were never attempted."""

    run_id: int
    outcome: Literal["completed", "stopped"]
    reports: tuple[Report, ...]
    not_attempted: tuple[int, ...]


_SUMMARY_COLUMNS = """row_id, kind, version, status, attempts, depends_on, enquiry_id,
                      payload_hash, error_code, external_id, created_at, updated_at"""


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
        store.recover_stale_plan_runs(self._conn, now=self._clock(), stale_after=PLAN_STALE_AFTER)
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
        if isinstance(envelope, ReplyDraftAction):
            # A reply has no Salesforce fields; it is shown through the enquiry's reply.
            raise ServiceError("not_a_crm_action", row_id)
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
        # A negative LIMIT is no limit in SQLite: every stored enquiry is counted.
        stages = [view.stage.stage for view in self._views(enquiry_records.recent(self._conn, -1))]
        return Overview(
            actions_by_status=tuple((status, count) for status, count in by_status),
            enquiries_processed=processed,
            enquiries_retrying=retrying,
            enquiries_given_up=given_up,
            enquiries_by_stage=tuple((stage, stages.count(stage)) for stage in STAGES),
            latest_sync=latest[0] if latest else None,
        )

    def metrics(self) -> metrics.OperationalMetrics:
        """Operational measurements for all time and the last 30 days (read only)."""
        return metrics.operational_metrics(
            self._conn, self._clock(), enquiry_records.MAX_PROCESSING_ATTEMPTS
        )

    def enquiries(self, limit: int = 50) -> tuple[EnquiryView, ...]:
        """The newest enquiry records (by received time) with their actions."""
        return self._views(enquiry_records.recent(self._conn, limit))

    def enquiry(self, gmail_id: str) -> EnquiryView:
        record = enquiry_records.get(self._conn, gmail_id)
        if record is None:
            raise ServiceError("not_found")
        return self._views((record,))[0]

    def activity(
        self, limit: int = 100, *, enquiry_id: str | None = None
    ) -> tuple[ActivityEvent, ...]:
        """The most recent status changes, newest first: of all actions, or of the actions
        of one stored enquiry (not_found if there is no record for it)."""
        where, parameters = "", (limit,)
        if enquiry_id is not None:
            if enquiry_records.get(self._conn, enquiry_id) is None:
                raise ServiceError("not_found")
            where, parameters = "WHERE a.enquiry_id = ?", (enquiry_id, limit)
        rows = self._conn.execute(
            f"""SELECT e.event_id, a.row_id, a.kind, a.enquiry_id, e.from_status, e.to_status,
                       e.actor, e.attempt, e.error_code, e.at
                FROM action_events e JOIN actions a ON a.row_id = e.action_row
                {where} ORDER BY e.event_id DESC LIMIT ?""",
            parameters,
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

    def approve(
        self,
        row_id: int,
        payload_hash: str,
        reviewer: Reviewer,
        *,
        acknowledged_warnings: bool = False,
    ) -> Grant:
        """Authorize exactly the shown version; nothing is executed. A reply whose text
        a person wrote with check warnings needs those warnings acknowledged."""
        action = self._current(row_id, payload_hash)
        if action.kind == REPLY_KIND and not acknowledged_warnings:
            envelope = parse_canonical(action.canonical_payload)
            if isinstance(envelope, ReplyDraftAction) and envelope.basis.warnings:
                raise ServiceError("warnings_not_acknowledged", row_id)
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
        self,
        row_id: int,
        payload_hash: str,
        reviewer: Reviewer,
        open_tools: OpenTools,
        open_mail_tools: OpenTools | None = None,
    ) -> Report:
        """Run one attempt, started by this person. The outcome is in the report: a
        refused claim (not_claimable) or server refusal is a report, not an error. A reply
        runs through the mail write session (open_mail_tools), every other action
        through the CRM one."""
        action = self._current(row_id, payload_hash)
        opener = self._opener(action, open_tools, open_mail_tools)
        async with opener() as tools:
            return await Executor(self._conn, tools, clock=self._clock).execute(row_id, reviewer)

    async def reconcile(
        self,
        row_id: int,
        payload_hash: str,
        open_tools: OpenTools,
        open_mail_tools: OpenTools | None = None,
    ) -> Report:
        """Ask Salesforce (or, for a reply, Gmail) what it holds under the action's key;
        only for an uncertain outcome or a key conflict (otherwise the report's code is
        not_reconcilable)."""
        action = self._current(row_id, payload_hash)
        opener = self._opener(action, open_tools, open_mail_tools)
        async with opener() as tools:
            return await Executor(self._conn, tools, clock=self._clock).reconcile(row_id)

    @staticmethod
    def _opener(
        action: store.ActionRow, open_tools: OpenTools, open_mail_tools: OpenTools | None
    ) -> OpenTools:
        if action.kind != REPLY_KIND:
            return open_tools
        if open_mail_tools is None:
            raise ServiceError("mail_unavailable", action.row_id)
        return open_mail_tools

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
        self,
        row_id: int,
        payload_hash: str,
        reviewer: Reviewer,
        open_tools: OpenTools,
        open_mail_tools: OpenTools | None = None,
    ) -> RetryResult:
        """allow_retry, then one attempt by the same person."""
        allowed_now = self.allow_retry(row_id, payload_hash, reviewer)
        report = await self.execute(row_id, payload_hash, reviewer, open_tools, open_mail_tools)
        return RetryResult(allowed_now, report)

    # Customer reply

    def reply(self, enquiry_id: str) -> ReplyView | None:
        """The enquiry's reply: its context and current version, or None when the
        enquiry was not eligible for a reply."""
        context = replies.get_reply_context(self._conn, enquiry_id)
        if context is None:
            return None
        rows = self._conn.execute(
            f"SELECT {_SUMMARY_COLUMNS} FROM actions WHERE enquiry_id = ? AND kind = ? "
            "ORDER BY version",
            (enquiry_id, REPLY_KIND),
        ).fetchall()
        versions = [ActionSummary(*row) for row in rows]
        current = versions[-1] if versions else None
        envelope = None
        if current is not None:
            parsed = parse_canonical(self.verified_action(current.row_id).canonical_payload)
            envelope = parsed if isinstance(parsed, ReplyDraftAction) else None
        closed = all(v.status in ("rejected", "superseded") for v in versions)
        return ReplyView(
            context=context,
            action=current,
            body=envelope.payload.body if envelope else None,
            source=envelope.basis.source if envelope else None,
            warnings=envelope.basis.warnings if envelope else (),
            can_compose=context.recipient is not None and closed,
        )

    def revise_reply(
        self, enquiry_id: str, row_id: int, payload_hash: str, body: str, reviewer: Reviewer
    ) -> ReplyView:
        """Store an edited body as the next version; the earlier version (and any approval
        of it) is superseded. Recipient, subject and thread never change. Refused with
        reply_blocked (error_code lists the blocking checks) when a security check fails;
        other check findings become warnings to acknowledge."""
        action = self._current(row_id, payload_hash)
        context = replies.get_reply_context(self._conn, enquiry_id)
        if action.kind != REPLY_KIND or action.enquiry_id != enquiry_id or context is None:
            raise ServiceError("not_found", row_id)
        if action.status not in ("proposed", "approved", "expired"):
            raise ServiceError("not_editable", row_id, status=action.status)
        previous = parse_canonical(action.canonical_payload)
        assert isinstance(previous, ReplyDraftAction)
        check = replies.check_human_text(body, context.request())
        if check.blocks:
            raise ServiceError("reply_blocked", row_id, error_code=",".join(check.blocks))
        if check.body == previous.payload.body:
            return self._reply_view(enquiry_id)
        source = "manual" if previous.basis.source == "manual" else "edited"
        envelope = replies.reply_envelope(
            context,
            check.body,
            source=source,
            version=previous.version + 1,
            warnings=check.warnings,
        )
        actor = f"human:{reviewer.reviewer_id}"
        if action.status == "expired":
            # supersede replaces proposed or approved versions; an expired one is
            # closed first, then the edit becomes the next version.
            self._authorization.deny(row_id, payload_hash, reviewer)
            store.insert_next_version(self._conn, envelope, actor=actor, now=self._clock())
        else:
            store.supersede(self._conn, row_id, envelope, actor=actor, now=self._clock())
        return self._reply_view(enquiry_id)

    def compose_reply(self, enquiry_id: str, body: str, reviewer: Reviewer) -> ReplyView:
        """A reply written by a person: when no checked model draft exists, or after the
        earlier versions were declined. Same checks as an edit."""
        view = self.reply(enquiry_id)
        if view is None or view.context.recipient is None:
            raise ServiceError("no_reply_recipient")
        if not view.can_compose:
            raise ServiceError("reply_exists", view.action.row_id if view.action else None)
        check = replies.check_human_text(body, view.context.request())
        if check.blocks:
            raise ServiceError("reply_blocked", error_code=",".join(check.blocks))
        version = (view.action.version + 1) if view.action else 1
        envelope = replies.reply_envelope(
            view.context, check.body, source="manual", version=version, warnings=check.warnings
        )
        actor = f"human:{reviewer.reviewer_id}"
        if version == 1:
            store.insert_proposal(self._conn, envelope, actor=actor, now=self._clock())
        else:
            store.insert_next_version(self._conn, envelope, actor=actor, now=self._clock())
        return self._reply_view(enquiry_id)

    async def save_reply(
        self,
        enquiry_id: str,
        row_id: int,
        payload_hash: str,
        reviewer: Reviewer,
        open_mail_tools: OpenTools,
        *,
        acknowledged_warnings: bool = False,
    ) -> Report:
        """Approve exactly this version and save it as a Gmail draft, in one request.
        Never sends. If the attempt does not start, the approval is withdrawn, so no
        unused approval stays executable."""
        action = self._current(row_id, payload_hash)
        if action.kind != REPLY_KIND or action.enquiry_id != enquiry_id:
            raise ServiceError("not_found", row_id)
        if action.status != "approved":
            self.approve(
                row_id, payload_hash, reviewer, acknowledged_warnings=acknowledged_warnings
            )
        try:
            return await self.execute(
                row_id, payload_hash, reviewer, open_mail_tools, open_mail_tools
            )
        finally:
            store.withdraw_unclaimed(self._conn, row_id, now=self._clock())

    def _reply_view(self, enquiry_id: str) -> ReplyView:
        view = self.reply(enquiry_id)
        assert view is not None
        return view

    # Plans

    async def run_plan(
        self,
        enquiry_id: str,
        items: Sequence[PlanItem],
        reviewer: Reviewer,
        open_tools: OpenTools,
    ) -> PlanResult:
        """Approve and execute one enquiry's plan, from one explicit request.

        Refusals (nothing recorded, nothing sent): not_found (no enquiry record),
        invalid_plan (empty or repeated actions), plan_mismatch (the plan is not exactly
        the enquiry's open actions), plan_not_ready (another action of the enquiry is not
        finished, or a dependency was declined), hash_mismatch or integrity_failure (an
        action is not the one shown), plan_running (a run for this enquiry is running).
        If the write session cannot be opened, the error is raised after the run is
        closed with nothing granted.
        """
        now = self._clock()
        store.recover_stale_plan_runs(
            self._conn, now=now, stale_after=PLAN_STALE_AFTER, enquiry_id=enquiry_id
        )
        with store.transaction(self._conn):
            actions = self._verify_plan(enquiry_id, items)
            try:
                run_id = store.start_plan_run(
                    self._conn,
                    enquiry_id,
                    reviewer.reviewer_id,
                    [action.row_id for action in actions],
                    now=now,
                )
            except store.PlanRunActive:
                raise ServiceError("plan_running") from None
        reports: list[Report] = []
        try:
            async with open_tools() as tools:
                for action in actions:
                    store.touch_plan_run(self._conn, run_id, now=self._clock())
                    try:
                        self.approve(action.row_id, action.payload_hash, reviewer)
                    except ServiceError as exc:
                        current = store.get_action(self._conn, action.row_id)
                        reports.append(Report(action.row_id, current.status, exc.code))
                        break
                    report = await self.execute(
                        action.row_id, action.payload_hash, reviewer, lambda: nullcontext(tools)
                    )
                    reports.append(report)
                    if report.status != "succeeded":
                        break
        finally:
            for action in actions:
                store.withdraw_unclaimed(self._conn, action.row_id, now=self._clock())
            completed = len(reports) == len(actions) and all(
                report.status == "succeeded" for report in reports
            )
            outcome = "completed" if completed else "stopped" if reports else "not_started"
            store.finish_plan_run(self._conn, run_id, outcome, now=self._clock())
        attempted = {report.row_id for report in reports if report.attempt is not None}
        return PlanResult(
            run_id=run_id,
            outcome="completed" if completed else "stopped",
            reports=tuple(reports),
            not_attempted=tuple(a.row_id for a in actions if a.row_id not in attempted),
        )

    def _verify_plan(self, enquiry_id: str, items: Sequence[PlanItem]) -> list[store.ActionRow]:
        """The plan's actions in execution order, after every check that must pass
        before anything is recorded."""
        rows = [item.row_id for item in items]
        if not rows or len(set(rows)) != len(rows):
            raise ServiceError("invalid_plan")
        if enquiry_records.get(self._conn, enquiry_id) is None:
            raise ServiceError("not_found")
        # The plan covers the enquiry's CRM actions only; the reply is approved on its own.
        current = tuple(
            a for a in self._actions_for([enquiry_id]).get(enquiry_id, ()) if a.kind != REPLY_KIND
        )
        open_rows = {a.row_id for a in current if a.status in _PLAN_OPEN}
        if any(a.status not in _PLAN_OPEN + _PLAN_FINISHED for a in current):
            raise ServiceError("plan_not_ready")
        if set(rows) != open_rows:
            raise ServiceError("plan_mismatch")
        status = {a.row_id: a.status for a in current}
        actions = sorted(
            (self._current(item.row_id, item.payload_hash) for item in items),
            key=lambda action: action.row_id,
        )
        for action in actions:
            if action.depends_on is None:
                continue
            if action.depends_on in open_rows and action.depends_on < action.row_id:
                continue
            if status.get(action.depends_on) != "succeeded":
                raise ServiceError("plan_not_ready", action.row_id)
        return actions

    # Helpers

    def _current(self, row_id: int, payload_hash: str) -> store.ActionRow:
        """The verified stored action, if payload_hash is exactly its stored hash."""
        action = self.verified_action(row_id)
        try:
            check_presented_hash(action, payload_hash)
        except AuthorizationError as exc:
            raise ServiceError(exc.code, row_id) from None
        return action

    def _views(self, records: tuple[enquiry_records.EnquiryRecord, ...]) -> tuple[EnquiryView, ...]:
        ids = [record.gmail_id for record in records]
        actions = self._actions_for(ids)
        contexts = replies.reply_contexts(self._conn, ids)
        views = []
        for record in records:
            found = actions.get(record.gmail_id, ())
            stage = enquiry_stage(record, found, contexts.get(record.gmail_id))
            views.append(EnquiryView(record, found, stage))
        return tuple(views)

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
