"""The customer reply through the web API: read, edit, write, approve and save as a
Gmail draft (simulated Gmail, real store, approval, executor and mail gate)."""

import json
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from leadops import enquiries
from leadops.actions import store
from leadops.actions.mail_gate import MailGate
from leadops.api.app import Services, create_app
from leadops.api.security import REQUEST_HEADER, local_hosts
from leadops.live import WriteSessionUnavailable

from fake_crm import NOW, Clock
from fake_gmail import FakeDrafts, MailGateTools
from fake_pipeline import GMAIL_ID, SENDER, message, processed

BASE = "http://127.0.0.1:8000"
PEER = ("127.0.0.1", 50000)
HEADERS = {REQUEST_HEADER: "1"}


class Drafting:
    def __init__(self, body: str, questions: list[dict[str, str]] | None = None) -> None:
        self.text = json.dumps({"body": body, "questions": questions or []})

    def complete(self, request: Any, *, larger_output: bool = False) -> Any:
        from fake_pipeline import reply

        return reply(self.text)


def database(tmp_path: Path, **pipeline: Any) -> Path:
    path = tmp_path / "leadops.db"
    conn = store.connect(path)
    raw = message()
    enquiries.process_and_record(conn, processed(raw=raw, **pipeline), raw, now=NOW)
    conn.close()
    return path


def app_for(db_path: Path, gmail: FakeDrafts | None, clock: Clock) -> TestClient:
    async def inbox(limit: int) -> list[str]:
        raise AssertionError("not used")

    def unused() -> Any:
        raise AssertionError("the CRM session is not used for replies")

    @asynccontextmanager
    async def open_mail_tools() -> AsyncIterator[MailGateTools]:
        if gmail is None:
            raise WriteSessionUnavailable("The mail server could not be started", "mail")
        readonly, consumer = store.open_readonly(db_path), store.open_consumer(db_path)
        try:
            yield MailGateTools(MailGate(readonly, consumer, lambda: gmail, clock))
        finally:
            readonly.close()
            consumer.close()

    services = Services(
        db_path=db_path,
        ttl=timedelta(hours=24),
        open_tools=unused,
        inbox=inbox,
        processor=unused,
        max_messages=1,
        list_limit=1,
        clock=clock,
        open_mail_tools=open_mail_tools,
    )
    return TestClient(
        create_app(services, hosts=local_hosts(8000)), base_url=BASE, client=PEER, headers=HEADERS
    )


@pytest.fixture
def gmail() -> FakeDrafts:
    return FakeDrafts(messages={GMAIL_ID})


@pytest.fixture
def client(tmp_path: Path, gmail: FakeDrafts) -> Iterator[TestClient]:
    with app_for(database(tmp_path), gmail, Clock()) as test_client:
        yield test_client


def get_reply(client: TestClient) -> dict[str, Any]:
    response = client.get(f"/api/enquiries/{GMAIL_ID}/reply")
    assert response.status_code == 200
    return response.json()["reply"]


def save(client: TestClient, current: dict[str, Any], **extra: Any) -> Any:
    return client.post(
        f"/api/enquiries/{GMAIL_ID}/reply/save",
        json={
            "row_id": current["row_id"],
            "payload_hash": current["payload_hash"],
            "reviewer_id": "faisa",
            **extra,
        },
    )


# --- Reading -------------------------------------------------------------------------


def test_the_reply_shows_fixed_recipient_subject_and_the_checked_text(
    client: TestClient,
) -> None:
    reply = get_reply(client)
    assert reply["recipient"] == SENDER and reply["recipient_source"] == "sender"
    assert reply["subject"] == "Re: Quote request"
    assert reply["stated_email_differs"] is True
    current = reply["current"]
    assert (current["version"], current["status"], current["source"]) == (1, "proposed", "ai")
    assert current["body"].startswith("Hi Ingrid Holm")
    assert reply["can_compose"] is False


def test_an_enquiry_without_a_reply_returns_null(tmp_path: Path, gmail: FakeDrafts) -> None:
    with app_for(database(tmp_path, intent="support_request"), gmail, Clock()) as client:
        assert client.get(f"/api/enquiries/{GMAIL_ID}/reply").json() == {"reply": None}
        assert client.get("/api/enquiries/unknown1/reply").status_code == 404


# --- Saving as a Gmail draft ---------------------------------------------------------


def test_approve_and_save_creates_one_draft_and_sends_nothing(
    client: TestClient, gmail: FakeDrafts
) -> None:
    response = save(client, get_reply(client)["current"])
    assert response.status_code == 200
    body = response.json()
    assert body["report"]["status"] == "succeeded"
    (draft_id,) = gmail.creates
    assert body["reply"]["current"]["draft_id"] == draft_id
    assert body["reply"]["current"]["status"] == "succeeded"
    enquiry = client.get(f"/api/enquiries/{GMAIL_ID}").json()
    assert enquiry["next_step"] == "approve"  # the CRM actions are still to decide


def test_saving_twice_creates_nothing_new(client: TestClient, gmail: FakeDrafts) -> None:
    current = get_reply(client)["current"]
    assert save(client, current).status_code == 200
    again = save(client, current)
    assert again.status_code == 409
    assert len(gmail.creates) == 1


def test_a_stale_hash_is_refused_and_nothing_is_created(
    client: TestClient, gmail: FakeDrafts
) -> None:
    current = {**get_reply(client)["current"], "payload_hash": "0" * 64}
    assert save(client, current).json()["error"]["code"] == "hash_mismatch"
    assert gmail.creates == []


