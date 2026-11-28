"""The read-only Gmail draft check, against simulated Gmail drafts created by the real
mail gate."""

import importlib.util
import io
import sqlite3
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import anyio
import pytest

from leadops.actions import store
from leadops.actions.authorization import AuthorizationService, Reviewer
from leadops.actions.executor import Executor
from leadops.actions.mail_gate import MailGate

from action_factories import ENQUIRY_ID, lead_envelope, reply_envelope
from fake_crm import NOW, Clock
from fake_gmail import FakeDrafts, MailGateTools

ROOT = Path(__file__).resolve().parents[2]
FAISA = Reviewer("faisa", "dashboard")


@pytest.fixture
def smoke(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    path = ROOT / "scripts" / "smoke_gmail_draft.py"
    spec = importlib.util.spec_from_file_location("smoke_gmail_draft", path)
    module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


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
    return FakeDrafts(messages={ENQUIRY_ID})


def saved(conn: sqlite3.Connection, db_path: Path, gmail: FakeDrafts, envelope: Any = None) -> int:
    """Approve a reply and execute it through the real mail gate."""
    row = store.insert_proposal(conn, envelope or reply_envelope(), actor="leadops", now=NOW)
    AuthorizationService(conn, ttl=timedelta(hours=24), clock=lambda: NOW).grant(
        row, store.get_action(conn, row).payload_hash, FAISA
    )
    clock = Clock()
    readonly, consumer = store.open_readonly(db_path), store.open_consumer(db_path)
    try:
        tools = MailGateTools(MailGate(readonly, consumer, lambda: gmail, clock))
        executor = Executor(conn, tools, clock=clock, stale_after=timedelta(minutes=5))
        assert anyio.run(executor.execute, row, FAISA).status == "succeeded"
    finally:
        readonly.close()
        consumer.close()
    return row


def check(
    smoke: Any, db_path: Path, gmail: FakeDrafts, row: int, **kwargs: Any
) -> tuple[bool, str]:
    out = io.StringIO()
    conn = store.open_readonly(db_path)
    try:
        ok = smoke.check_reply(conn, smoke.ReadOnlyDrafts(gmail), row, out=out, **kwargs)
    finally:
        conn.close()
    return ok, out.getvalue()


def test_a_saved_draft_matches_and_values_stay_hidden(
    smoke: Any, conn: sqlite3.Connection, db_path: Path, gmail: FakeDrafts
) -> None:
    row = saved(conn, db_path, gmail)
    ok, text = check(smoke, db_path, gmail, row)
    assert ok, text
    assert "PASS" in text and "NO" not in text
    assert "ingrid" not in text.lower() and "Thank you" not in text
    ok, text = check(smoke, db_path, gmail, row, show_values=True)
    assert ok and "ingrid@nordvik-logistics.example" in text


def test_a_changed_draft_fails(
    smoke: Any, conn: sqlite3.Connection, db_path: Path, gmail: FakeDrafts
) -> None:
    row = saved(conn, db_path, gmail)
    (draft_id,) = gmail.creates
    gmail.drafts[draft_id]["body"] = "Something else entirely."
    ok, text = check(smoke, db_path, gmail, row)
    assert not ok
    assert "text and all fields match (production comparison): NO" in text


def test_a_sent_or_deleted_draft_fails(
    smoke: Any, conn: sqlite3.Connection, db_path: Path, gmail: FakeDrafts
) -> None:
    row = saved(conn, db_path, gmail)
    gmail.drafts.clear()
    ok, text = check(smoke, db_path, gmail, row)
    assert not ok and "found 0" in text


def test_a_duplicate_draft_under_the_key_fails(
    smoke: Any, conn: sqlite3.Connection, db_path: Path, gmail: FakeDrafts
) -> None:
    row = saved(conn, db_path, gmail)
    (draft_id,) = gmail.creates
    gmail.drafts["r-copy"] = dict(gmail.drafts[draft_id])
    ok, text = check(smoke, db_path, gmail, row)
    assert not ok and "found 2" in text


def test_only_an_executed_reply_is_checked(
    smoke: Any, conn: sqlite3.Connection, db_path: Path, gmail: FakeDrafts
) -> None:
    proposed = store.insert_proposal(conn, reply_envelope(), actor="leadops", now=NOW)
    lead = store.insert_proposal(conn, lead_envelope(), actor="leadops", now=NOW)
    ok, text = check(smoke, db_path, gmail, proposed)
    assert not ok and "status is proposed" in text
    ok, text = check(smoke, db_path, gmail, lead)
    assert not ok and "not a reply draft" in text
    assert gmail.creates == []


def test_the_script_reads_drafts_only(smoke: Any) -> None:
    assert [name for name in vars(smoke.ReadOnlyDrafts) if not name.startswith("__")] == [
        "drafts_with_key"
    ]


def test_without_opt_in_nothing_is_contacted(
    smoke: Any, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("LEADOPS_LIVE", raising=False)
    assert smoke.main(["1"]) == 2
    assert "LEADOPS_LIVE=1" in capsys.readouterr().err
