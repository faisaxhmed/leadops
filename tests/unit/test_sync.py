"""Sync now: bounded, one run at a time, skips processed messages, records progress,
keeps blocking work off the event loop and never writes to Salesforce."""

import ast
import sqlite3
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

import anyio
import pydantic
import pytest

from leadops import enquiries
from leadops.actions import store
from leadops.config import SyncSettings
from leadops.integrations.gmail_adapter import RawEmail
from leadops.pipeline import EnquiryResult, process_enquiry
from leadops.sync import SyncError, SyncService, get_run, recent_runs

from fake_crm import NOW, Clock
from fake_pipeline import PROFILE, FakeCrm, FakeDrafting, FakeExtraction, message, processed

ROOT = Path(__file__).resolve().parents[2]
SECRET = "customer secret text"


@dataclass
class Mailbox:
    """The injected inbox and processing, with failures and pauses on request."""

    ids: list[str] = field(default_factory=list)
    fail_listing: bool = False
    failing: dict[str, int] = field(default_factory=dict)
    wrong_message: set[str] = field(default_factory=set)
    blocking_seconds: float = 0.0
    before_process: Any = None
    listed_with: list[int] = field(default_factory=list)
    processed_calls: list[str] = field(default_factory=list)
    threads: set[int] = field(default_factory=set)

    async def inbox(self, limit: int) -> list[str]:
        self.listed_with.append(limit)
        if self.fail_listing:
            raise ConnectionError(SECRET)
        return list(self.ids)

    async def process(self, gmail_id: str) -> tuple[EnquiryResult, RawEmail]:
        self.processed_calls.append(gmail_id)
        self.threads.add(threading.get_ident())
        if self.before_process:
            self.before_process(gmail_id)
        if self.blocking_seconds:
            time.sleep(self.blocking_seconds)  # a synchronous Claude call blocks like this
        if self.failing.get(gmail_id, 0) > 0:
            self.failing[gmail_id] -= 1
            raise TimeoutError(SECRET)
        raw = message().model_copy(update={"gmail_id": gmail_id, "subject": f"Quote {gmail_id}"})
        result = await process_enquiry(
            raw,
            extraction_model=FakeExtraction(),
            drafting_model=FakeDrafting(),
            profile=PROFILE,
            crm_session=FakeCrm(),
        )
        if gmail_id in self.wrong_message:
            raw = raw.model_copy(update={"gmail_id": "someone-else"})
        return result, raw


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "leadops.db"


@pytest.fixture
def conn(db_path: Path) -> Iterator[sqlite3.Connection]:
    connection = store.connect(db_path)
    yield connection
    connection.close()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def mailbox() -> Mailbox:
    return Mailbox()


def service(
    conn: sqlite3.Connection,
    mailbox: Mailbox,
    clock: Clock,
    max_messages: int = 10,
    list_limit: int = 50,
) -> SyncService:
    return SyncService(
        conn,
        inbox=mailbox.inbox,
        process=mailbox.process,
        max_messages=max_messages,
        list_limit=list_limit,
        clock=clock,
    )


def sync(conn: sqlite3.Connection, mailbox: Mailbox, clock: Clock, **limits: int) -> Any:
    return anyio.run(service(conn, mailbox, clock, **limits).sync, "faisa")


def count(conn: sqlite3.Connection, table: str) -> int:
    return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


# Processing and skipping


def test_a_sync_processes_new_messages_and_records_the_run(
    conn: sqlite3.Connection, mailbox: Mailbox, clock: Clock
) -> None:
    mailbox.ids = ["m1", "m2"]
    run = sync(conn, mailbox, clock)
    assert (run.status, run.requested_by, run.error_code) == ("completed", "faisa", None)
    assert (run.listed, run.skipped, run.processed, run.failed, run.deferred) == (2, 0, 2, 0, 0)
    assert run.finished_at is not None
    assert mailbox.processed_calls == ["m1", "m2"]
    for gmail_id in ("m1", "m2"):
        record = enquiries.get(conn, gmail_id)
        assert record is not None
        assert (record.processing_status, record.subject, record.sync_run_id) == (
            "processed",
            f"Quote {gmail_id}",
            run.run_id,
        )
        linked = conn.execute(
            "SELECT count(*) FROM actions WHERE enquiry_id = ?", (gmail_id,)
        ).fetchone()[0]
        assert linked == 3  # Lead, Task and customer reply


