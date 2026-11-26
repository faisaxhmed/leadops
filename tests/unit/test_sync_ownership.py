"""Sync ownership: a heartbeat keeps a slow but live run from being taken over, a run
that lost ownership cannot write message results, and a hung call cannot block
syncing for ever."""

import sqlite3
import threading
import time
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import anyio
import pytest

from leadops import enquiries
from leadops.actions import store
from leadops.integrations.gmail_adapter import RawEmail
from leadops.pipeline import EnquiryResult, process_enquiry
from leadops.sync import SyncError, SyncService, get_run

from fake_crm import NOW, Clock
from fake_pipeline import PROFILE, FakeCrm, FakeDrafting, FakeExtraction, message, processed

FAST = timedelta(milliseconds=30)
NEVER = timedelta(minutes=10)


class Mailbox:
    def __init__(self, ids: list[str]) -> None:
        self.ids = ids
        self.during: dict[str, Any] = {}
        self.fail: set[str] = set()
        self.calls: list[str] = []

    async def inbox(self, limit: int) -> list[str]:
        if "listing" in self.during:
            self.during["listing"]()
        return list(self.ids)

    async def process(self, gmail_id: str) -> tuple[EnquiryResult, RawEmail]:
        self.calls.append(gmail_id)
        if gmail_id in self.during:
            self.during[gmail_id]()
        if gmail_id in self.fail:
            raise TimeoutError("late failure")
        raw = message().model_copy(update={"gmail_id": gmail_id})
        result = await process_enquiry(
            raw,
            extraction_model=FakeExtraction(),
            drafting_model=FakeDrafting(),
            profile=PROFILE,
            crm_session=FakeCrm(),
        )
        return result, raw


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "leadops.db"


@pytest.fixture
def conn(db_path: Path) -> Iterator[sqlite3.Connection]:
    connection = store.connect(db_path)
    yield connection
    connection.close()


def make(
    conn: sqlite3.Connection,
    mailbox: Mailbox,
    clock: Clock,
    heartbeat: timedelta = FAST,
    max_wait: timedelta = timedelta(minutes=20),
) -> SyncService:
    return SyncService(
        conn,
        inbox=mailbox.inbox,
        process=mailbox.process,
        max_messages=10,
        list_limit=50,
        clock=clock,
        heartbeat_interval=heartbeat,
        max_wait=max_wait,
    )


def other_start(db_path: Path, clock: Clock) -> int | str:
    """Another process (own connection) presses Sync now."""
    own = store.connect(db_path)
    try:
        return make(own, Mailbox([]), clock).start("ops.reviewer")
    except SyncError as exc:
        return exc.code
    finally:
        own.close()


def count(conn: sqlite3.Connection, table: str) -> int:
    return conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]


# A slow but live run keeps ownership


def test_a_slow_live_run_is_not_taken_over(db_path: Path, conn: sqlite3.Connection) -> None:
    clock = Clock()
    mailbox = Mailbox(["m1", "m2"])
    attempts: list[int | str] = []

    def slow() -> None:
        clock.now = NOW + timedelta(minutes=45)  # 45 minutes pass inside this message
        time.sleep(0.25)  # the heartbeat fires meanwhile
        attempts.append(other_start(db_path, clock))

    mailbox.during["m1"] = slow
    run = anyio.run(make(conn, mailbox, clock).sync, "faisa")
    assert attempts == ["sync_running"]
    assert (run.status, run.processed) == ("completed", 2)
    assert enquiries.get(conn, "m1").processing_status == "processed"  # type: ignore[union-attr]
    assert count(conn, "sync_runs") == 1


def test_a_slow_listing_is_not_taken_over(db_path: Path, conn: sqlite3.Connection) -> None:
    clock = Clock()
    mailbox = Mailbox(["m1"])
    attempts: list[int | str] = []

    def slow() -> None:
        clock.now = NOW + timedelta(minutes=45)
        time.sleep(0.25)
        attempts.append(other_start(db_path, clock))

    mailbox.during["listing"] = slow
    run = anyio.run(make(conn, mailbox, clock).sync, "faisa")
    assert attempts == ["sync_running"] and run.processed == 1


# A run that lost ownership writes nothing


