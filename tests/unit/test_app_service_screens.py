"""Screen reads of the application service: overview counts, enquiry records with their
actions, and recent activity. They read stored columns and change nothing."""

import sqlite3
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path

import anyio
import pytest

from leadops import enquiries
from leadops.actions import store
from leadops.app_service import AppService, ServiceError
from leadops.pipeline import process_enquiry

from action_factories import lead_envelope
from fake_crm import NOW, Clock
from fake_pipeline import PROFILE, FakeCrm, FakeDrafting, FakeExtraction, message


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    connection = store.connect(tmp_path / "leadops.db")
    yield connection
    connection.close()


def app(conn: sqlite3.Connection) -> AppService:
    return AppService(conn, ttl=timedelta(hours=24), clock=Clock())


def record(conn: sqlite3.Connection, gmail_id: str, received_minute: int) -> None:
    raw = message().model_copy(
        update={
            "gmail_id": gmail_id,
            "received_at": NOW + timedelta(minutes=received_minute),
            "subject": f"Quote {gmail_id}",
        }
    )
    result = anyio.run(
        lambda: process_enquiry(
            raw,
            extraction_model=FakeExtraction(),
            drafting_model=FakeDrafting(),
            profile=PROFILE,
            crm_session=FakeCrm(),
        )
    )
    enquiries.process_and_record(conn, result, raw, now=NOW)


def test_overview_counts_actions_enquiries_and_names_the_latest_sync(
    conn: sqlite3.Connection,
) -> None:
    record(conn, "p1", 1)
    for _ in range(enquiries.MAX_PROCESSING_ATTEMPTS):
        enquiries.record_failure(conn, "gone", "TimeoutError", now=NOW)
    enquiries.record_failure(conn, "again", "TimeoutError", now=NOW)
    conn.execute(
        """INSERT INTO sync_runs (status, requested_by, max_messages, started_at, updated_at)
           VALUES ('running', 'faisa', 1, 'x', 'x')"""
    )

    overview = app(conn).overview()

    assert dict(overview.actions_by_status) == {"proposed": len(app(conn).list_actions())}
    assert (
        overview.enquiries_processed,
        overview.enquiries_retrying,
        overview.enquiries_given_up,
    ) == (1, 1, 1)
    assert overview.latest_sync is not None and overview.latest_sync.status == "running"


def test_an_empty_database_has_an_empty_overview(conn: sqlite3.Connection) -> None:
    overview = app(conn).overview()
    assert overview.actions_by_status == ()
    assert overview.latest_sync is None


def test_enquiries_are_newest_first_with_all_their_actions(conn: sqlite3.Connection) -> None:
    record(conn, "old1", 1)
    record(conn, "new2", 5)
    store.insert_proposal(conn, lead_envelope(enquiry_id="other3"), actor="p", now=NOW)

    views = app(conn).enquiries()

    assert [view.record.gmail_id for view in views] == ["new2", "old1"]
    for view in views:
        assert view.actions, view.record.gmail_id
        assert {action.enquiry_id for action in view.actions} == {view.record.gmail_id}
        assert [a.row_id for a in view.actions] == sorted(a.row_id for a in view.actions)
    assert [view.record.gmail_id for view in app(conn).enquiries(limit=1)] == ["new2"]


def test_one_enquiry_and_an_unknown_one(conn: sqlite3.Connection) -> None:
    record(conn, "abc1", 1)

    view = app(conn).enquiry("abc1")

    assert view.record.subject == "Quote abc1" and view.actions
    with pytest.raises(ServiceError) as raised:
        app(conn).enquiry("missing")
    assert raised.value.code == "not_found"


def test_activity_is_newest_first_and_limited(conn: sqlite3.Connection) -> None:
    first = store.insert_proposal(conn, lead_envelope(), actor="p", now=NOW)
    second = store.insert_proposal(conn, lead_envelope(enquiry_id="b2"), actor="p", now=NOW)
    store.deny(
        conn,
        first,
        store.get_action(conn, first).payload_hash,
        authorizer_id="faisa",
        interface="dashboard",
        now=NOW,
    )

    events = app(conn).activity()

    assert [(e.row_id, e.to_status) for e in events] == [
        (first, "rejected"),
        (second, "proposed"),
        (first, "proposed"),
    ]
    assert events[0].kind == "crm.create_lead" and events[0].enquiry_id == "18c2f0a9b7d3e1f4"
    assert len(app(conn).activity(limit=2)) == 2


def test_screen_reads_change_nothing(conn: sqlite3.Connection) -> None:
    record(conn, "abc1", 1)
    before = list(conn.iterdump())

    service = app(conn)
    service.overview()
    service.enquiries()
    service.enquiry("abc1")
    service.activity()

    assert list(conn.iterdump()) == before