def test_a_sync_never_approves_executes_or_writes_to_salesforce(
    conn: sqlite3.Connection, mailbox: Mailbox, clock: Clock
) -> None:
    mailbox.ids = ["m1", "m2", "m3"]
    sync(conn, mailbox, clock)
    assert count(conn, "actions") == 9  # Lead, Task and reply each
    assert {status for (status,) in conn.execute("SELECT status FROM actions")} == {"proposed"}
    assert count(conn, "authorizations") == 0
    assert count(conn, "executions") == 0


def test_the_sync_modules_have_no_write_path() -> None:
    forbidden = (
        "leadops.actions.executor",
        "leadops.actions.gate",
        "leadops.actions.authorization",
        "leadops.mcp_client",
        "leadops.integrations.salesforce_adapter",
    )
    for name in ("sync.py", "enquiries.py"):
        tree = ast.parse((ROOT / "src" / "leadops" / name).read_text(encoding="utf-8"))
        imported = {
            node.module if isinstance(node, ast.ImportFrom) else alias.name
            for node in ast.walk(tree)
            if isinstance(node, (ast.Import, ast.ImportFrom))
            for alias in node.names
        }
        assert not {module for module in imported if module and module.startswith(forbidden)}
        source = (ROOT / "src" / "leadops" / name).read_text(encoding="utf-8")
        for word in ("create_record", "open_session", "grant(", "claim(", "Executor"):
            assert word not in source


def test_processed_messages_are_skipped_without_model_calls(
    conn: sqlite3.Connection, mailbox: Mailbox, clock: Clock
) -> None:
    mailbox.ids = ["m1", "m2"]
    sync(conn, mailbox, clock)
    mailbox.ids = ["m3", "m1", "m2"]
    mailbox.processed_calls.clear()
    run = sync(conn, mailbox, clock)
    assert mailbox.processed_calls == ["m3"]
    assert (run.listed, run.skipped, run.processed) == (3, 2, 1)
    assert count(conn, "actions") == 9  # Lead, Task and reply each


def test_a_message_processed_from_the_command_line_is_skipped(
    conn: sqlite3.Connection, mailbox: Mailbox, clock: Clock
) -> None:
    raw = message().model_copy(update={"gmail_id": "m1"})
    enquiries.process_and_record(conn, processed(raw=raw), raw, now=NOW)
    mailbox.ids = ["m1"]
    run = sync(conn, mailbox, clock)
    assert mailbox.processed_calls == [] and (run.skipped, run.processed) == (1, 0)


def test_a_run_is_bounded_and_defers_the_rest(
    conn: sqlite3.Connection, mailbox: Mailbox, clock: Clock
) -> None:
    mailbox.ids = [f"m{n}" for n in range(1, 6)]
    first = sync(conn, mailbox, clock, max_messages=2, list_limit=10)
    assert mailbox.listed_with == [10]
    assert (first.processed, first.deferred, first.max_messages) == (2, 3, 2)
    assert mailbox.processed_calls == ["m1", "m2"]
    second = sync(conn, mailbox, clock, max_messages=2, list_limit=10)
    assert (second.skipped, second.processed, second.deferred) == (2, 2, 1)
    third = sync(conn, mailbox, clock, max_messages=2, list_limit=10)
    assert (third.skipped, third.processed, third.deferred) == (4, 1, 0)
    assert mailbox.processed_calls == [f"m{n}" for n in range(1, 6)]


