"""Approval-gated reply drafts: the mail gate, the executor around it, the draft
message, the Gmail writer and the mail server's write mode. Gmail is simulated."""

import base64
import email
import inspect
import sqlite3
from collections.abc import Iterator
from datetime import timedelta
from email.policy import default
from pathlib import Path
from typing import Any

import anyio
import pytest

from leadops.actions import store
from leadops.actions.authorization import AuthorizationService, Reviewer
from leadops.actions.executor import Executor, Report
from leadops.actions.mail_gate import MailGate
from leadops.integrations import gmail_drafts
from leadops.integrations.gmail_drafts import (
    GmailDraftFailed,
    GmailDraftUncertain,
    MailDrafts,
    matches,
    parse_draft,
    raw_message,
    reply_message,
)
from leadops.mcp_servers import mail_server

from action_factories import lead_envelope, reply_envelope
from fake_crm import NOW, Clock
from fake_gmail import FakeDrafts, MailGateTools

TTL = timedelta(hours=24)
FAISA = Reviewer("faisa", "dashboard")
MESSAGE = "18c2f0a9b7d3e1f4"


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    return tmp_path / "leadops.db"


@pytest.fixture
def conn(db_path: Path) -> Iterator[sqlite3.Connection]:
    connection = store.connect(db_path)
    yield connection
    connection.close()


@pytest.fixture
def gmail() -> FakeDrafts:
    return FakeDrafts(messages={MESSAGE})


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def gate(
    db_path: Path, conn: sqlite3.Connection, gmail: FakeDrafts, clock: Clock
) -> Iterator[MailGate]:
    readonly, consumer = store.open_readonly(db_path), store.open_consumer(db_path)
    yield MailGate(readonly, consumer, lambda: gmail, clock)
    readonly.close()
    consumer.close()


@pytest.fixture
def tools(gate: MailGate) -> MailGateTools:
    return MailGateTools(gate)


@pytest.fixture
def executor(conn: sqlite3.Connection, tools: MailGateTools, clock: Clock) -> Executor:
    return Executor(conn, tools, clock=clock, stale_after=timedelta(minutes=5))


def approved(conn: sqlite3.Connection, envelope: Any = None) -> int:
    row = store.insert_proposal(conn, envelope or reply_envelope(), actor="leadops", now=NOW)
    AuthorizationService(conn, ttl=TTL, clock=lambda: NOW).grant(
        row, store.get_action(conn, row).payload_hash, FAISA
    )
    return row


def execute(executor: Executor, row: int) -> Report:
    return anyio.run(executor.execute, row, FAISA)


def reconcile(executor: Executor, row: int) -> Report:
    return anyio.run(executor.reconcile, row)


def status(conn: sqlite3.Connection, row: int) -> str:
    return store.get_action(conn, row).status


# --- Success and the exact approved content ------------------------------------------


def test_an_approved_reply_becomes_one_gmail_draft(
    conn: sqlite3.Connection, executor: Executor, gmail: FakeDrafts
) -> None:
    envelope = reply_envelope()
    row = approved(conn, envelope)
    report = execute(executor, row)
    assert (report.status, status(conn, row)) == ("succeeded", "succeeded")
    (draft_id,) = gmail.creates
    assert store.get_action(conn, row).external_id == draft_id
    assert matches(envelope, gmail.copy(draft_id))
    assert gmail.drafts[draft_id]["thread_id"] == envelope.target.thread_id


def test_an_unapproved_reply_is_never_created(
    conn: sqlite3.Connection, executor: Executor, gmail: FakeDrafts
) -> None:
    row = store.insert_proposal(conn, reply_envelope(), actor="leadops", now=NOW)
    assert execute(executor, row).status != "succeeded"
    assert gmail.creates == []


def test_an_edited_reply_needs_a_fresh_approval(
    conn: sqlite3.Connection, executor: Executor, gmail: FakeDrafts
) -> None:
    first = reply_envelope()
    row = approved(conn, first)
    edited = reply_envelope(first.action_id, 2, body="Hello Ingrid,\n\nThanks.", source="edited")
    new_row = store.supersede(conn, row, edited, actor="human:faisa", now=NOW)
    assert status(conn, row) == "superseded"
    assert execute(executor, row).status != "succeeded"
    assert execute(executor, new_row).status != "succeeded"
    assert gmail.creates == []


# --- Gate refusals before anything is consumed ----------------------------------------


def claim(conn: sqlite3.Connection, row: int) -> store.Claim:
    return store.claim(conn, row, now=NOW, actor="human:faisa")


def test_refusals_consume_nothing(
    conn: sqlite3.Connection, gate: MailGate, gmail: FakeDrafts
) -> None:
    row = approved(conn)
    ticket = claim(conn, row)
    stored_hash = store.get_action(conn, row).payload_hash
    assert gate.execute(ticket.execution_id, "wrong-token", stored_hash).code == "invalid_claim"
    assert gate.execute(ticket.execution_id, ticket.token, "0" * 64).code == "hash_mismatch"
    assert gate.execute("f" * 32, ticket.token, stored_hash).code == "unknown_execution"
    assert gate.execute("short", ticket.token, stored_hash).code == "invalid_arguments"
    result = gate.execute(ticket.execution_id, ticket.token, stored_hash)
    assert result.status == "succeeded"
    assert gate.execute(ticket.execution_id, ticket.token, stored_hash).code == "already_consumed"
    assert len(gmail.creates) == 1


