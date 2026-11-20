import logging
import sqlite3
import threading
from collections.abc import Callable, Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import anyio
import pytest
from mcp.shared.memory import create_connected_server_and_client_session

from leadops.actions import gate as gate_module
from leadops.actions import store
from leadops.actions.authorization import AuthorizationService, Reviewer
from leadops.actions.executor import Executor, McpWriteTools, Report
from leadops.actions.gate import Gate
from leadops.integrations.salesforce_adapter import (
    SalesforceAPIError,
    SalesforceWriteFailed,
    SalesforceWriteUncertain,
)
from leadops.mcp_servers import crm_server

from action_factories import lead_envelope, task_envelope
from fake_crm import NOW, SECRET_MESSAGE, Clock, FakeSalesforce, Searches

TTL = timedelta(hours=24)
FAISA = Reviewer("faisa", "cli")
KINDS = {"create_lead": "crm.create_lead", "create_followup_task": "crm.create_followup_task"}


class GateTools:
    """The write tools called in-process on a real gate, with failures injected."""

    def __init__(self, gate: Gate) -> None:
        self.gate = gate
        self.calls: list[str] = []
        self.fail_before = False
        self.fail_after = False
        self.reply: dict[str, Any] | None = None
        self.skip_server = False
        self.before: Callable[[], None] | None = None

    async def call(self, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        self.calls.append(name)
        if self.before:
            self.before()
        if self.fail_before:
            raise ConnectionError("pipe closed")
        if not self.skip_server:
            if name == "reconcile_action":
                result = self.gate.reconcile(arguments["action_row"], arguments["payload_hash"])
            else:
                result = self.gate.execute(
                    KINDS[name],  # type: ignore[arg-type]
                    arguments["execution_id"],
                    arguments["claim_token"],
                    arguments["payload_hash"],
                )
        if self.fail_after:
            raise TimeoutError("response lost")
        return self.reply if self.reply is not None else result.model_dump()


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "leadops.db"


@pytest.fixture
def conn(db_path: Path) -> Iterator[sqlite3.Connection]:
    connection = store.connect(db_path)
    yield connection
    connection.close()


@pytest.fixture
def sf() -> FakeSalesforce:
    return FakeSalesforce()


@pytest.fixture
def searches() -> Searches:
    return Searches()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def tools(
    db_path: Path, conn: sqlite3.Connection, sf: FakeSalesforce, searches: Searches, clock: Clock
) -> Iterator[GateTools]:
    readonly, consumer = crm_server.open_store(db_path)
    yield GateTools(Gate(readonly, consumer, lambda: sf, searches, clock))
    readonly.close()
    consumer.close()


@pytest.fixture
def executor(conn: sqlite3.Connection, tools: GateTools, clock: Clock) -> Executor:
    return Executor(conn, tools, clock=clock, stale_after=timedelta(minutes=5))


def approved(
    conn: sqlite3.Connection,
    envelope: Any = None,
    depends_on: int | None = None,
    now: Any = NOW,
) -> int:
    row_id = store.insert_proposal(
        conn, envelope or lead_envelope(), actor="proposer", now=now, depends_on=depends_on
    )
    grant(conn, row_id, now)
    return row_id


def grant(conn: sqlite3.Connection, row_id: int, now: Any = NOW) -> None:
    service = AuthorizationService(conn, ttl=TTL, clock=lambda: now)
    service.grant(row_id, store.get_action(conn, row_id).payload_hash, FAISA)


def execute(executor: Executor, row_id: int) -> Report:
    return anyio.run(executor.execute, row_id, FAISA)


def reconcile(executor: Executor, row_id: int) -> Report:
    return anyio.run(executor.reconcile, row_id)


def execution(conn: sqlite3.Connection, row_id: int, attempt: int) -> tuple:
    return conn.execute(
        "SELECT consumed_at IS NOT NULL, voided_at IS NOT NULL, outcome FROM executions "
        "WHERE action_row = ? AND attempt = ?",
        (row_id, attempt),
    ).fetchone()


def status(conn: sqlite3.Connection, row_id: int) -> str:
    return store.get_action(conn, row_id).status


def events(conn: sqlite3.Connection, row_id: int) -> list[tuple]:
    return list(
        conn.execute(
            "SELECT from_status, to_status, actor, error_code FROM action_events "
            "WHERE action_row = ? ORDER BY event_id",
            (row_id,),
        )
    )


# Successful execution


def test_lead_execution_succeeds_and_is_attributed_to_the_person(
    conn: sqlite3.Connection, executor: Executor, sf: FakeSalesforce
) -> None:
    row_id = approved(conn)
    report = execute(executor, row_id)
    assert (report.status, report.code, report.attempt) == ("succeeded", None, 1)
    assert report.record_id == sf.records["Lead"][0]["Id"]
    assert store.get_action(conn, row_id).external_id == report.record_id
    assert events(conn, row_id)[-2:] == [
        ("approved", "executing", "human:faisa", None),
        ("executing", "succeeded", "executor", None),
    ]
    assert len(sf.posts) == 1


def test_only_approved_actions_can_be_executed(
    conn: sqlite3.Connection, executor: Executor, sf: FakeSalesforce, tools: GateTools
) -> None:
    row_id = store.insert_proposal(conn, lead_envelope(), actor="proposer", now=NOW)
    report = execute(executor, row_id)
    assert (report.status, report.code) == ("proposed", "not_claimable")
    assert tools.calls == [] and sf.posts == []


def test_a_succeeded_action_cannot_be_executed_again(
    conn: sqlite3.Connection, executor: Executor, sf: FakeSalesforce
) -> None:
    row_id = approved(conn)
    execute(executor, row_id)
    report = execute(executor, row_id)
    assert (report.status, report.code) == ("succeeded", "not_claimable")
    assert len(sf.posts) == 1


def test_concurrent_executions_write_once(
    db_path: Path, conn: sqlite3.Connection, sf: FakeSalesforce, searches: Searches, clock: Clock
) -> None:
    row_id = approved(conn)
    count = 6
    barrier = threading.Barrier(count)
    reports: list[Any] = [None] * count

    def worker(index: int) -> None:
        connection = store.connect(db_path)
        readonly, consumer = crm_server.open_store(db_path)
        try:
            tools = GateTools(Gate(readonly, consumer, lambda: sf, searches, clock))
            executor = Executor(connection, tools, clock=clock)
            barrier.wait()
            reports[index] = execute(executor, row_id)
        finally:
            for item in (connection, readonly, consumer):
                item.close()

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    codes = sorted(str(report.code) for report in reports)
    assert codes.count("None") == 1, reports
    assert codes.count("not_claimable") == count - 1
    assert len(sf.posts) == 1
    assert status(conn, row_id) == "succeeded"


# Refusals: nothing consumed, the claim is voided


def test_task_writes_stay_blocked_until_the_key_is_unique(
    conn: sqlite3.Connection, executor: Executor, sf: FakeSalesforce
) -> None:
    lead_row = approved(conn)
    execute(executor, lead_row)
    sf.unique["Task"] = False
    task_row = approved(conn, task_envelope(), depends_on=lead_row)
    report = execute(executor, task_row)
    assert (report.status, report.code) == ("approved", "key_field_not_unique")
    assert execution(conn, task_row, 1) == (0, 1, None)
    assert [post[0] for post in sf.posts] == ["Lead"]
    sf.unique["Task"] = True
    report = execute(executor, task_row)
    assert (report.status, report.attempt) == ("succeeded", 2)


def test_a_refusal_that_needs_a_person_goes_to_review(
    conn: sqlite3.Connection, executor: Executor, sf: FakeSalesforce
) -> None:
    # A task for a new Lead stored without its dependency.
    row_id = approved(conn, task_envelope())
    report = execute(executor, row_id)
    assert (report.status, report.code) == ("needs_review", "dependency_not_met")
    assert execution(conn, row_id, 1) == (0, 1, None)
    assert sf.posts == []


def test_expiry_during_execution_returns_the_action_for_a_fresh_grant(
    conn: sqlite3.Connection, executor: Executor, tools: GateTools, clock: Clock, sf
) -> None:
    row_id = approved(conn)

    def expire() -> None:
        clock.now = NOW + TTL

    tools.before = expire
    report = execute(executor, row_id)
    assert (report.status, report.code) == ("approved", "expired")
    assert store.expire_approvals(conn, now=clock.now) == [row_id]
    assert sf.posts == []


# Lost replies: the store, not the reply, decides


def test_a_call_that_never_reached_the_server_is_voided(
    conn: sqlite3.Connection, executor: Executor, tools: GateTools, sf: FakeSalesforce
) -> None:
    row_id = approved(conn)
    tools.fail_before = True
    report = execute(executor, row_id)
    assert (report.status, report.code) == ("approved", "tool_call_failed")
    assert execution(conn, row_id, 1) == (0, 1, None)
    assert sf.posts == []


def test_a_lost_reply_after_success_is_settled_from_the_store(
    conn: sqlite3.Connection, executor: Executor, tools: GateTools, sf: FakeSalesforce
) -> None:
    row_id = approved(conn)
    tools.fail_after = True
    report = execute(executor, row_id)
    assert report.status == "succeeded"
    assert report.record_id == sf.records["Lead"][0]["Id"]


def test_a_lost_reply_after_an_uncertain_write_is_uncertain(
    conn: sqlite3.Connection, executor: Executor, tools: GateTools, sf: FakeSalesforce
) -> None:
    sf.create_effects.append(SalesforceWriteUncertain(None, "TIMEOUT", "x"))
    tools.fail_after = True
    report = execute(executor, approved(conn))
    assert (report.status, report.code) == ("outcome_unknown", "TIMEOUT")


def test_a_malformed_reply_is_settled_from_the_store(
    conn: sqlite3.Connection, executor: Executor, tools: GateTools
) -> None:
    tools.reply = {"status": "done", "extra": True}
    assert execute(executor, approved(conn)).status == "succeeded"


def test_a_success_reply_without_a_server_record_is_not_trusted(
    conn: sqlite3.Connection, executor: Executor, tools: GateTools, sf: FakeSalesforce
) -> None:
    row_id = approved(conn)
    tools.skip_server = True
    tools.reply = {"status": "succeeded", "code": None, "record_id": "00QjV0000000000001"}
    report = execute(executor, row_id)
    assert (report.status, report.code) == ("approved", "outcome_not_recorded")
    assert execution(conn, row_id, 1) == (0, 1, None)
    assert sf.posts == []


def test_a_tool_error_after_consumption_is_uncertain(
    conn: sqlite3.Connection,
    executor: Executor,
    sf: FakeSalesforce,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    row_id = approved(conn)

    def crash(*args: Any, **kwargs: Any) -> bool:
        raise sqlite3.OperationalError("disk I/O error")

    # Salesforce created the record, then the server failed before recording it.
    monkeypatch.setattr(gate_module.store, "record_outcome", crash)
    report = execute(executor, row_id)
    monkeypatch.undo()
    assert (report.status, report.code) == ("outcome_unknown", "tool_call_failed")
    assert execution(conn, row_id, 1) == (1, 0, None)
    reconciled = reconcile(executor, row_id)
    assert (reconciled.status, reconciled.record_id) == ("succeeded", sf.records["Lead"][0]["Id"])
    assert len(sf.posts) == 1


# Outcome semantics


@pytest.mark.parametrize(
    ("effect", "expected_status", "code"),
    [
        (SalesforceWriteUncertain(None, "TIMEOUT", SECRET_MESSAGE), "outcome_unknown", "TIMEOUT"),
        (
            SalesforceWriteUncertain(503, "SERVER_UNAVAILABLE", SECRET_MESSAGE),
            "outcome_unknown",
            "SERVER_UNAVAILABLE",
        ),
        (
            SalesforceWriteFailed(400, "FIELD_CUSTOM_VALIDATION_EXCEPTION", SECRET_MESSAGE),
            "failed",
            "FIELD_CUSTOM_VALIDATION_EXCEPTION",
        ),
        (
            SalesforceWriteFailed(400, "DUPLICATE_VALUE", SECRET_MESSAGE),
            "failed",
            "DUPLICATE_VALUE",
        ),
        (ValueError("bad field"), "needs_review", "invalid_fields"),
    ],
)
def test_outcomes_keep_distinct_statuses(
    conn: sqlite3.Connection,
    executor: Executor,
    sf: FakeSalesforce,
    caplog: pytest.LogCaptureFixture,
    effect: Exception,
    expected_status: str,
    code: str,
) -> None:
    sf.create_effects.append(effect)
    with caplog.at_level(logging.DEBUG):
        report = execute(executor, approved(conn))
    assert (report.status, report.code) == (expected_status, code)
    for text in ("kari@", "Fjord Bakeri", "duplicate value found"):
        assert text not in caplog.text
        assert text not in str(report)


def test_changed_crm_data_needs_review_and_is_never_retried(
    conn: sqlite3.Connection, executor: Executor, searches: Searches, sf: FakeSalesforce
) -> None:
    searches.results[("email", "kari@fjordbakeri.no")] = ["003jV000004XyZaQAK"]
    row_id = approved(conn)
    report = execute(executor, row_id)
    assert (report.status, report.code) == ("needs_review", "crm_changed")
    assert executor.allow_retry(row_id, FAISA).code == "retry_not_allowed"
    assert execute(executor, row_id).code == "not_claimable"
    assert sf.posts == []


def test_not_sent_is_retried_only_after_a_person_allows_it(
    conn: sqlite3.Connection, executor: Executor, searches: Searches, sf: FakeSalesforce
) -> None:
    searches.results[("email", "kari@fjordbakeri.no")] = None
    row_id = approved(conn)
    report = execute(executor, row_id)
    assert (report.status, report.code) == ("not_sent", "revalidation_failed")
    assert execute(executor, row_id).code == "not_claimable"
    searches.results.clear()
    allowed = executor.allow_retry(row_id, Reviewer("ops.reviewer", "cli"))
    assert allowed.status == "retry_allowed"
    assert events(conn, row_id)[-1][2] == "human:ops.reviewer"
    report = execute(executor, row_id)
    assert (report.status, report.attempt) == ("succeeded", 2)
    assert len(sf.posts) == 1


def test_permanent_failures_are_never_retried(
    conn: sqlite3.Connection, executor: Executor, sf: FakeSalesforce
) -> None:
    sf.create_effects.append(SalesforceWriteFailed(400, "DUPLICATES_DETECTED", "x"))
    row_id = approved(conn)
    assert execute(executor, row_id).status == "failed"
    assert executor.allow_retry(row_id, FAISA).code == "retry_not_allowed"
    assert reconcile(executor, row_id).code == "not_reconcilable"
    assert execute(executor, row_id).code == "not_claimable"
    assert len(sf.posts) == 1


def test_temporary_failures_can_be_retried_by_a_person(
    conn: sqlite3.Connection, executor: Executor, sf: FakeSalesforce
) -> None:
    sf.create_effects.append(SalesforceWriteFailed(403, "REQUEST_LIMIT_EXCEEDED", "x"))
    row_id = approved(conn)
    assert execute(executor, row_id).code == "REQUEST_LIMIT_EXCEEDED"
    assert executor.allow_retry(row_id, FAISA).status == "retry_allowed"
    assert execute(executor, row_id).status == "succeeded"


# Uncertain outcomes and reconciliation


def test_an_uncertain_write_is_never_retried_automatically(
    conn: sqlite3.Connection, executor: Executor, tools: GateTools, sf: FakeSalesforce
) -> None:
    sf.create_effects.append(SalesforceWriteUncertain(None, "TIMEOUT", "x"))
    row_id = approved(conn)
    assert execute(executor, row_id).status == "outcome_unknown"
    assert execute(executor, row_id).code == "not_claimable"
    assert executor.allow_retry(row_id, FAISA).code == "retry_not_allowed"
    assert tools.calls == ["create_lead"]
    assert len(sf.posts) == 1


def test_absent_after_an_uncertain_write_allows_a_retry_by_a_person(
    conn: sqlite3.Connection, executor: Executor, sf: FakeSalesforce
) -> None:
    sf.create_effects.append(SalesforceWriteUncertain(None, "TIMEOUT", "x"))
    sf.create_effects.append(SalesforceWriteUncertain(None, "TIMEOUT", "x"))
    # The fake stores nothing on a TIMEOUT effect, so the record is absent.
    row_id = approved(conn)
    execute(executor, row_id)
    report = reconcile(executor, row_id)
    assert (report.status, report.code) == ("retry_allowed", "record_absent")
    assert events(conn, row_id)[-1][1:3] == ("retry_allowed", "executor")
    assert execute(executor, row_id).attempt == 2


def test_a_matching_record_completes_the_action(
    conn: sqlite3.Connection, executor: Executor, sf: FakeSalesforce
) -> None:
    sf.create_effects.append("store_then_timeout")
    row_id = approved(conn)
    assert execute(executor, row_id).status == "outcome_unknown"
    report = reconcile(executor, row_id)
    assert (report.status, report.record_id) == ("succeeded", sf.records["Lead"][0]["Id"])
    assert len(sf.posts) == 1


@pytest.mark.parametrize(
    ("change", "code"),
    [
        (lambda records: records[0].update(Company="Someone Else"), "record_differs"),
        (lambda records: records[0].update(Email="other@fjordbakeri.no"), "record_differs"),
        (lambda records: records.append(dict(records[0])), "multiple_records"),
    ],
)
def test_a_record_that_does_not_match_needs_review(
    conn: sqlite3.Connection,
    executor: Executor,
    sf: FakeSalesforce,
    change: Callable[[list[dict[str, Any]]], None],
    code: str,
) -> None:
    sf.create_effects.append("store_then_timeout")
    row_id = approved(conn)
    execute(executor, row_id)
    change(sf.records["Lead"])
    report = reconcile(executor, row_id)
    assert (report.status, report.code) == ("needs_review", code)


def test_a_failed_lookup_is_never_read_as_absence(
    conn: sqlite3.Connection, executor: Executor, tools: GateTools, sf: FakeSalesforce
) -> None:
    sf.create_effects.append(SalesforceWriteUncertain(None, "TIMEOUT", "x"))
    row_id = approved(conn)
    execute(executor, row_id)
    sf.find_error = SalesforceAPIError(None, "TIMEOUT", SECRET_MESSAGE)
    report = reconcile(executor, row_id)
    assert (report.status, report.code) == ("outcome_unknown", "lookup_failed")
    sf.find_error = None
    tools.fail_before = True
    assert reconcile(executor, row_id).code == "lookup_failed"
    tools.fail_before = False
    tools.reply = {"status": "absent", "unexpected": 1}
    assert reconcile(executor, row_id).code == "lookup_failed"
    assert status(conn, row_id) == "outcome_unknown"


def test_duplicate_value_is_reconciled_not_counted_as_success(
    conn: sqlite3.Connection, executor: Executor, sf: FakeSalesforce
) -> None:
    sf.create_effects.append(SalesforceWriteFailed(400, "DUPLICATE_VALUE", SECRET_MESSAGE))
    row_id = approved(conn)
    assert execute(executor, row_id).status == "failed"
    report = reconcile(executor, row_id)
    assert (report.status, report.code) == ("needs_review", "key_not_found")


def test_duplicate_value_with_an_equal_record_completes(
    conn: sqlite3.Connection, executor: Executor, sf: FakeSalesforce
) -> None:
    envelope = lead_envelope()
    sf.create_effects.append(SalesforceWriteFailed(400, "DUPLICATE_VALUE", "x"))
    row_id = approved(conn, envelope)
    execute(executor, row_id)
    sf.records["Lead"].append({"Id": "00QjV0000000000777", **gate_module.lead_fields(envelope)})
    report = reconcile(executor, row_id)
    assert (report.status, report.record_id) == ("succeeded", "00QjV0000000000777")


def test_existing_key_found_before_sending_is_reconciled(
    conn: sqlite3.Connection, executor: Executor, sf: FakeSalesforce
) -> None:
    envelope = lead_envelope()
    sf.records["Lead"].append({"Id": "00QjV0000000000555", **gate_module.lead_fields(envelope)})
    row_id = approved(conn, envelope)
    report = execute(executor, row_id)
    assert (report.status, report.code) == ("failed", "key_exists")
    assert reconcile(executor, row_id).status == "succeeded"
    assert sf.posts == []


def test_only_uncertain_or_key_conflict_actions_are_reconciled(
    conn: sqlite3.Connection, executor: Executor, tools: GateTools
) -> None:
    proposed = store.insert_proposal(conn, lead_envelope(), actor="proposer", now=NOW)
    assert reconcile(executor, proposed).code == "not_reconcilable"
    assert tools.calls == []


def test_attempts_stop_at_three(
    conn: sqlite3.Connection, executor: Executor, sf: FakeSalesforce
) -> None:
    row_id = approved(conn)
    for attempt in (1, 2, 3):
        sf.create_effects.append(SalesforceWriteUncertain(None, "TIMEOUT", "x"))
        assert execute(executor, row_id).attempt == attempt
        report = reconcile(executor, row_id)
    assert (report.status, report.code) == ("needs_review", "attempts_exhausted")
    assert execute(executor, row_id).code == "not_claimable"
    assert len(sf.posts) == 3


def test_a_retry_needs_a_valid_grant(
    conn: sqlite3.Connection, executor: Executor, sf: FakeSalesforce, clock: Clock
) -> None:
    sf.create_effects.append(SalesforceWriteUncertain(None, "TIMEOUT", "x"))
    row_id = approved(conn)
    execute(executor, row_id)
    reconcile(executor, row_id)
    clock.now = NOW + TTL + timedelta(hours=1)
    assert execute(executor, row_id).code == "not_claimable"
    grant(conn, row_id, clock.now)
    assert execute(executor, row_id).status == "succeeded"


# Crash recovery


def test_crash_before_consumption_is_recovered_by_voiding(
    conn: sqlite3.Connection, executor: Executor, clock: Clock, sf: FakeSalesforce
) -> None:
    row_id = approved(conn)
    store.claim(conn, row_id, now=NOW, actor="human:faisa")
    assert executor.recover_stale() == []
    clock.now = NOW + timedelta(minutes=6)
    (report,) = executor.recover_stale()
    assert (report.status, report.code) == ("approved", "stale_execution")
    assert execution(conn, row_id, 1) == (0, 1, None)
    assert execute(executor, row_id).status == "succeeded"
    assert len(sf.posts) == 1


def test_crash_after_consumption_is_uncertain_and_reconciled(
    db_path: Path, conn: sqlite3.Connection, executor: Executor, clock: Clock, sf
) -> None:
    row_id = approved(conn)
    claim = store.claim(conn, row_id, now=NOW, actor="human:faisa")
    consumer = store.open_consumer(db_path)
    assert store.consume(consumer, claim.execution_id, claim.token, now=NOW)
    consumer.close()
    clock.now = NOW + timedelta(minutes=6)
    (report,) = executor.recover_stale()
    assert (report.status, report.code) == ("outcome_unknown", "stale_execution")
    assert reconcile(executor, row_id).status == "retry_allowed"
    assert sf.posts == []


def test_crash_after_salesforce_success_is_recovered_from_the_server_record(
    conn: sqlite3.Connection, executor: Executor, tools: GateTools, clock: Clock, sf
) -> None:
    row_id = approved(conn)
    claim = store.claim(conn, row_id, now=NOW, actor="human:faisa")
    # The server wrote and recorded success; the executor died before settling.
    result = tools.gate.execute(
        "crm.create_lead",
        claim.execution_id,
        claim.token,
        store.get_action(conn, row_id).payload_hash,
    )
    assert result.status == "succeeded"
    clock.now = NOW + timedelta(minutes=6)
    (report,) = executor.recover_stale()
    assert (report.status, report.record_id) == ("succeeded", result.record_id)
    assert len(sf.posts) == 1


def test_recovery_and_a_late_server_call_cannot_both_win(
    conn: sqlite3.Connection, executor: Executor, tools: GateTools, clock: Clock, sf
) -> None:
    row_id = approved(conn)
    claim = store.claim(conn, row_id, now=NOW, actor="human:faisa")
    clock.now = NOW + timedelta(minutes=6)
    executor.recover_stale()
    late = tools.gate.execute(
        "crm.create_lead",
        claim.execution_id,
        claim.token,
        store.get_action(conn, row_id).payload_hash,
    )
    assert (late.status, late.code) == ("refused", "voided")
    assert sf.posts == []


# Dependencies and partial success


def test_a_failed_task_never_undoes_its_lead(
    conn: sqlite3.Connection, executor: Executor, sf: FakeSalesforce
) -> None:
    lead_row = approved(conn)
    task_row = approved(conn, task_envelope(), depends_on=lead_row)
    assert execute(executor, task_row).code == "not_claimable"
    assert execute(executor, lead_row).status == "succeeded"
    sf.create_effects.append(SalesforceWriteFailed(400, "FIELD_CUSTOM_VALIDATION_EXCEPTION", "x"))
    assert execute(executor, task_row).status == "failed"
    assert status(conn, lead_row) == "succeeded"
    assert len(sf.records["Lead"]) == 1
    assert [post[0] for post in sf.posts] == ["Lead", "Task"]


# Through a real MCP session


def test_executor_through_an_in_memory_mcp_session(
    db_path: Path, conn: sqlite3.Connection, sf: FakeSalesforce, clock: Clock
) -> None:
    server = crm_server.create_server(
        "write", lambda: sf, lambda: crm_server.open_store(db_path), clock
    )
    lead_row = approved(conn)
    proposed = store.insert_proposal(conn, lead_envelope(enquiry_id="other"), actor="p", now=NOW)

    async def run() -> tuple[Report, Report]:
        async with create_connected_server_and_client_session(server) as session:
            executor = Executor(conn, McpWriteTools(session), clock=clock)
            return await executor.execute(lead_row, FAISA), await executor.execute(proposed, FAISA)

    done, refused = anyio.run(run)
    assert (done.status, done.record_id) == ("succeeded", sf.records["Lead"][0]["Id"])
    assert refused.code == "not_claimable"


def test_an_mcp_tool_error_is_settled_from_the_store(
    db_path: Path, conn: sqlite3.Connection, sf: FakeSalesforce, clock: Clock
) -> None:
    def broken_crm() -> Any:
        raise SystemError("crm unavailable")

    server = crm_server.create_server("write", broken_crm, None, clock)
    row_id = approved(conn)

    async def run() -> Report:
        async with create_connected_server_and_client_session(server) as session:
            return await Executor(conn, McpWriteTools(session), clock=clock).execute(row_id, FAISA)

    report = anyio.run(run)
    # No store configured on the server: refused before consuming, voided back.
    assert (report.status, report.code) == ("approved", "store_unavailable")
    assert execution(conn, row_id, 1) == (0, 1, None)