def test_a_taken_over_run_cannot_write_its_late_result(
    db_path: Path, conn: sqlite3.Connection
) -> None:
    clock = Clock()
    mailbox = Mailbox(["m1", "m2"])
    taken_over: list[int | str] = []

    def owner_went_silent() -> None:
        # No heartbeat fires (interval 10 minutes): to the rest of the world this
        # process looks dead, and another one takes over.
        clock.now = NOW + timedelta(minutes=31)
        taken_over.append(other_start(db_path, clock))

    mailbox.during["m1"] = owner_went_silent
    old = anyio.run(make(conn, mailbox, clock, heartbeat=NEVER).sync, "faisa")
    (new_run,) = taken_over
    assert isinstance(new_run, int)
    assert (old.status, old.error_code, old.processed) == ("interrupted", "stale_run", 0)
    assert mailbox.calls == ["m1"]
    assert enquiries.get(conn, "m1") is None
    assert count(conn, "actions") == 0 and count(conn, "enquiries") == 0
    resumed = anyio.run(make(conn, Mailbox(["m1", "m2"]), clock).run, new_run)
    assert (resumed.status, resumed.processed) == ("completed", 2)
    assert count(conn, "actions") == 6  # Lead, Task and reply each


def test_a_taken_over_run_cannot_record_a_late_failure(
    db_path: Path, conn: sqlite3.Connection
) -> None:
    clock = Clock()
    mailbox = Mailbox(["m1"])
    mailbox.fail = {"m1"}

    def owner_went_silent() -> None:
        clock.now = NOW + timedelta(minutes=31)
        other_start(db_path, clock)

    mailbox.during["m1"] = owner_went_silent
    old = anyio.run(make(conn, mailbox, clock, heartbeat=NEVER).sync, "faisa")
    assert old.status == "interrupted" and old.failed == 0
    assert enquiries.get(conn, "m1") is None


def test_a_forced_interrupt_stops_the_heartbeat_and_the_writes(
    db_path: Path, conn: sqlite3.Connection
) -> None:
    clock = Clock()
    mailbox = Mailbox(["m1", "m2"])

    def interrupted_elsewhere() -> None:
        own = sqlite3.connect(db_path)
        own.execute(
            "UPDATE sync_runs SET status = 'interrupted', error_code = 'stale_run', "
            "finished_at = updated_at WHERE status = 'running'"
        )
        own.commit()
        own.close()
        time.sleep(0.15)  # heartbeats find the run no longer running

    mailbox.during["m1"] = interrupted_elsewhere
    run = anyio.run(make(conn, mailbox, clock).sync, "faisa")
    assert (run.status, run.error_code) == ("interrupted", "stale_run")
    assert mailbox.calls == ["m1"] and count(conn, "enquiries") == 0


# A hung call does not block syncing for ever


def test_a_hung_message_stops_refreshing_after_max_wait(
    db_path: Path, conn: sqlite3.Connection
) -> None:
    clock = Clock()
    mailbox = Mailbox(["m1"])
    outcomes: list[int | str] = []

    def hung() -> None:
        time.sleep(0.3)  # longer than max_wait: the heartbeat has stopped
        clock.now = NOW + timedelta(minutes=31)
        outcomes.append(other_start(db_path, clock))

    mailbox.during["m1"] = hung
    old = anyio.run(
        make(conn, mailbox, clock, heartbeat=timedelta(milliseconds=20), max_wait=FAST).sync,
        "faisa",
    )
    assert isinstance(outcomes[0], int)
    assert (old.status, old.error_code) == ("interrupted", "stale_run")
    assert count(conn, "enquiries") == 0 and count(conn, "actions") == 0


def test_within_max_wait_the_heartbeat_keeps_refreshing(
    db_path: Path, conn: sqlite3.Connection
) -> None:
    clock = Clock()
    mailbox = Mailbox(["m1"])
    seen: list[str] = []

    def watch() -> None:
        for minute in (5, 10):
            clock.now = NOW + timedelta(minutes=minute)
            time.sleep(0.12)
            own = sqlite3.connect(db_path)
            seen.append(own.execute("SELECT updated_at FROM sync_runs").fetchone()[0])
            own.close()

    mailbox.during["m1"] = watch
    anyio.run(make(conn, mailbox, clock).sync, "faisa")
    assert seen == [
        store.timestamp(NOW + timedelta(minutes=5)),
        store.timestamp(NOW + timedelta(minutes=10)),
    ]


# Cancellation and recovery