def test_a_crm_action_cannot_be_written_through_the_mail_gate(
    conn: sqlite3.Connection, gate: MailGate, gmail: FakeDrafts
) -> None:
    row = approved(conn, lead_envelope())
    ticket = claim(conn, row)
    result = gate.execute(
        ticket.execution_id, ticket.token, store.get_action(conn, row).payload_hash
    )
    assert (result.status, result.code) == ("refused", "kind_mismatch")
    assert gmail.creates == []


def test_concurrent_attempts_create_exactly_one_draft(
    conn: sqlite3.Connection, gate: MailGate, gmail: FakeDrafts
) -> None:
    row = approved(conn)
    ticket = claim(conn, row)
    stored_hash = store.get_action(conn, row).payload_hash
    results = [gate.execute(ticket.execution_id, ticket.token, stored_hash) for _ in range(3)]
    assert [r.status for r in results].count("succeeded") == 1
    assert len(gmail.creates) == 1


# --- Revalidation, idempotency and reconciliation ------------------------------------


def test_a_deleted_message_needs_review_and_nothing_is_created(
    conn: sqlite3.Connection, executor: Executor, gmail: FakeDrafts
) -> None:
    gmail.messages.clear()
    row = approved(conn)
    report = execute(executor, row)
    assert (status(conn, row), report.code) == ("needs_review", "message_missing")
    assert gmail.creates == []


def test_gmail_unavailable_before_creating_sends_nothing(
    conn: sqlite3.Connection, executor: Executor, gmail: FakeDrafts
) -> None:
    gmail.unavailable = True
    row = approved(conn)
    execute(executor, row)
    assert (status(conn, row), store.get_action(conn, row).error_code) == (
        "not_sent",
        "gmail_unavailable",
    )
    assert gmail.creates == []


def test_an_uncertain_create_is_reconciled_before_any_retry(
    conn: sqlite3.Connection, executor: Executor, gmail: FakeDrafts
) -> None:
    gmail.create_effects = ["store_then_timeout"]
    row = approved(conn)
    execute(executor, row)
    assert status(conn, row) == "outcome_unknown"
    report = reconcile(executor, row)
    assert (report.status, status(conn, row)) == ("succeeded", "succeeded")
    assert len(gmail.creates) == 1


def test_a_lost_create_is_absent_and_may_be_retried(
    conn: sqlite3.Connection, executor: Executor, gmail: FakeDrafts
) -> None:
    gmail.create_effects = [GmailDraftUncertain("http_503")]
    row = approved(conn)
    execute(executor, row)
    assert status(conn, row) == "outcome_unknown"
    reconcile(executor, row)
    assert status(conn, row) == "retry_allowed"
    assert gmail.creates == []


def test_an_existing_draft_with_the_key_is_never_duplicated(
    conn: sqlite3.Connection, executor: Executor, gate: MailGate, gmail: FakeDrafts
) -> None:
    envelope = reply_envelope()
    gmail.create_draft(raw_message(envelope), envelope.target.thread_id)
    row = approved(conn, envelope)
    report = execute(executor, row)
    assert (status(conn, row), report.code) == ("failed", "draft_exists")
    reconcile(executor, row)
    assert status(conn, row) == "succeeded"
    assert len(gmail.creates) == 1


def test_a_different_draft_under_the_key_needs_review(
    conn: sqlite3.Connection, executor: Executor, gmail: FakeDrafts
) -> None:
    envelope = reply_envelope()
    other = reply_envelope(envelope.action_id, 2, body="A different text.", source="edited")
    gmail.create_draft(raw_message(other), envelope.target.thread_id)
    row = approved(conn, envelope)
    execute(executor, row)
    reconcile(executor, row)
    assert status(conn, row) == "needs_review"


def test_a_rejected_create_is_a_permanent_failure(
    conn: sqlite3.Connection, executor: Executor, gmail: FakeDrafts
) -> None:
    gmail.create_effects = [GmailDraftFailed("http_400")]
    row = approved(conn)
    execute(executor, row)
    assert (status(conn, row), store.get_action(conn, row).error_code) == ("failed", "http_400")


def test_reconciliation_never_reads_an_unavailable_gmail_as_absent(
    conn: sqlite3.Connection, executor: Executor, gmail: FakeDrafts
) -> None:
    gmail.create_effects = ["store_then_timeout"]
    row = approved(conn)
    execute(executor, row)
    gmail.unavailable = True
    reconcile(executor, row)
    assert status(conn, row) == "outcome_unknown"


# --- The draft message ---------------------------------------------------------------


