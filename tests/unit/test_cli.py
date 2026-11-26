"""The CLI workflow offline: real pipeline, proposals, store, authorization, executor and
execution gate, with fake Claude replies, a fake read-only CRM and a fake Salesforce."""

import io
import sqlite3
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from mcp.shared.exceptions import McpError
from mcp.types import ErrorData

from leadops import cli
from leadops.actions import store
from leadops.actions.gate import Gate
from leadops.integrations.salesforce_adapter import SalesforceWriteFailed, SalesforceWriteUncertain
from leadops.mcp_servers import crm_server
from leadops.pipeline import EnquiryResult, process_enquiry

from fake_crm import NOW, Clock, FakeSalesforce, GateTools, Searches
from fake_pipeline import (
    CONTACT,
    EXTRACTED_EMAIL,
    GMAIL_ID,
    PROFILE,
    FakeCrm,
    FakeDrafting,
    FakeExtraction,
    exact_crm,
    message,
)

TTL = timedelta(hours=24)


@dataclass
class Env:
    db_path: Path
    conn: sqlite3.Connection
    sf: FakeSalesforce = field(default_factory=FakeSalesforce)
    searches: Searches = field(default_factory=Searches)
    clock: Clock = field(default_factory=Clock)
    crm: FakeCrm = field(default_factory=FakeCrm)
    tool_calls: list[str] = field(default_factory=list)
    fail_next_call: bool = False

    def runtime(self) -> cli.Runtime:
        env = self

        @asynccontextmanager
        async def write_tools() -> AsyncIterator[Any]:
            readonly, consumer = crm_server.open_store(env.db_path)
            try:
                tools = GateTools(Gate(readonly, consumer, lambda: env.sf, env.searches, env.clock))
                tools.calls = env.tool_calls
                if env.fail_next_call:
                    tools.fail_before = True
                    env.fail_next_call = False
                yield tools
            finally:
                readonly.close()
                consumer.close()

        async def process(gmail_id: str) -> tuple[EnquiryResult, Any]:
            assert gmail_id == GMAIL_ID
            raw = message()
            result = await process_enquiry(
                raw,
                extraction_model=FakeExtraction(),
                drafting_model=FakeDrafting(),
                profile=PROFILE,
                crm_session=env.crm,
            )
            return result, raw

        async def inbox() -> list[str]:
            return [GMAIL_ID]

        return cli.Runtime(
            conn=self.conn,
            ttl=TTL,
            clock=self.clock,
            write_tools=write_tools,
            process=process,
            inbox=inbox,
            out=io.StringIO(),
        )

    def run(self, *argv: str) -> tuple[int, str]:
        rt = self.runtime()
        code = cli.main(list(argv), runtime=lambda: rt)
        return code, rt.out.getvalue()  # type: ignore[attr-defined]

    def hash_prefix(self, row_id: int) -> str:
        return store.get_action(self.conn, row_id).payload_hash[:12]

    def approve(self, row_id: int) -> tuple[int, str]:
        return self.run("approve", str(row_id), "--hash", self.hash_prefix(row_id), "--as", "faisa")

    def status(self, row_id: int) -> str:
        return store.get_action(self.conn, row_id).status

    def count(self, table: str) -> int:
        return self.conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]

    def kinds(self) -> list[str]:
        return [kind for (kind,) in self.conn.execute("SELECT kind FROM actions ORDER BY row_id")]


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    path = tmp_path / "leadops.db"
    connection = store.connect(path)
    yield Env(path, connection)
    connection.close()


def proposed(env: Env) -> None:
    code, out = env.run("process", GMAIL_ID)
    assert code == 0, out


# The complete workflow


def test_process_review_approve_and_execute_a_lead_and_its_task(env: Env) -> None:
    code, out = env.run("inbox")
    assert (code, out.splitlines()[0]) == (0, GMAIL_ID)

    code, out = env.run("process", GMAIL_ID)
    assert code == 0
    assert "Lead: proposed as action 1" in out
    assert "Task: proposed as action 2" in out
    assert "Nothing has been approved or executed" in out
    assert (env.status(1), env.status(2), env.count("authorizations")) == (
        "proposed",
        "proposed",
        0,
    )

    code, out = env.run("list")
    assert env.hash_prefix(1) in out and env.hash_prefix(2) in out
    # The Lead, the Task and the customer reply.
    assert out.count("PROPOSED - waiting for your decision") == 3

    code, out = env.run("show", "1")
    for expected in (
        "FirstName: Ingrid",
        "LastName: Holm",
        "Company: Nordvik Logistics",
        f"Email: {EXTRACTED_EMAIL}",
        f"LeadOps_Key__c = gmail:{GMAIL_ID}",
        "allowSave=false",
        "duplicate status no_match",
        "candidates: none",
        f"email = {EXTRACTED_EMAIL}",
        "company = Nordvik Logistics",
        "name_split_suggested: first and last name were split by a rule; check them",
        "Approval: none valid",
        store.get_action(env.conn, 1).payload_hash,
    ):
        assert expected in out, expected

    code, out = env.run("show", "2")
    assert "WhoId: the Lead created by action 1" in out
    assert "Depends on: action 1 (crm.create_lead)" in out
    assert "Priority: High" in out

    code, out = env.approve(1)
    assert code == 0 and "approved by faisa" in out and "Nothing has been executed" in out
    assert env.sf.posts == [] and env.tool_calls == []

    code, out = env.run("execute", "1", "--as", "faisa")
    assert code == 0
    assert "SUCCEEDED - record created in Salesforce" in out
    lead_id = env.sf.records["Lead"][0]["Id"]
    assert f"Salesforce record: {lead_id}" in out

    env.approve(2)
    code, out = env.run("execute", "2", "--as", "faisa")
    assert "SUCCEEDED" in out
    assert env.sf.posts[-1][1]["WhoId"] == lead_id
    assert [post[0] for post in env.sf.posts] == ["Lead", "Task"]


