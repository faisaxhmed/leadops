"""Request and response bodies of the web API.

Requests are strict: unknown fields are refused, and every decision or attempt names
one action and carries the full 64-character payload hash the reviewer was shown. The
one exception is a plan request: it names one enquiry and lists every open
action of that enquiry, each with its own full hash; the service refuses it unless the
list is exactly that enquiry's open actions. The reviewer ID is checked by the
authorization rules (leadops.actions.authorization.Reviewer).

Responses carry stored values and fixed codes only; wording is the frontend's job.
"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from leadops.actions.authorization import Grant
from leadops.actions.executor import Report
from leadops.app_service import (
    ActionDetail,
    ActionSummary,
    ActivityEvent,
    EnquiryView,
    HistoryEvent,
    Overview,
    PlanResult,
    ReplyView,
    RetryResult,
    Stage,
)
from leadops.metrics import OperationalMetrics, WindowMetrics
from leadops.sync import SyncRun

PayloadHash = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
ReviewerId = Annotated[str, StringConstraints(min_length=1, max_length=64)]


class _Request(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class DecisionRequest(_Request):
    """Approve, reject, revoke, execute or retry one action."""

    payload_hash: PayloadHash
    reviewer_id: ReviewerId


class ReconcileRequest(_Request):
    payload_hash: PayloadHash


# A reply body as typed; the service normalizes and checks it. The request body as a
# whole is also limited by the request guard (MAX_BODY_BYTES).
ReplyText = Annotated[str, Field(max_length=12_000)]


class ReviseReplyRequest(_Request):
    """A person's edit of the current reply version shown with this hash."""

    row_id: Annotated[int, Field(ge=1)]
    payload_hash: PayloadHash
    body: ReplyText
    reviewer_id: ReviewerId


class ComposeReplyRequest(_Request):
    """A reply written by a person when there is no current version."""

    body: ReplyText
    reviewer_id: ReviewerId


class SaveReplyRequest(_Request):
    """Approve exactly this reply version and save it as a Gmail draft (never sent).
    acknowledge_warnings confirms the check warnings shown for a person's text."""

    row_id: Annotated[int, Field(ge=1)]
    payload_hash: PayloadHash
    reviewer_id: ReviewerId
    acknowledge_warnings: bool = False


class SyncRequest(_Request):
    requested_by: ReviewerId


class PlanAction(_Request):
    row_id: Annotated[int, Field(ge=1)]
    payload_hash: PayloadHash


class PlanRequest(_Request):
    """Approve and run one enquiry's plan: every open action, with the hash shown."""

    reviewer_id: ReviewerId
    actions: Annotated[list[PlanAction], Field(min_length=1, max_length=10)]


class _Response(BaseModel):
    model_config = ConfigDict(frozen=True)


class ErrorBody(_Response):
    code: str
    row_id: int | None = None
    status: str | None = None
    error_code: str | None = None
    fields: list[str] | None = None


class ErrorResponse(_Response):
    error: ErrorBody


class ActionSummaryOut(_Response):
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

    @classmethod
    def of(cls, summary: ActionSummary) -> "ActionSummaryOut":
        return cls(**summary.__dict__)


class FieldOut(_Response):
    name: str
    value: str


class TaskWhoOut(_Response):
    record_id: str | None
    lead_key: str | None
    lead_action_row: int | None


class SearchOut(_Response):
    criterion: str
    value: str


class GrantOut(_Response):
    authorizer_id: str
    interface: str
    created_at: str
    expires_at: str

    @classmethod
    def of(cls, grant: Grant) -> "GrantOut":
        return cls(
            authorizer_id=grant.authorizer_id,
            interface=grant.interface,
            created_at=grant.created_at,
            expires_at=grant.expires_at,
        )


class HistoryEventOut(_Response):
    from_status: str | None
    to_status: str
    actor: str
    attempt: int
    error_code: str | None
    at: str

    @classmethod
    def of(cls, event: HistoryEvent) -> "HistoryEventOut":
        return cls(**event.__dict__)


