"""Manual "Sync now": fetch new enquiries from Gmail, process them and store proposals.

One run:
1. start() records a running sync run. At most one run can be running (a partial
   unique index, so also across processes); a second start is refused with
   sync_running. A running run that has made no progress for stale_after is first
   marked interrupted, so a crashed process cannot block syncing for ever.
2. run() lists at most list_limit message IDs matching the inbound query, skips every
   message already processed (or out of processing attempts), and processes at most
   max_messages of the rest in listing order; the remainder is counted as deferred
   to a later run. Each message is processed and recorded on its own: a
   failure is recorded for that message and the run continues.
3. The run ends completed (even if some messages failed), failed (the listing itself
   failed, or the model rejected the configuration: the run stops at the first such
   message and records nothing for it) or interrupted (cancelled, or taken over as
   stale). Progress counts are written after every message. A temporary model failure
   counts as a failed message and is retried by later runs (enquiries.disposition).

Listing and processing run in a worker thread with their own event loop, because the
pipeline's Claude calls are synchronous: the caller's event loop stays responsive.
Database writes happen only in the caller's thread, on the caller's connection.

Ownership. A run owns syncing while its row is running. While it waits for the listing
or a message, a heartbeat on the caller's event loop refreshes updated_at every
heartbeat_interval, so a slow but live run is never taken over as stale. Every
message's results (proposals and the enquiry record, or a failed attempt) are written
in one transaction that first refreshes updated_at only if the run is still running;
if it is not, the transaction writes nothing and the run stops. Because that
transaction takes the write lock first, a takeover happens either before it (nothing
written) or after it (written while owned), never in between.

Cancellation. A worker thread cannot be abandoned, so a cancellation that arrives while
a message is being processed takes effect when that message's worker returns: its
result is still recorded (the run still owns syncing) and the run stops as interrupted
before the next message.

No permanent hang. The heartbeat refreshes a run for at most max_wait per wait. If a
listing or message takes longer (a hung external call), the run stops refreshing,
becomes stale after stale_after and can be taken over, and if the hung call ever
returns, its results are refused by the ownership check. So a hung call blocks new
syncs for at most max_wait + stale_after (by default 20 + 30 minutes). The worker
thread itself cannot be cancelled; bounding the external calls inside it is the job of
the live inbox and process functions (client timeouts on MCP session start-up and tool
calls, and on Gmail API requests; Claude calls are already bounded by their SDK
timeout and retry settings).

Sync only reads Gmail and the CRM (through the injected inbox and process callables,
which use read-mode sessions) and writes enquiry records, sync runs and proposed
actions. It never approves, executes or writes to Salesforce.
"""

import sqlite3
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import anyio
import anyio.to_thread

from leadops import enquiries
from leadops.actions import store
from leadops.integrations.gmail_adapter import RawEmail
from leadops.pipeline import EnquiryResult

STALE_RUN_AFTER = timedelta(minutes=30)
HEARTBEAT_INTERVAL = timedelta(seconds=60)
MAX_WAIT = timedelta(minutes=20)

Inbox = Callable[[int], Awaitable[list[str]]]
Process = Callable[[str], Awaitable[tuple[EnquiryResult, RawEmail]]]


class SyncError(Exception):
    """A sync could not be started or found. code is a fixed reason code."""

    def __init__(self, code: str) -> None:
        super().__init__(f"Sync refused: {code}")
        self.code = code


@dataclass(frozen=True)
class SyncRun:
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


_RUN_COLUMNS = (
    "run_id, status, requested_by, max_messages, listed, skipped, processed, failed, "
    "deferred, error_code, started_at, updated_at, finished_at"
)


def get_run(conn: sqlite3.Connection, run_id: int) -> SyncRun:
    row = conn.execute(f"SELECT {_RUN_COLUMNS} FROM sync_runs WHERE run_id = ?", (run_id,))
    found = row.fetchone()
    if found is None:
        raise SyncError("not_found")
    return SyncRun(*found)


