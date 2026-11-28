"""The LeadOps web API: one FastAPI application under /api for the local web interface.

Every operation goes through the shared application service (leadops.app_service) or
the sync service (leadops.sync); the routes hold no business rules. Before reading or
changing action state, expired approvals are marked and stale executions settled
(AppService.prepare), as the command line does before each command.

Decisions and attempts:
- approve, reject, revoke, execute, reconcile and retry each act on one action and
  require the full payload hash the reviewer was shown (schemas.DecisionRequest); a
  hash that is not exactly the stored one is refused with hash_mismatch and nothing is
  recorded or sent. Approval never executes; execution is its own request.
- execute, reconcile and retry open a short-lived write-mode CRM session for that one
  request (Services.open_tools) and run shielded from cancellation: if the browser
  disconnects or the request is cancelled, the attempt still finishes and is settled
  in the database, where the next read shows its outcome. Every wait inside it is
  bounded (see leadops.live), so the shield cannot hold a request for ever.
- A refusal before anything was attempted (the action cannot be claimed or
  reconciled in its state) is an error response; an attempt that ran answers with its
  report (status afterwards and a fixed code), whatever the outcome.

Sync now starts a background run in this process and answers at once with the run;
its progress is read from /api/sync/runs. Only one run can be running. The run uses
the inbox listing and the processing function only, which open read-mode servers, so
it never writes to Salesforce.

Frontend: when a built frontend directory is given (it contains index.html), every
GET path outside /api serves a file from it, or index.html for the application's own
page routes. Only files inside that directory with a known web file type are served;
a path that names a missing file is not found. /api paths never reach the frontend,
and the request protections apply to the frontend as to the API.

Database connections: each request opens its own SQLite connection and closes it when
the request ends, and the background sync has its own. A connection is used only on
the event loop's thread; work in worker threads (sync listing and processing) never
receives one.

Errors are JSON {"error": {"code": ...}} with fixed codes, optionally the action's row,
stored status and error code, or the names of invalid request fields. Exception text
and request values are never echoed.
"""

import logging
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Annotated, Any

import anyio
from fastapi import Depends, FastAPI, Query, Request
from fastapi import Path as PathParam
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from leadops.actions import store
from leadops.actions.authorization import Reviewer
from leadops.actions.executor import Report
from leadops.api.schemas import (
    ActionDetailOut,
    ActionStateOut,
    ActionSummaryOut,
    ActivityEventOut,
    ActivityOut,
    ApprovalOut,
    ComposeReplyRequest,
    DecisionRequest,
    EnquiryOut,
    ErrorBody,
    ErrorResponse,
    GrantOut,
    MetricsOut,
    OverviewOut,
    PlanOut,
    PlanRequest,
    ReconcileRequest,
    ReplyEnvelopeOut,
    ReplyOut,
    ReportOut,
    RetryOut,
    ReviseReplyRequest,
    SaveReplyOut,
    SaveReplyRequest,
    SyncRequest,
    SyncRunOut,
)
from leadops.api.security import RequestGuard
from leadops.app_service import AppService, OpenTools, PlanItem, ServiceError
from leadops.live import WriteSessionUnavailable
from leadops.sync import Inbox, Process, SyncError, SyncService, get_run, recent_runs

logger = logging.getLogger(__name__)

# Codes the executor returns when it refused before claiming or calling anything.
_REFUSED_BEFORE_ATTEMPT = frozenset({"not_claimable", "not_reconcilable", "unknown_kind"})
_STATUS_BY_CODE = {
    "not_found": 404,
    "invalid_reviewer": 422,
    "crm_unavailable": 503,
    "mail_unavailable": 503,
    "reply_blocked": 422,
    "sync_not_configured": 503,
    "sync_unavailable": 503,
}
_GMAIL_ID = r"^[A-Za-z0-9]{1,64}$"
# The only file types the frontend directory serves.
_WEB_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".json": "application/json",
    ".map": "application/json",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".txt": "text/plain; charset=utf-8",
}

RowId = Annotated[int, PathParam(ge=1)]