def test_task_writes_stay_blocked_until_the_key_is_unique(env: Env) -> None:
    proposed(env)
    env.approve(1)
    env.run("execute", "1", "--as", "faisa")
    env.sf.unique["Task"] = False
    env.approve(2)
    code, out = env.run("execute", "2", "--as", "faisa")
    assert "APPROVED - not executed yet [key_field_not_unique]" in out
    assert "Task writes are blocked until LeadOps_Action_Key__c is unique" in out
    assert [post[0] for post in env.sf.posts] == ["Lead"]
    env.sf.unique["Task"] = True
    code, out = env.run("execute", "2", "--as", "faisa")
    assert "SUCCEEDED" in out and "attempt 2 of 3" in out


# Approval needs a person and the exact hash


@pytest.mark.parametrize(
    ("hash_argument", "message_part"),
    [
        ("0" * 12, "does not match"),
        ("abc", "at least 12 hex characters"),
        ("zzzzzzzzzzzz", "at least 12 hex characters"),
    ],
)
def test_approval_needs_the_shown_hash_prefix(
    env: Env, hash_argument: str, message_part: str
) -> None:
    proposed(env)
    code, out = env.run("approve", "1", "--hash", hash_argument, "--as", "faisa")
    assert code == 1 and message_part in out
    assert (env.status(1), env.count("authorizations")) == ("proposed", 0)


def test_a_full_hash_in_capitals_is_accepted(env: Env) -> None:
    proposed(env)
    digest = store.get_action(env.conn, 1).payload_hash.upper()
    code, out = env.run("approve", "1", "--hash", digest, "--as", "faisa")
    assert code == 0 and env.status(1) == "approved"


def test_reviewer_must_be_an_account_name(env: Env) -> None:
    proposed(env)
    code, out = env.run("approve", "1", "--hash", env.hash_prefix(1), "--as", "faisa@example.com")
    assert code == 1 and "--as" in out
    assert env.count("authorizations") == 0


def test_decisions_and_execution_need_a_reviewer_and_hash(env: Env) -> None:
    for argv in (
        ["approve", "1", "--as", "faisa"],
        ["approve", "1", "--hash", "a" * 12],
        ["execute", "1"],
        ["retry", "1"],
    ):
        with pytest.raises(SystemExit):
            cli.main(argv, runtime=env.runtime)


def test_nothing_runs_without_approval(env: Env) -> None:
    proposed(env)
    code, out = env.run("execute", "1", "--as", "faisa")
    assert "PROPOSED" in out and "not_claimable" in out
    assert env.sf.posts == [] and env.tool_calls == []


def test_deny_and_revoke(env: Env) -> None:
    proposed(env)
    code, out = env.run("deny", "1", "--hash", env.hash_prefix(1), "--as", "faisa")
    assert code == 0 and env.status(1) == "rejected"
    assert "1  crm.create_lead" not in env.run("list")[1]
    assert "REJECTED" in env.run("list", "--all")[1]
    env.approve(2)
    code, out = env.run("revoke", "2", "--hash", env.hash_prefix(2), "--as", "faisa")
    assert code == 0 and env.status(2) == "rejected"
    assert "not_claimable" in env.run("execute", "2", "--as", "faisa")[1]
    code, out = env.run("revoke", "2", "--hash", env.hash_prefix(2), "--as", "faisa")
    assert (code, out.strip()) == (1, "Refused: wrong_status")
    assert env.sf.posts == []


# Outcomes are shown distinctly, retries only by a person


def test_unknown_outcome_must_be_reconciled_before_a_retry(env: Env) -> None:
    proposed(env)
    env.approve(1)
    env.sf.create_effects.append(SalesforceWriteUncertain(None, "TIMEOUT", "x"))
    code, out = env.run("execute", "1", "--as", "faisa")
    assert "OUTCOME UNKNOWN - run reconcile before anything else [TIMEOUT]" in out
    code, out = env.run("retry", "1", "--as", "faisa")
    assert code == 1 and "Run reconcile 1 first" in out
    code, out = env.run("reconcile", "1")
    assert "RETRY ALLOWED" in out and "record_absent" in out
    code, out = env.run("retry", "1", "--as", "faisa")
    assert "SUCCEEDED" in out and "attempt 2 of 3" in out
    assert len(env.sf.posts) == 2