def recent_runs(conn: sqlite3.Connection, limit: int = 20) -> tuple[SyncRun, ...]:
    rows = conn.execute(
        f"SELECT {_RUN_COLUMNS} FROM sync_runs ORDER BY run_id DESC LIMIT ?", (limit,)
    ).fetchall()
    return tuple(SyncRun(*row) for row in rows)


class _RunEnded(Exception):
    """The run is no longer running (taken over as stale); stop without writing."""


class _ConfigurationProblem(Exception):
    """The model rejected the configuration; every further message would fail too."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class SyncService:
    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        inbox: Inbox,
        process: Process,
        max_messages: int,
        list_limit: int,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        stale_after: timedelta = STALE_RUN_AFTER,
        heartbeat_interval: timedelta = HEARTBEAT_INTERVAL,
        max_wait: timedelta = MAX_WAIT,
    ) -> None:
        if not 1 <= max_messages <= list_limit:
            raise ValueError("max_messages must be at least 1 and at most list_limit")
        if not (timedelta(0) < heartbeat_interval and heartbeat_interval * 3 <= stale_after):
            raise ValueError("heartbeat_interval must be positive and at most stale_after / 3")
        if max_wait <= timedelta(0):
            raise ValueError("max_wait must be positive")
        self._conn = conn
        self._inbox = inbox
        self._process = process
        self._max_messages = max_messages
        self._list_limit = list_limit
        self._clock = clock
        self._stale_after = stale_after
        self._heartbeat_seconds = heartbeat_interval.total_seconds()
        self._max_wait_seconds = max_wait.total_seconds()

    def start(self, requested_by: str) -> int:
        """Record a new running run and return its ID; sync_running if one is running."""
        now = self._clock()
        at = store.timestamp(now)
        cutoff = store.timestamp(now - self._stale_after)
        try:
            with store.transaction(self._conn):
                self._conn.execute(
                    """UPDATE sync_runs SET status = 'interrupted', error_code = 'stale_run',
                           updated_at = ?, finished_at = ?
                       WHERE status = 'running' AND updated_at < ?""",
                    (at, at, cutoff),
                )
                cursor = self._conn.execute(
                    """INSERT INTO sync_runs (status, requested_by, max_messages, started_at,
                           updated_at)
                       VALUES ('running', ?, ?, ?, ?)""",
                    (requested_by, self._max_messages, at, at),
                )
        except sqlite3.IntegrityError:
            raise SyncError("sync_running") from None
        return int(cursor.lastrowid)  # type: ignore[arg-type]

    async def run(self, run_id: int) -> SyncRun:
        """Carry out a started run. Returns the finished run."""
        counts = {"listed": 0, "skipped": 0, "processed": 0, "failed": 0, "deferred": 0}
        try:
            try:
                listed = await self._waiting(run_id, self._inbox, self._list_limit)
            except Exception as exc:
                self._finish(run_id, "failed", counts, type(exc).__name__)
                return get_run(self._conn, run_id)
            listed = list(dict.fromkeys(listed))[: self._list_limit]
            todo = enquiries.needs_processing(self._conn, listed)
            batch = todo[: self._max_messages]
            counts.update(
                listed=len(listed),
                skipped=len(listed) - len(todo),
                deferred=len(todo) - len(batch),
            )
            self._progress(run_id, counts)
            for gmail_id in batch:
                await self._one(run_id, gmail_id, counts)
                self._progress(run_id, counts)
            self._finish(run_id, "completed", counts, None)
        except _ConfigurationProblem as problem:
            self._finish(run_id, "failed", counts, problem.code)
        except _RunEnded:
            pass
        except BaseException:
            # Cancelled or crashed: close the run so the next sync can start at once.
            self._finish(run_id, "interrupted", counts, "interrupted", quiet=True)
            raise
        return get_run(self._conn, run_id)

    async def sync(self, requested_by: str) -> SyncRun:
        return await self.run(self.start(requested_by))

    async def _one(self, run_id: int, gmail_id: str, counts: dict[str, int]) -> None:
        owned = self._owned(run_id)
        try:
            started = time.perf_counter()
            result, raw = await self._waiting(run_id, self._process, gmail_id)
            # Fetching the message and running the pipeline: no human time is included.
            elapsed_ms = (time.perf_counter() - started) * 1000
            if raw.gmail_id != gmail_id:
                raise ValueError("the processed message is not the one requested")
            recorded = enquiries.process_and_record(
                self._conn,
                result,
                raw,
                now=self._clock(),
                run_id=run_id,
                guard=owned,
                processing_ms=elapsed_ms,
            )
        except _RunEnded:
            raise
        except Exception as exc:
            enquiries.record_failure(
                self._conn,
                gmail_id,
                type(exc).__name__,
                now=self._clock(),
                run_id=run_id,
                guard=owned,
            )
            counts["failed"] += 1
            return
        kind = recorded.disposition.kind
        if kind == "configuration":
            raise _ConfigurationProblem(recorded.disposition.code or "model_configuration")
        counts["processed" if kind == "processed" else "failed"] += 1

    async def _waiting(self, run_id: int, function: Callable[..., Any], argument: Any) -> Any:
        """function(argument) in a worker thread, with the heartbeat running meanwhile.

        Errors are re-raised as themselves, not wrapped in an exception group. The
        heartbeat is stopped with an event, not by cancelling a scope, so a cancellation
        from outside always reaches the caller.
        """
        outcome: Any = None
        error: Exception | None = None
        done = anyio.Event()
        async with anyio.create_task_group() as group:
            group.start_soon(self._heartbeat, run_id, done)
            try:
                outcome = await anyio.to_thread.run_sync(anyio.run, function, argument)
            except Exception as exc:
                error = exc
            finally:
                done.set()
        if error is not None:
            raise error
        return outcome

    async def _heartbeat(self, run_id: int, done: anyio.Event) -> None:
        """Refresh updated_at while the run still owns syncing, for at most max_wait."""
        started = anyio.current_time()
        while True:
            with anyio.move_on_after(self._heartbeat_seconds):
                await done.wait()
            if done.is_set():
                return
            if anyio.current_time() - started >= self._max_wait_seconds:
                return
            if not self._touch(self._conn, run_id):
                return

    def _touch(self, conn: sqlite3.Connection, run_id: int) -> bool:
        cursor = conn.execute(
            "UPDATE sync_runs SET updated_at = ? WHERE run_id = ? AND status = 'running'",
            (store.timestamp(self._clock()), run_id),
        )
        return cursor.rowcount == 1

    def _owned(self, run_id: int) -> enquiries.Guard:
        """The ownership check run first inside each message's recording transaction."""

        def guard(conn: sqlite3.Connection) -> None:
            if not self._touch(conn, run_id):
                raise _RunEnded

        return guard

    def _progress(self, run_id: int, counts: dict[str, int]) -> None:
        cursor = self._conn.execute(
            """UPDATE sync_runs SET listed = ?, skipped = ?, processed = ?, failed = ?,
                   deferred = ?, updated_at = ?
               WHERE run_id = ? AND status = 'running'""",
            (*counts.values(), store.timestamp(self._clock()), run_id),
        )
        if cursor.rowcount != 1:
            raise _RunEnded

    def _finish(
        self,
        run_id: int,
        status: str,
        counts: dict[str, int],
        error_code: str | None,
        quiet: bool = False,
    ) -> None:
        at = store.timestamp(self._clock())
        try:
            self._conn.execute(
                """UPDATE sync_runs SET status = ?, listed = ?, skipped = ?, processed = ?,
                       failed = ?, deferred = ?, error_code = ?, updated_at = ?,
                       finished_at = ?
                   WHERE run_id = ? AND status = 'running'""",
                (status, *counts.values(), error_code, at, at, run_id),
            )
        except sqlite3.Error:
            if not quiet:
                raise