@dataclass(frozen=True)
class Services:
    """What the API needs from the outside world; tests pass fakes."""

    db_path: Path
    ttl: timedelta
    open_tools: OpenTools
    inbox: Inbox
    # Builds the processing function for one sync run (loads its configuration).
    processor: Callable[[], Process]
    max_messages: int
    list_limit: int
    clock: Callable[[], datetime] = lambda: datetime.now(UTC)
    # The write-mode mail session that saves approved reply drafts (never sends).
    open_mail_tools: OpenTools | None = None
    # Extra SyncService settings (stale_after, heartbeat_interval, max_wait).
    sync_options: dict[str, Any] = field(default_factory=dict)


class ApiError(Exception):
    def __init__(
        self,
        code: str,
        *,
        row_id: int | None = None,
        status: str | None = None,
        error_code: str | None = None,
        http_status: int | None = None,
    ) -> None:
        super().__init__(code)
        self.body = ErrorBody(code=code, row_id=row_id, status=status, error_code=error_code)
        self.http_status = http_status or _STATUS_BY_CODE.get(code, 409)


def _error_response(http_status: int, body: ErrorBody) -> JSONResponse:
    content = ErrorResponse(error=body).model_dump(exclude_none=True)
    return JSONResponse(content, status_code=http_status)


class SyncRunner:
    """Starts sync runs in the background, in the application's task group."""

    def __init__(self, services: Services) -> None:
        self._services = services
        self._group: anyio.abc.TaskGroup | None = None

    @asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        async with anyio.create_task_group() as group:
            self._group = group
            try:
                yield
            finally:
                # Shutting down interrupts a running sync (recorded as interrupted).
                self._group = None
                group.cancel_scope.cancel()

    def start(self, conn: sqlite3.Connection, requested_by: str) -> int:
        group = self._group
        if group is None:
            raise ApiError("sync_unavailable")
        try:
            process = self._services.processor()
        except Exception as exc:
            logger.warning("Sync is not configured (%s)", type(exc).__name__)
            raise ApiError("sync_not_configured") from None
        run_id = self._service(conn, process).start(requested_by)
        group.start_soon(self._run, run_id, process)
        return run_id

    async def _run(self, run_id: int, process: Process) -> None:
        conn = store.connect(self._services.db_path)
        try:
            await self._service(conn, process).run(run_id)
        except Exception as exc:
            logger.warning("Sync run %s stopped (%s)", run_id, type(exc).__name__)
        finally:
            conn.close()

    def _service(self, conn: sqlite3.Connection, process: Process) -> SyncService:
        services = self._services
        return SyncService(
            conn,
            inbox=services.inbox,
            process=process,
            max_messages=services.max_messages,
            list_limit=services.list_limit,
            clock=services.clock,
            **services.sync_options,
        )