def test_the_listing_is_capped_and_deduplicated(
    conn: sqlite3.Connection, mailbox: Mailbox, clock: Clock
) -> None:
    mailbox.ids = ["m1", "m1", "m2", "m3", "m4"]
    run = sync(conn, mailbox, clock, max_messages=3, list_limit=3)
    assert run.listed == 3
    assert mailbox.processed_calls == ["m1", "m2", "m3"]


def test_an_empty_inbox_completes_with_nothing_done(
    conn: sqlite3.Connection, mailbox: Mailbox, clock: Clock
) -> None:
    run = sync(conn, mailbox, clock)
    assert (run.status, run.listed, run.processed) == ("completed", 0, 0)


# Failures


def test_one_failing_message_does_not_stop_the_others(
    conn: sqlite3.Connection, mailbox: Mailbox, clock: Clock
) -> None:
    mailbox.ids = ["m1", "m2", "m3"]
    mailbox.failing = {"m2": 1}
    run = sync(conn, mailbox, clock)
    assert (run.status, run.processed, run.failed) == ("completed", 2, 1)
    failed = enquiries.get(conn, "m2")
    assert failed is not None
    assert (failed.processing_status, failed.attempts, failed.error_code) == (
        "failed",
        1,
        "TimeoutError",
    )
    assert conn.execute("SELECT count(*) FROM actions WHERE enquiry_id = 'm2'").fetchone()[0] == 0


def test_a_failed_message_is_retried_and_then_given_up(
    conn: sqlite3.Connection, mailbox: Mailbox, clock: Clock
) -> None:
    mailbox.ids = ["m1"]
    mailbox.failing = {"m1": 10}
    for attempt in range(1, enquiries.MAX_PROCESSING_ATTEMPTS + 1):
        run = sync(conn, mailbox, clock)
        assert run.failed == 1
        assert enquiries.get(conn, "m1").attempts == attempt  # type: ignore[union-attr]
    run = sync(conn, mailbox, clock)
    assert (run.skipped, run.processed, run.failed) == (1, 0, 0)
    assert len(mailbox.processed_calls) == enquiries.MAX_PROCESSING_ATTEMPTS


def test_a_failed_message_is_processed_on_a_later_run(
    conn: sqlite3.Connection, mailbox: Mailbox, clock: Clock
) -> None:
    mailbox.ids = ["m1"]
    mailbox.failing = {"m1": 1}
    sync(conn, mailbox, clock)
    run = sync(conn, mailbox, clock)
    assert run.processed == 1
    record = enquiries.get(conn, "m1")
    assert record is not None and (record.processing_status, record.attempts) == ("processed", 2)


def test_a_result_for_another_message_is_a_failure(
    conn: sqlite3.Connection, mailbox: Mailbox, clock: Clock
) -> None:
    mailbox.ids = ["m1"]
    mailbox.wrong_message = {"m1"}
    run = sync(conn, mailbox, clock)
    assert run.failed == 1
    assert enquiries.get(conn, "m1").error_code == "ValueError"  # type: ignore[union-attr]
    assert enquiries.get(conn, "someone-else") is None
    assert count(conn, "actions") == 0


def test_a_listing_failure_fails_the_run_without_details(
    conn: sqlite3.Connection, mailbox: Mailbox, clock: Clock, db_path: Path
) -> None:
    mailbox.fail_listing = True
    run = sync(conn, mailbox, clock)
    assert (run.status, run.error_code, run.listed) == ("failed", "ConnectionError", 0)
    assert count(conn, "enquiries") == 0
    mailbox.fail_listing = False
    mailbox.ids = ["m1"]
    mailbox.failing = {"m1": 1}
    sync(conn, mailbox, clock)
    dump = "\n".join(sqlite3.connect(db_path).iterdump())
    assert SECRET not in dump


# One run at a time