class ActionDetailOut(_Response):
    """One verified action: the exact Salesforce fields, the CRM evidence, review flags,
    dependency, valid approval and history. payload_hash is the full hash to send back
    with a decision."""

    row_id: int
    action_id: str
    kind: str
    version: int
    status: str
    attempts: int
    error_code: str | None
    external_id: str | None
    enquiry_id: str
    payload_hash: str
    sobject: Literal["Lead", "Task"]
    key_field: str
    key: str
    fields: list[FieldOut]
    who: TaskWhoOut | None
    allow_duplicate_save: bool | None
    duplicate_status: str
    candidate_ids: list[str]
    searches: list[SearchOut]
    review_flags: list[str]
    dependency: ActionSummaryOut | None
    grant: GrantOut | None
    history: list[HistoryEventOut]

    @classmethod
    def of(cls, detail: ActionDetail, history: tuple[HistoryEvent, ...]) -> "ActionDetailOut":
        action = detail.action
        who = detail.who
        return cls(
            row_id=action.row_id,
            action_id=action.action_id,
            kind=action.kind,
            version=action.version,
            status=action.status,
            attempts=action.attempts,
            error_code=action.error_code,
            external_id=action.external_id,
            enquiry_id=action.enquiry_id,
            payload_hash=action.payload_hash,
            sobject=detail.sobject,
            key_field=detail.key_field,
            key=detail.key,
            fields=[FieldOut(name=name, value=value) for name, value in detail.fields],
            who=TaskWhoOut(**who.__dict__) if who is not None else None,
            allow_duplicate_save=detail.allow_duplicate_save,
            duplicate_status=detail.duplicate_status,
            candidate_ids=list(detail.candidate_ids),
            searches=[SearchOut(criterion=s.criterion, value=s.value) for s in detail.searches],
            review_flags=list(detail.review_flags),
            dependency=(
                ActionSummaryOut.of(detail.dependency) if detail.dependency is not None else None
            ),
            grant=GrantOut.of(detail.grant) if detail.grant is not None else None,
            history=[HistoryEventOut.of(event) for event in history],
        )


class ActionStateOut(_Response):
    """The action after a decision that has no other result (reject, revoke)."""

    row_id: int
    status: str


class ApprovalOut(_Response):
    row_id: int
    status: str
    grant: GrantOut


class ReportOut(_Response):
    """The outcome of an attempt or reconciliation: the action's status afterwards and
    a fixed code."""

    row_id: int
    status: str
    code: str | None
    record_id: str | None
    attempt: int | None

    @classmethod
    def of(cls, report: Report) -> "ReportOut":
        return cls(**report.__dict__)


class PlanOut(_Response):
    """The outcome of a plan run: one report per attempted action, in order."""

    run_id: int
    outcome: Literal["completed", "stopped"]
    reports: list[ReportOut]
    not_attempted: list[int]

    @classmethod
    def of(cls, result: PlanResult) -> "PlanOut":
        return cls(
            run_id=result.run_id,
            outcome=result.outcome,
            reports=[ReportOut.of(report) for report in result.reports],
            not_attempted=list(result.not_attempted),
        )


class RetryOut(_Response):
    allowed_now: bool
    report: ReportOut

    @classmethod
    def of(cls, result: RetryResult) -> "RetryOut":
        return cls(allowed_now=result.allowed_now, report=ReportOut.of(result.report))


class SyncRunOut(_Response):
    run_id: int
    status: str
    requested_by: str
    max_messages: int
    listed: int
    skipped: int
    processed: int
    failed: int
    deferred: int
    error_code: str | None
    started_at: str
    updated_at: str
    finished_at: str | None

    @classmethod
    def of(cls, run: SyncRun) -> "SyncRunOut":
        return cls(**run.__dict__)


class EnquiryOut(_Response):
    """A stored enquiry record (no body text), its proposed actions and its stage.

    stage, next_step, next_row_id and resolution come from AppService.enquiry_stage:
    next_step (and next_row_id, when the step concerns one action) unless the stage is
    done; resolution only when it is done.
    """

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
    services: list[str]
    classification: str | None
    classification_reason: str | None
    missing: list[str]
    priority: str | None
    duplicate_status: str | None
    duplicate_reason: str | None
    recommendations: list[str]
    lead_skip: str | None
    task_skip: str | None
    sync_run_id: int | None
    first_seen_at: str
    processed_at: str
    # Why the priority rule gave this priority; empty for records made before it was kept.
    priority_reason: str | None
    service_fit: str | None
    urgency_reason: str | None
    urgency_phrase: str | None
    urgency_days: int | None
    actions: list[ActionSummaryOut]
    stage: Stage
    next_step: str | None
    next_row_id: int | None
    resolution: str | None

    @classmethod
    def of(cls, view: EnquiryView) -> "EnquiryOut":
        return cls(
            **view.record.__dict__,
            actions=[ActionSummaryOut.of(action) for action in view.actions],
            stage=view.stage.stage,
            next_step=view.stage.next_step,
            next_row_id=view.stage.row_id,
            resolution=view.stage.resolution,
        )


class StatusCount(_Response):
    status: str
    count: int


class StageCount(_Response):
    stage: Stage
    count: int


class OverviewOut(_Response):
    actions_by_status: list[StatusCount]
    enquiries_processed: int
    enquiries_retrying: int
    enquiries_given_up: int
    enquiries_by_stage: list[StageCount]
    latest_sync: SyncRunOut | None
    sync_running: bool

    @classmethod
    def of(cls, overview: Overview) -> "OverviewOut":
        latest = overview.latest_sync
        return cls(
            actions_by_status=[
                StatusCount(status=status, count=count)
                for status, count in overview.actions_by_status
            ],
            enquiries_processed=overview.enquiries_processed,
            enquiries_retrying=overview.enquiries_retrying,
            enquiries_given_up=overview.enquiries_given_up,
            enquiries_by_stage=[
                StageCount(stage=stage, count=count) for stage, count in overview.enquiries_by_stage
            ],
            latest_sync=SyncRunOut.of(latest) if latest is not None else None,
            sync_running=latest is not None and latest.status == "running",
        )