def test_the_message_carries_exactly_the_approved_content() -> None:
    envelope = reply_envelope(body="Hei Kåre,\n\nTakk for henvendelsen.", to="kari@bryggen.no")
    parsed = email.message_from_bytes(
        base64.urlsafe_b64decode(raw_message(envelope)), policy=default
    )
    assert parsed["To"] == "kari@bryggen.no"
    assert parsed["Subject"] == "Re: Quote request"
    assert parsed["In-Reply-To"] == parsed["References"] == "<m1@mail.example.no>"
    assert parsed["X-LeadOps-Action"] == envelope.target.key
    # The SMTP policy writes CRLF line endings, as mail transport expects.
    body = parsed.get_content().replace("\r\n", "\n").strip()
    assert body == "Hei Kåre,\n\nTakk for henvendelsen."
    assert parsed["From"] is None and parsed["Bcc"] is None and parsed["Cc"] is None


def test_an_internationalized_domain_is_written_in_ascii_form() -> None:
    envelope = reply_envelope(to="post@bryggekafé.no")
    ascii_domain = "bryggekafé.no".encode("idna").decode("ascii")
    assert ascii_domain.startswith("xn--")
    assert reply_message(envelope)["To"] == f"post@{ascii_domain}"


def test_a_gmail_draft_is_read_back_and_compared() -> None:
    envelope = reply_envelope()
    message = reply_message(envelope)
    gmail_shape = {
        "id": "r-1",
        "message": {
            "payload": {
                "mimeType": "text/plain",
                "headers": [{"name": k, "value": v} for k, v in message.items()],
                "body": {
                    "data": base64.urlsafe_b64encode(
                        (envelope.payload.body + "\r\n").encode()
                    ).decode()
                },
            }
        },
    }
    copy = parse_draft(gmail_shape)
    assert matches(envelope, copy)
    assert not matches(envelope, copy.model_copy(update={"subject": "Re: Other"}))


# --- No sending, anywhere ------------------------------------------------------------


def test_the_gmail_writer_has_no_send_capability() -> None:
    names = {name.lower() for name, _ in inspect.getmembers(MailDrafts)}
    assert not {name for name in names if "send" in name}
    source = inspect.getsource(gmail_drafts)
    assert ".send(" not in source and "messages().send" not in source


class _Unused:
    def __getattr__(self, name: str) -> Any:
        raise AssertionError("not used at startup")


def tool_names(mode: str) -> set[str]:
    server = mail_server.create_server(mode, _Unused, lambda: "q")  # type: ignore[arg-type]
    return {tool.name for tool in anyio.run(server.list_tools)}


def test_read_mode_has_no_write_tools_and_write_mode_no_send_tool() -> None:
    read = tool_names("read")
    write = tool_names("write")
    assert read == {"list_new_enquiries", "get_enquiry", "get_sender_history"}
    assert write == read | {"create_reply_draft", "reconcile_action"}
    words = {word for name in write for word in name.split("_")}
    assert not words & {"send", "delete"}


# --- The Gmail writer against a simulated API client ---------------------------------


class _Request:
    def __init__(self, result: Any) -> None:
        self.result = result

    def execute(self) -> Any:
        if isinstance(self.result, Exception):
            raise self.result
        return self.result


class _Service:
    """Just enough of the Gmail API client: users().drafts() and users().messages()."""

    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []
        self.create_result: Any = {"id": "r-42"}

    def users(self) -> "_Service":
        return self

    def drafts(self) -> "_Service":
        return self

    def messages(self) -> "_Service":
        return self

    def create(self, userId: str, body: dict[str, Any]) -> _Request:  # noqa: N803
        self.created.append(body)
        return _Request(self.create_result)

    def list(self, userId: str, maxResults: int, pageToken: Any) -> _Request:  # noqa: N803
        return _Request({"drafts": [{"id": "r-42", "message": {"threadId": "other"}}]})

    def get(self, userId: str, id: str, format: str) -> _Request:  # noqa: A002, N803
        return _Request({"id": id})


def writer(service: _Service) -> MailDrafts:
    from leadops.config import Settings

    adapter = MailDrafts.__new__(MailDrafts)
    adapter._service = service
    adapter._token_path = Path("unused")
    assert isinstance(adapter, MailDrafts) and Settings
    return adapter


def test_create_draft_sends_the_raw_message_into_the_thread() -> None:
    service = _Service()
    envelope = reply_envelope()
    assert writer(service).create_draft(raw_message(envelope), "t1") == "r-42"
    assert service.created == [{"message": {"raw": raw_message(envelope), "threadId": "t1"}}]


def test_a_create_without_a_draft_id_is_uncertain() -> None:
    service = _Service()
    service.create_result = {}
    with pytest.raises(GmailDraftUncertain):
        writer(service).create_draft("x", "t1")


def test_drafts_in_other_threads_are_ignored() -> None:
    assert writer(_Service()).drafts_with_key("t1", "draft:abc") == []
    assert writer(_Service()).message_exists(MESSAGE) is True