def test_a_second_start_is_refused_while_a_run_is_running(
    conn: sqlite3.Connection, mailbox: Mailbox, clock: Clock
) -> None:
    sync_service = service(conn, mailbox, clock)
    run_id = sync_service.start("faisa")
    with pytest.raises(SyncError) as raised:
        sync_service.start("ops.reviewer")
    assert raised.value.code == "sync_running"
    assert count(conn, "sync_runs") == 1
    anyio.run(sync_service.run, run_id)
    assert sync_service.start("faisa") == run_id + 1


def test_concurrent_starts_from_separate_connections_give_exactly_one_run(
    db_path: Path, conn: sqlite3.Connection, mailbox: Mailbox, clock: Clock
) -> None:
    barrier = threading.Barrier(8)
    outcomes: list[str] = []

    def start() -> None:
        own = store.connect(db_path)
        try:
            barrier.wait()
            service(own, mailbox, clock).start("faisa")
            outcomes.append("started")
        except SyncError as exc:
            outcomes.append(exc.code)
        finally:
            own.close()

    threads = [threading.Thread(target=start) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sorted(outcomes) == ["started"] + ["sync_running"] * 7
    assert (
        conn.execute("SELECT count(*) FROM sync_runs WHERE status = 'running'").fetchone()[0] == 1
    )


def test_a_start_during_a_run_is_refused(
    db_path: Path, conn: sqlite3.Connection, mailbox: Mailbox, clock: Clock
) -> None:
    refusals: list[str] = []

    def try_start(_: str) -> None:
        own = store.connect(db_path)
        try:
            service(own, mailbox, clock).start("ops.reviewer")
        except SyncError as exc:
            refusals.append(exc.code)
        finally:
            own.close()

    mailbox.ids = ["m1"]
    mailbox.before_process = try_start
    sync(conn, mailbox, clock)
    assert refusals == ["sync_running"]


# Recovery


def test_a_stale_running_run_is_interrupted_by_the_next_start(
    conn: sqlite3.Connection, mailbox: Mailbox, clock: Clock
) -> None:
    crashed = service(conn, mailbox, clock).start("faisa")
    clock.now = NOW + timedelta(minutes=29)
    with pytest.raises(SyncError):
        service(conn, mailbox, clock).start("faisa")
    clock.now = NOW + timedelta(minutes=31)
    mailbox.ids = ["m1"]
    run = sync(conn, mailbox, clock)
    assert run.status == "completed"
    old = get_run(conn, crashed)
    assert (old.status, old.error_code, old.finished_at) == (
        "interrupted",
        "stale_run",
        store.timestamp(clock.now),
    )


def test_a_cancelled_run_is_interrupted_and_the_next_run_continues(
    conn: sqlite3.Connection, mailbox: Mailbox, clock: Clock
) -> None:
    mailbox.ids = ["m1", "m2", "m3"]
    sync_service = service(conn, mailbox, clock)

    reached_m2 = threading.Event()

    def signal(gmail_id: str) -> None:
        # Runs in the worker thread: only signal; the event loop does the cancelling.
        if gmail_id == "m2":
            reached_m2.set()
            time.sleep(0.1)

    async def cancel_during_m2() -> int:
        run_id = sync_service.start("faisa")
        async with anyio.create_task_group() as group:

            async def watcher() -> None:
                while not reached_m2.is_set():
                    await anyio.sleep(0.005)
                group.cancel_scope.cancel()

            group.start_soon(watcher)
            await sync_service.run(run_id)
        return run_id

    mailbox.before_process = signal
    run_id = anyio.run(cancel_during_m2)

    stopped = get_run(conn, run_id)
    assert (stopped.status, stopped.error_code) == ("interrupted", "interrupted")
    assert stopped.processed >= 1 and stopped.finished_at is not None
    mailbox.before_process = None
    done_before = {e.gmail_id for e in enquiries.recent(conn) if e.processing_status == "processed"}
    mailbox.processed_calls.clear()
    run = sync(conn, mailbox, clock)
    assert run.status == "completed"
    assert set(mailbox.processed_calls) == {"m1", "m2", "m3"} - done_before
    assert {e.gmail_id for e in enquiries.recent(conn)} == {"m1", "m2", "m3"}
    assert count(conn, "actions") == 9  # Lead, Task and reply each


def test_a_run_taken_over_as_stale_stops_without_overwriting(
    db_path: Path, conn: sqlite3.Connection, mailbox: Mailbox, clock: Clock
) -> None:
    mailbox.ids = ["m1", "m2"]

    def take_over(gmail_id: str) -> None:
        if gmail_id == "m1":
            own = sqlite3.connect(db_path)
            own.execute(
                "UPDATE sync_runs SET status = 'interrupted', error_code = 'stale_run', "
                "finished_at = updated_at WHERE status = 'running'"
            )
            own.commit()
            own.close()

    mailbox.before_process = take_over
    run = sync(conn, mailbox, clock)
    assert (run.status, run.error_code) == ("interrupted", "stale_run")
    assert mailbox.processed_calls == ["m1"]


def test_finished_runs_cannot_change_or_be_deleted(
    conn: sqlite3.Connection, mailbox: Mailbox, clock: Clock
) -> None:
    run = sync(conn, mailbox, clock)
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("UPDATE sync_runs SET processed = 99 WHERE run_id = ?", (run.run_id,))
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("DELETE FROM sync_runs")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO sync_runs (status, requested_by, max_messages, started_at, updated_at) "
            "VALUES ('completed', 'x', 1, 't', 't')"
        )
    assert get_run(conn, run.run_id) == run