def create_app(
    services: Services, *, hosts: Iterable[str], frontend_dir: Path | None = None
) -> FastAPI:
    """The application; hosts are the accepted Host header values (security.local_hosts).
    frontend_dir, if it holds a built frontend (index.html), is served outside /api."""
    runner = SyncRunner(services)

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        async with runner.running():
            yield

    app = FastAPI(
        title="LeadOps",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url="/api/openapi.json",
    )
    app.add_middleware(RequestGuard, hosts=hosts)

    @app.exception_handler(ApiError)
    async def api_error(_: Request, exc: ApiError) -> JSONResponse:
        return _error_response(exc.http_status, exc.body)

    @app.exception_handler(ServiceError)
    async def service_error(_: Request, exc: ServiceError) -> JSONResponse:
        error = ApiError(exc.code, row_id=exc.row_id, status=exc.status, error_code=exc.error_code)
        return _error_response(error.http_status, error.body)

    @app.exception_handler(SyncError)
    async def sync_error(_: Request, exc: SyncError) -> JSONResponse:
        error = ApiError(exc.code)
        return _error_response(error.http_status, error.body)

    @app.exception_handler(RequestValidationError)
    async def invalid_request(_: Request, exc: RequestValidationError) -> JSONResponse:
        fields = sorted({".".join(str(part) for part in error["loc"]) for error in exc.errors()})
        return _error_response(422, ErrorBody(code="invalid_request", fields=fields))

    @app.exception_handler(StarletteHTTPException)
    async def http_error(_: Request, exc: StarletteHTTPException) -> JSONResponse:
        codes = {404: "not_found", 405: "method_not_allowed"}
        code = codes.get(exc.status_code, f"http_{exc.status_code}")
        return _error_response(exc.status_code, ErrorBody(code=code))

    @app.exception_handler(Exception)
    async def unexpected(_: Request, exc: Exception) -> JSONResponse:
        logger.error("Request failed (%s)", type(exc).__name__)
        return _error_response(500, ErrorBody(code="internal_error"))

    async def connection() -> AsyncIterator[sqlite3.Connection]:
        conn = store.connect(services.db_path)
        try:
            yield conn
        finally:
            conn.close()

    Connection = Annotated[sqlite3.Connection, Depends(connection)]

    def service(conn: sqlite3.Connection, *, prepared: bool = True) -> AppService:
        app_service = AppService(conn, ttl=services.ttl, clock=services.clock)
        if prepared:
            app_service.prepare()
        return app_service

    # Reads

    @app.get("/api/overview", response_model=OverviewOut)
    async def overview(conn: Connection) -> OverviewOut:
        return OverviewOut.of(service(conn).overview())

    @app.get("/api/metrics", response_model=MetricsOut)
    async def operational_metrics(conn: Connection) -> MetricsOut:
        return MetricsOut.of(service(conn, prepared=False).metrics())

    @app.get("/api/enquiries", response_model=list[EnquiryOut])
    async def list_enquiries(
        conn: Connection, limit: Annotated[int, Query(ge=1, le=200)] = 50
    ) -> list[EnquiryOut]:
        views = service(conn).enquiries(limit)
        return [EnquiryOut.of(view) for view in views]

    @app.get("/api/enquiries/{gmail_id}", response_model=EnquiryOut)
    async def get_enquiry(
        conn: Connection, gmail_id: Annotated[str, PathParam(pattern=_GMAIL_ID)]
    ) -> EnquiryOut:
        return EnquiryOut.of(service(conn).enquiry(gmail_id))

    @app.get("/api/enquiries/{gmail_id}/activity", response_model=list[ActivityEventOut])
    async def enquiry_activity(
        conn: Connection,
        gmail_id: Annotated[str, PathParam(pattern=_GMAIL_ID)],
        limit: Annotated[int, Query(ge=1, le=500)] = 200,
    ) -> list[ActivityEventOut]:
        events = service(conn, prepared=False).activity(limit, enquiry_id=gmail_id)
        return [ActivityEventOut.of(event) for event in events]

    @app.get("/api/actions", response_model=list[ActionSummaryOut])
    async def list_actions(
        conn: Connection, include_closed: bool = False
    ) -> list[ActionSummaryOut]:
        rows = service(conn).list_actions(include_closed=include_closed)
        return [ActionSummaryOut.of(row) for row in rows]

    @app.get("/api/actions/{row_id}", response_model=ActionDetailOut)
    async def action_detail(conn: Connection, row_id: RowId) -> ActionDetailOut:
        app_service = service(conn)
        detail = app_service.action_detail(row_id)
        return ActionDetailOut.of(detail, app_service.action_history(row_id))

    @app.get("/api/activity", response_model=ActivityOut)
    async def activity(
        conn: Connection, limit: Annotated[int, Query(ge=1, le=500)] = 100
    ) -> ActivityOut:
        events = service(conn, prepared=False).activity(limit)
        return ActivityOut(
            events=[ActivityEventOut.of(event) for event in events],
            sync_runs=[SyncRunOut.of(run) for run in recent_runs(conn)],
        )

    # Decisions

    @app.post("/api/actions/{row_id}/approve", response_model=ApprovalOut)
    async def approve(conn: Connection, row_id: RowId, body: DecisionRequest) -> ApprovalOut:
        app_service = service(conn)
        grant = app_service.approve(row_id, body.payload_hash, _reviewer(body.reviewer_id))
        return ApprovalOut(row_id=row_id, status=_status(conn, row_id), grant=GrantOut.of(grant))

    @app.post("/api/actions/{row_id}/reject", response_model=ActionStateOut)
    async def reject(conn: Connection, row_id: RowId, body: DecisionRequest) -> ActionStateOut:
        service(conn).reject(row_id, body.payload_hash, _reviewer(body.reviewer_id))
        return ActionStateOut(row_id=row_id, status=_status(conn, row_id))

    @app.post("/api/actions/{row_id}/revoke", response_model=ActionStateOut)
    async def revoke(conn: Connection, row_id: RowId, body: DecisionRequest) -> ActionStateOut:
        service(conn).revoke(row_id, body.payload_hash, _reviewer(body.reviewer_id))
        return ActionStateOut(row_id=row_id, status=_status(conn, row_id))

    # Attempts

    @app.post("/api/actions/{row_id}/execute", response_model=ReportOut)
    async def execute(conn: Connection, row_id: RowId, body: DecisionRequest) -> ReportOut:
        app_service = service(conn)
        reviewer = _reviewer(body.reviewer_id)
        report = await _shielded(
            app_service.execute,
            row_id,
            body.payload_hash,
            reviewer,
            services.open_tools,
            services.open_mail_tools,
        )
        return _attempted(report)

    @app.post("/api/actions/{row_id}/reconcile", response_model=ReportOut)
    async def reconcile(conn: Connection, row_id: RowId, body: ReconcileRequest) -> ReportOut:
        app_service = service(conn)
        report = await _shielded(
            app_service.reconcile,
            row_id,
            body.payload_hash,
            services.open_tools,
            services.open_mail_tools,
        )
        return _attempted(report)

    @app.post("/api/actions/{row_id}/retry", response_model=RetryOut)
    async def retry(conn: Connection, row_id: RowId, body: DecisionRequest) -> RetryOut:
        app_service = service(conn)
        reviewer = _reviewer(body.reviewer_id)
        result = await _shielded(
            app_service.retry,
            row_id,
            body.payload_hash,
            reviewer,
            services.open_tools,
            services.open_mail_tools,
        )
        _attempted(result.report)
        return RetryOut.of(result)

    @app.post("/api/enquiries/{gmail_id}/plan/run", response_model=PlanOut)
    async def run_plan(
        conn: Connection,
        gmail_id: Annotated[str, PathParam(pattern=_GMAIL_ID)],
        body: PlanRequest,
    ) -> PlanOut:
        """Approve and execute one enquiry's plan: every open action, each with
        the full hash shown, in one explicit request."""
        app_service = service(conn)
        reviewer = _reviewer(body.reviewer_id)
        items = [PlanItem(item.row_id, item.payload_hash) for item in body.actions]
        result = await _shielded(
            app_service.run_plan, gmail_id, items, reviewer, services.open_tools
        )
        return PlanOut.of(result)

    # Customer reply

    @app.get("/api/enquiries/{gmail_id}/reply", response_model=ReplyEnvelopeOut)
    async def get_reply(
        conn: Connection, gmail_id: Annotated[str, PathParam(pattern=_GMAIL_ID)]
    ) -> ReplyEnvelopeOut:
        app_service = service(conn)
        app_service.enquiry(gmail_id)  # not_found for an unknown enquiry
        view = app_service.reply(gmail_id)
        return ReplyEnvelopeOut(reply=None if view is None else ReplyOut.of(view))

    @app.post("/api/enquiries/{gmail_id}/reply/revise", response_model=ReplyOut)
    async def revise_reply(
        conn: Connection,
        gmail_id: Annotated[str, PathParam(pattern=_GMAIL_ID)],
        body: ReviseReplyRequest,
    ) -> ReplyOut:
        """Save an edited body as a new version; any approval of the old one is void."""
        view = service(conn).revise_reply(
            gmail_id, body.row_id, body.payload_hash, body.body, _reviewer(body.reviewer_id)
        )
        return ReplyOut.of(view)

    @app.post("/api/enquiries/{gmail_id}/reply/compose", response_model=ReplyOut)
    async def compose_reply(
        conn: Connection,
        gmail_id: Annotated[str, PathParam(pattern=_GMAIL_ID)],
        body: ComposeReplyRequest,
    ) -> ReplyOut:
        view = service(conn).compose_reply(gmail_id, body.body, _reviewer(body.reviewer_id))
        return ReplyOut.of(view)

    @app.post("/api/enquiries/{gmail_id}/reply/save", response_model=SaveReplyOut)
    async def save_reply(
        conn: Connection,
        gmail_id: Annotated[str, PathParam(pattern=_GMAIL_ID)],
        body: SaveReplyRequest,
    ) -> SaveReplyOut:
        """Approve exactly this version and save it as a Gmail draft. Never sends."""
        if services.open_mail_tools is None:
            raise ApiError("mail_unavailable")
        app_service = service(conn)
        report = await _shielded(
            partial(
                app_service.save_reply,
                acknowledged_warnings=body.acknowledge_warnings,
            ),
            gmail_id,
            body.row_id,
            body.payload_hash,
            _reviewer(body.reviewer_id),
            services.open_mail_tools,
        )
        view = app_service.reply(gmail_id)
        assert view is not None
        return SaveReplyOut(report=ReportOut.of(report), reply=ReplyOut.of(view))

    # Sync now

    @app.post("/api/sync", response_model=SyncRunOut, status_code=202)
    async def start_sync(conn: Connection, body: SyncRequest) -> SyncRunOut:
        requested_by = _reviewer(body.requested_by).reviewer_id
        return SyncRunOut.of(get_run(conn, runner.start(conn, requested_by)))

    @app.get("/api/sync/runs", response_model=list[SyncRunOut])
    async def sync_runs(
        conn: Connection, limit: Annotated[int, Query(ge=1, le=100)] = 20
    ) -> list[SyncRunOut]:
        return [SyncRunOut.of(run) for run in recent_runs(conn, limit)]

    @app.get("/api/sync/runs/{run_id}", response_model=SyncRunOut)
    async def sync_run(conn: Connection, run_id: RowId) -> SyncRunOut:
        return SyncRunOut.of(get_run(conn, run_id))

    if frontend_dir is not None and (frontend_dir / "index.html").is_file():
        _serve_frontend(app, frontend_dir.resolve())
    return app