def test_a_cancellation_during_a_wait_stops_the_run_before_the_next_message(
    conn: sqlite3.Connection,
) -> None:
    # The worker thread cannot be abandoned: the message in progress finishes and, as
    # the run still owns syncing, its result is kept; the run then stops as interrupted
    # instead of starting the next message.
    clock = Clock()
    mailbox = Mailbox(["m1", "m2"])
    reached = threading.Event()

    def slow() -> None:
        reached.set()
        time.sleep(0.2)

    mailbox.during["m1"] = slow
    service = make(conn, mailbox, clock)

    async def cancel() -> int:
        run_id = service.start("faisa")
        async with anyio.create_task_group() as group:

            async def watcher() -> None:
                while not reached.is_set():
                    await anyio.sleep(0.005)
                group.cancel_scope.cancel()

            group.start_soon(watcher)
            await service.run(run_id)
        return run_id

    run_id = anyio.run(cancel)
    stopped = get_run(conn, run_id)
    assert (stopped.status, stopped.error_code) == ("interrupted", "interrupted")
    assert mailbox.calls == ["m1"]
    assert enquiries.get(conn, "m1").processing_status == "processed"  # type: ignore[union-attr]
    assert enquiries.get(conn, "m2") is None
    resumed = Mailbox(["m1", "m2"])
    run = anyio.run(make(conn, resumed, clock).sync, "faisa")
    assert (run.status, run.skipped, run.processed) == ("completed", 1, 1)
    assert resumed.calls == ["m2"]


def test_a_crashed_owner_is_recovered_after_stale_after(
    db_path: Path, conn: sqlite3.Connection
) -> None:
    clock = Clock()
    crashed = make(conn, Mailbox([]), clock).start("faisa")
    clock.now = NOW + timedelta(minutes=29)
    assert other_start(db_path, clock) == "sync_running"
    clock.now = NOW + timedelta(minutes=31)
    new_run = other_start(db_path, clock)
    assert isinstance(new_run, int)
    assert get_run(conn, crashed).error_code == "stale_run"
    assert (
        conn.execute("SELECT count(*) FROM sync_runs WHERE status = 'running'").fetchone()[0] == 1
    )


def test_errors_from_a_wait_keep_their_type(conn: sqlite3.Connection) -> None:
    clock = Clock()
    mailbox = Mailbox(["m1"])

    def broken() -> None:
        raise ConnectionError("listing down")

    mailbox.during["listing"] = broken
    run = anyio.run(make(conn, mailbox, clock).sync, "faisa")
    assert (run.status, run.error_code) == ("failed", "ConnectionError")


def test_heartbeat_settings_are_validated(conn: sqlite3.Connection) -> None:
    mailbox, clock = Mailbox([]), Clock()
    for heartbeat in (timedelta(0), timedelta(minutes=11)):
        with pytest.raises(ValueError):
            make(conn, mailbox, clock, heartbeat=heartbeat)
    with pytest.raises(ValueError):
        make(conn, mailbox, clock, max_wait=timedelta(0))


# Recording is atomic and guarded


def test_a_refusing_guard_writes_nothing(conn: sqlite3.Connection, db_path: Path) -> None:
    before = "\n".join(sqlite3.connect(db_path).iterdump())

    def refuse(_: sqlite3.Connection) -> None:
        raise PermissionError("not the owner")

    raw = message()
    with pytest.raises(PermissionError):
        enquiries.process_and_record(conn, processed(raw=raw), raw, now=NOW, guard=refuse)
    with pytest.raises(PermissionError):
        enquiries.record_failure(conn, "m9", "TimeoutError", now=NOW, guard=refuse)
    assert "\n".join(sqlite3.connect(db_path).iterdump()) == before
    assert not conn.in_transaction


def test_proposals_and_record_commit_together(
    conn: sqlite3.Connection, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail(*args: Any) -> None:
        raise sqlite3.OperationalError("disk full")

    monkeypatch.setattr(enquiries, "_record_processed", fail)
    raw = message()
    with pytest.raises(sqlite3.OperationalError):
        enquiries.process_and_record(conn, processed(raw=raw), raw, now=NOW)
    assert count(conn, "actions") == 0 and count(conn, "enquiries") == 0
    monkeypatch.undo()
    enquiries.process_and_record(conn, processed(raw=raw), raw, now=NOW)
    assert count(conn, "actions") == 3 and count(conn, "enquiries") == 1  # with the reply


def test_the_guard_runs_inside_the_recording_transaction(conn: sqlite3.Connection) -> None:
    seen: list[bool] = []

    def watch(inner: sqlite3.Connection) -> None:
        seen.append(inner.in_transaction)

    raw = message()
    enquiries.process_and_record(conn, processed(raw=raw), raw, now=NOW, guard=watch)
    enquiries.record_failure(conn, "m9", "TimeoutError", now=NOW, guard=watch)
    assert seen == [True, True]