def test_a_lost_reply_is_settled_from_the_store(env: Env) -> None:
    proposed(env)
    env.approve(1)
    env.fail_next_call = True
    code, out = env.run("execute", "1", "--as", "faisa")
    assert "APPROVED - not executed yet [tool_call_failed]" in out
    assert env.sf.posts == []


def test_not_sent_is_retried_only_when_a_person_asks(env: Env) -> None:
    proposed(env)
    env.approve(1)
    env.searches.results[("email", EXTRACTED_EMAIL)] = None
    code, out = env.run("execute", "1", "--as", "faisa")
    assert "NOT SENT - nothing was written [revalidation_failed]" in out
    env.searches.results.clear()
    code, out = env.run("retry", "1", "--as", "ops.reviewer")
    assert "Retry allowed by ops.reviewer" in out and "SUCCEEDED" in out


def test_permanent_failures_are_shown_and_not_retried(env: Env) -> None:
    proposed(env)
    env.approve(1)
    env.sf.create_effects.append(SalesforceWriteFailed(400, "DUPLICATES_DETECTED", "x"))
    code, out = env.run("execute", "1", "--as", "faisa")
    assert "FAILED - Salesforce rejected it; nothing was written [DUPLICATES_DETECTED]" in out
    code, out = env.run("retry", "1", "--as", "faisa")
    assert code == 1 and "cannot be retried" in out
    assert len(env.sf.posts) == 1


def test_crm_changes_need_review(env: Env) -> None:
    proposed(env)
    env.approve(1)
    env.searches.results[("email", EXTRACTED_EMAIL)] = [CONTACT]
    code, out = env.run("execute", "1", "--as", "faisa")
    assert "NEEDS REVIEW - check Salesforce; nothing will be retried [crm_changed]" in out
    assert env.run("retry", "1", "--as", "faisa")[0] == 1
    assert env.sf.posts == []


def test_a_key_conflict_points_to_reconcile(env: Env) -> None:
    proposed(env)
    env.approve(1)
    env.sf.create_effects.append(SalesforceWriteFailed(400, "DUPLICATE_VALUE", "x"))
    code, out = env.run("execute", "1", "--as", "faisa")
    assert "[DUPLICATE_VALUE]" in out and "run: reconcile 1" in out
    code, out = env.run("reconcile", "1")
    assert "NEEDS REVIEW" in out and "key_not_found" in out


# Expiry and recovery run first


def test_expired_approvals_are_marked_before_commands(env: Env) -> None:
    proposed(env)
    env.approve(1)
    env.clock.now = NOW + TTL + timedelta(minutes=1)
    code, out = env.run("list")
    assert "Approval of action 1 expired." in out
    assert "EXPIRED - approve again before executing" in out
    assert "not_claimable" in env.run("execute", "1", "--as", "faisa")[1]
    env.approve(1)
    assert "SUCCEEDED" in env.run("execute", "1", "--as", "faisa")[1]


def test_recover_settles_a_stale_execution(env: Env) -> None:
    proposed(env)
    env.approve(1)
    store.claim(env.conn, 1, now=NOW, actor="human:faisa")
    env.clock.now = NOW + timedelta(minutes=6)
    code, out = env.run("recover")
    assert "Recovered stale action 1" in out
    assert "APPROVED - not executed yet [stale_execution]" in out
    assert env.sf.posts == []


# Proposals from different CRM results


def test_an_exact_match_proposes_only_a_task(env: Env) -> None:
    env.crm = exact_crm()
    code, out = env.run("process", GMAIL_ID)
    assert "Lead: not proposed (crm_match_found)" in out
    assert "Task: proposed as action 1" in out
    assert f"WhoId: {CONTACT}" in env.run("show", "1")[1]


def test_unavailable_crm_proposes_nothing(env: Env) -> None:
    env.crm = FakeCrm({"nordvik.example": McpError(ErrorData(code=-1, message="down"))})
    code, out = env.run("process", GMAIL_ID)
    assert "CRM lookup: lookup_failed" in out
    assert "Lead: not proposed (lookup_failed)" in out
    assert "Task: not proposed (no_followup_recommended)" in out
    # No CRM action; the customer reply does not depend on the CRM and is still proposed.
    assert env.kinds() == ["mail.create_reply_draft"]


def test_processing_twice_stores_nothing_new(env: Env) -> None:
    proposed(env)
    code, out = env.run("process", GMAIL_ID)
    assert "already proposed earlier" in out
    assert env.count("actions") == 3  # Lead, Task and customer reply, once


def test_an_unknown_action_is_reported(env: Env) -> None:
    code, out = env.run("show", "99")
    assert (code, out.strip()) == (1, "Action 99: not_found")