# Event loop


def test_blocking_processing_runs_off_the_event_loop(
    conn: sqlite3.Connection, mailbox: Mailbox, clock: Clock
) -> None:
    mailbox.ids = ["m1", "m2"]
    mailbox.blocking_seconds = 0.4
    ticks: list[float] = []
    loop_thread: list[int] = []

    async def main() -> None:
        loop_thread.append(threading.get_ident())
        async with anyio.create_task_group() as group:

            async def ticker() -> None:
                while True:
                    ticks.append(time.monotonic())
                    await anyio.sleep(0.02)

            group.start_soon(ticker)
            await service(conn, mailbox, clock).sync("faisa")
            group.cancel_scope.cancel()

    started = time.monotonic()
    anyio.run(main)
    elapsed = time.monotonic() - started
    assert elapsed >= 0.8
    assert len(ticks) >= 20
    assert max(b - a for a, b in zip(ticks, ticks[1:], strict=False)) < 0.3
    assert loop_thread[0] not in mailbox.threads


# Limits and lookups


def test_limits_are_validated() -> None:
    with pytest.raises(ValueError):
        SyncService(None, inbox=None, process=None, max_messages=0, list_limit=5)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        SyncService(None, inbox=None, process=None, max_messages=6, list_limit=5)  # type: ignore[arg-type]
    assert SyncSettings().sync_max_messages == 10 and SyncSettings().sync_list_limit == 50
    for values in (
        {"sync_max_messages": 0},
        {"sync_max_messages": 26},
        {"sync_list_limit": 101},
        {"sync_max_messages": 20, "sync_list_limit": 10},
    ):
        with pytest.raises(pydantic.ValidationError):
            SyncSettings(**values)


def test_runs_are_listed_newest_first_and_unknown_runs_are_not_found(
    conn: sqlite3.Connection, mailbox: Mailbox, clock: Clock
) -> None:
    first = sync(conn, mailbox, clock)
    second = sync(conn, mailbox, clock)
    assert [run.run_id for run in recent_runs(conn)] == [second.run_id, first.run_id]
    with pytest.raises(SyncError) as raised:
        get_run(conn, 999)
    assert raised.value.code == "not_found"