def test_without_a_mail_session_nothing_is_approved(tmp_path: Path) -> None:
    with app_for(database(tmp_path), None, Clock()) as client:
        current = get_reply(client)["current"]
        response = save(client, current)
        assert (response.status_code, response.json()["error"]["code"]) == (
            503,
            "mail_unavailable",
        )
        # The approval granted for the attempt was withdrawn: no unused approval remains.
        assert get_reply(client)["current"]["status"] in ("proposed", "expired")


# --- Editing -------------------------------------------------------------------------


def revise(client: TestClient, current: dict[str, Any], body: str) -> Any:
    return client.post(
        f"/api/enquiries/{GMAIL_ID}/reply/revise",
        json={
            "row_id": current["row_id"],
            "payload_hash": current["payload_hash"],
            "body": body,
            "reviewer_id": "faisa",
        },
    )


def test_an_edit_becomes_a_new_version_and_voids_the_old_approval(
    client: TestClient, gmail: FakeDrafts
) -> None:
    first = get_reply(client)["current"]
    response = revise(client, first, "Hello Ingrid,\n\nThank you. We will call you on Monday.")
    assert response.status_code == 200
    second = response.json()["current"]
    assert (second["version"], second["source"]) == (2, "edited")
    # A person may promise a call on a day; the checks report it as warnings to confirm.
    assert second["warnings"] == ["date_not_stated", "follow_up_promise"]
    # The old version cannot be saved any more.
    assert save(client, first).status_code == 409
    # The new one needs its warnings acknowledged.
    refused = save(client, second)
    assert refused.json()["error"]["code"] == "warnings_not_acknowledged"
    assert gmail.creates == []
    saved = save(client, second, acknowledge_warnings=True)
    assert saved.json()["report"]["status"] == "succeeded"
    (draft_id,) = gmail.creates
    assert "Monday" in gmail.drafts[draft_id]["body"]


def test_a_security_block_stores_nothing(client: TestClient) -> None:
    first = get_reply(client)["current"]
    response = revise(client, first, "Hello‮Ingrid")
    assert (response.status_code, response.json()["error"]["code"]) == (422, "reply_blocked")
    assert response.json()["error"]["error_code"] == "irregular_characters"
    assert get_reply(client)["current"]["version"] == 1


def test_an_unchanged_edit_keeps_the_version(client: TestClient) -> None:
    first = get_reply(client)["current"]
    response = revise(client, first, first["body"] + "\n")
    assert response.json()["current"]["version"] == 1


# --- Writing the reply when no checked draft exists ----------------------------------


def test_a_blocked_draft_is_written_by_a_person(tmp_path: Path, gmail: FakeDrafts) -> None:
    failing = Drafting("Hello,\n\nWe can start on Monday for 5000 NOK.")
    with app_for(database(tmp_path, drafting=failing), gmail, Clock()) as client:
        reply = get_reply(client)
        assert (reply["ai_draft_status"], reply["current"], reply["can_compose"]) == (
            "blocked",
            None,
            True,
        )
        assert "5000" not in json.dumps(reply)
        enquiry = client.get(f"/api/enquiries/{GMAIL_ID}").json()
        assert enquiry["next_step"] == "approve"  # CRM first; the reply follows

        written = client.post(
            f"/api/enquiries/{GMAIL_ID}/reply/compose",
            json={"body": "Hello Ingrid,\n\nThank you for your enquiry.", "reviewer_id": "faisa"},
        )
        assert written.status_code == 200
        current = written.json()["current"]
        assert (current["version"], current["source"], current["warnings"]) == (1, "manual", [])
        assert save(client, current).json()["report"]["status"] == "succeeded"


def test_a_clarification_reply_works_without_any_crm_action(
    tmp_path: Path, gmail: FakeDrafts
) -> None:
    clarify = Drafting(
        "Hi Ingrid Holm,\n\nThank you for your enquiry about regular office cleaning.\n\n"
        "Which company are you contacting us for?\n\nBrightwell Facility Services",
        [{"topic": "company", "text": "Which company are you contacting us for?"}],
    )
    with app_for(database(tmp_path, company_name=None, drafting=clarify), gmail, Clock()) as client:
        enquiry = client.get(f"/api/enquiries/{GMAIL_ID}").json()
        assert [a["kind"] for a in enquiry["actions"]] == ["mail.create_reply_draft"]
        assert (enquiry["stage"], enquiry["next_step"]) == ("to_decide", "review_reply")
        reply = get_reply(client)
        assert (reply["draft_kind"], reply["required_topics"]) == ("clarification", ["company"])
        assert save(client, reply["current"]).json()["report"]["status"] == "succeeded"
        after = client.get(f"/api/enquiries/{GMAIL_ID}").json()
        assert (after["stage"], after["resolution"]) == ("done", "reply_saved")


def test_compose_is_refused_while_a_reply_exists(client: TestClient) -> None:
    response = client.post(
        f"/api/enquiries/{GMAIL_ID}/reply/compose",
        json={"body": "Another reply.", "reviewer_id": "faisa"},
    )
    assert response.json()["error"]["code"] == "reply_exists"


def test_reply_requests_need_the_request_header(client: TestClient) -> None:
    current = get_reply(client)["current"]
    response = client.post(
        f"/api/enquiries/{GMAIL_ID}/reply/save",
        json={
            "row_id": current["row_id"],
            "payload_hash": current["payload_hash"],
            "reviewer_id": "faisa",
        },
        headers={REQUEST_HEADER: ""},
    )
    assert response.status_code in (400, 403)