def _serve_frontend(app: FastAPI, root: Path) -> None:
    """Serve the built frontend for every GET path outside /api (registered last, so
    the API routes match first)."""
    index = root / "index.html"

    @app.get("/{path:path}", include_in_schema=False)
    async def frontend(path: str) -> FileResponse:
        if path == "api" or path.startswith("api/"):
            raise StarletteHTTPException(404)
        name = path.rsplit("/", 1)[-1]
        if "." not in name:
            # A page route of the application: the frontend's router handles it.
            return FileResponse(index, media_type=_WEB_TYPES[".html"])
        candidate = (root / path).resolve()
        media_type = _WEB_TYPES.get(candidate.suffix.lower())
        if media_type is None or not candidate.is_relative_to(root) or not candidate.is_file():
            raise StarletteHTTPException(404)
        return FileResponse(candidate, media_type=media_type)


def _reviewer(reviewer_id: str) -> Reviewer:
    try:
        return Reviewer(reviewer_id, "dashboard")
    except ValueError:
        raise ApiError("invalid_reviewer") from None


def _status(conn: sqlite3.Connection, row_id: int) -> str:
    return store.get_action(conn, row_id).status


async def _shielded(operation: Callable[..., Awaitable[Any]], *args: Any) -> Any:
    """Run an attempt to the end even if the request is cancelled (client gone)."""
    with anyio.CancelScope(shield=True):
        try:
            return await operation(*args)
        except WriteSessionUnavailable as exc:
            code = "mail_unavailable" if exc.server == "mail" else "crm_unavailable"
            raise ApiError(code) from None


def _attempted(report: Report) -> ReportOut:
    if report.code in _REFUSED_BEFORE_ATTEMPT:
        raise ApiError(report.code, row_id=report.row_id, status=report.status)
    return ReportOut.of(report)