class ActivityEventOut(_Response):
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

    @classmethod
    def of(cls, event: ActivityEvent) -> "ActivityEventOut":
        return cls(**event.__dict__)


class ActivityOut(_Response):
    events: list[ActivityEventOut]
    sync_runs: list[SyncRunOut]


class ReplyVersionOut(_Response):
    """The current reply version: its text exactly as it would be saved."""

    row_id: int
    version: int
    status: str
    payload_hash: str
    attempts: int
    body: str | None
    source: str | None
    warnings: list[str]
    draft_id: str | None
    error_code: str | None


class ReplyOut(_Response):
    """An enquiry's customer reply. Recipient and subject are fixed by LeadOps. A model
    draft that failed its checks has no text (ai_draft_status blocked); can_compose
    tells the interface to offer an empty editor instead."""

    recipient: str | None
    recipient_source: str | None
    no_recipient_reason: str | None
    stated_email_differs: bool
    subject: str
    draft_kind: str
    required_topics: list[str]
    ai_draft_status: str
    ai_block_reason: str | None
    current: ReplyVersionOut | None
    can_compose: bool

    @classmethod
    def of(cls, view: ReplyView) -> "ReplyOut":
        context, action = view.context, view.action
        current = None
        if action is not None:
            current = ReplyVersionOut(
                row_id=action.row_id,
                version=action.version,
                status=action.status,
                payload_hash=action.payload_hash,
                attempts=action.attempts,
                body=view.body,
                source=view.source,
                warnings=list(view.warnings),
                draft_id=action.external_id,
                error_code=action.error_code,
            )
        return cls(
            recipient=context.recipient,
            recipient_source=context.recipient_source,
            no_recipient_reason=context.no_recipient_reason,
            stated_email_differs=context.stated_email_differs,
            subject=context.subject,
            draft_kind=context.draft_kind,
            required_topics=list(context.request().required_topics),
            ai_draft_status=context.ai_draft_status,
            ai_block_reason=context.ai_block_reason,
            current=current,
            can_compose=view.can_compose,
        )


class ReplyEnvelopeOut(_Response):
    """reply is null when the enquiry was not eligible for a reply."""

    reply: ReplyOut | None


class SaveReplyOut(_Response):
    report: ReportOut
    reply: ReplyOut


# --- Operational metrics (GET /api/metrics) ---------------------------------------


class LatencyOut(_Response):
    """Processing time of processed enquiries: fetching the message and running the
    pipeline, never human time. measured counts the enquiries that have a time."""

    measured: int
    mean_ms: float | None
    median_ms: float | None


class CostOut(_Response):
    """Measured tokens and the AI cost estimated from them. Enquiries recorded before
    measurements existed, or with attempts that failed before any model answered, are
    not counted as zero: coverage says how many were measured, and partial is true when
    the total leaves any enquiry or attempt out."""

    enquiries: int
    fully_measured: int
    partly_measured: int
    unmeasured: int
    input_tokens: int
    output_tokens: int
    untracked_calls: int
    estimated_cost_usd: float | None
    cost_per_enquiry_usd: float | None
    priced_enquiries: int
    unpriced_enquiries: int
    partial: bool


class ActionOutcomesOut(_Response):
    kind: str
    succeeded: int
    failed: int
    blocked: int
    uncertain: int
    declined: int
    pending: int


class WindowMetricsOut(_Response):
    since: str | None
    processed: int
    retrying: int
    given_up: int
    latency: LatencyOut
    cost: CostOut
    actions: list[ActionOutcomesOut]
    extraction_blocked: int
    ai_drafts_blocked: int

    @classmethod
    def of(cls, window: WindowMetrics) -> "WindowMetricsOut":
        cost = window.cost
        return cls(
            since=window.since,
            processed=window.processed,
            retrying=window.retrying,
            given_up=window.given_up,
            latency=LatencyOut(**window.latency.__dict__),
            cost=CostOut(**cost.__dict__, partial=cost.partial),
            actions=[
                ActionOutcomesOut(kind=kind, **outcomes)
                for kind, outcomes in window.actions.items()
            ],
            extraction_blocked=window.extraction_blocked,
            ai_drafts_blocked=window.ai_drafts_blocked,
        )


class MetricsOut(_Response):
    """Measured operations. Cost is an estimate from measured tokens and price_basis."""

    generated_at: str
    price_basis: str
    all_time: WindowMetricsOut
    last_30_days: WindowMetricsOut

    @classmethod
    def of(cls, metrics: OperationalMetrics) -> "MetricsOut":
        return cls(
            generated_at=metrics.generated_at,
            price_basis=metrics.price_basis,
            all_time=WindowMetricsOut.of(metrics.all_time),
            last_30_days=WindowMetricsOut.of(metrics.last_30_days),
        )
