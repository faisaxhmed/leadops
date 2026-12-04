"""Customer replies: recipient choice, stored context, version 1, human text checks and
the reply's place in the enquiry stages."""

import json
import sqlite3
from collections.abc import Iterator
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from leadops import enquiries, replies
from leadops.actions import store
from leadops.actions.authorization import Reviewer
from leadops.actions.envelope import REPLY_KIND, ReplyDraftAction
from leadops.app_service import AppService, EnquiryStage, enquiry_stage
from leadops.extraction_model import ModelReply

from fake_crm import NOW
from fake_pipeline import (
    EXTRACTED_EMAIL,
    GMAIL_ID,
    REPLY_BODY,
    SENDER,
    message,
    processed,
    reply,
)


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    connection = store.connect(tmp_path / "leadops.sqlite")
    yield connection
    connection.close()


class Drafting:
    """Answers with a fixed draft body and questions."""

    def __init__(self, body: str, questions: list[dict[str, str]] | None = None) -> None:
        self.text = json.dumps({"body": body, "questions": questions or []})

    def complete(self, request: Any, *, larger_output: bool = False) -> ModelReply:
        return reply(self.text)


CLARIFY_BODY = (
    "Hi Ingrid Holm,\n\nThank you for your enquiry about regular office cleaning.\n\n"
    "Which company are you contacting us for?\n\nBrightwell Facility Services"
)
CLARIFY = Drafting(
    CLARIFY_BODY,
    [{"topic": "company", "text": "Which company are you contacting us for?"}],
)


def faisa() -> Reviewer:
    return Reviewer("faisa", "dashboard")


# --- Recipient -----------------------------------------------------------------------


def test_the_sender_is_the_recipient_without_reply_to() -> None:
    chosen = replies.choose_recipient(message())
    assert (chosen.address, chosen.source, chosen.reason) == (SENDER, "sender", None)


def test_a_single_reply_to_address_wins_over_the_sender() -> None:
    raw = message().model_copy(update={"reply_to": ("sales@nordvik-logistics.example",)})
    chosen = replies.choose_recipient(raw)
    assert (chosen.address, chosen.source) == ("sales@nordvik-logistics.example", "reply_to")


@pytest.mark.parametrize(
    ("reply_to", "sender", "reason"),
    [
        (("a@nordvik.example", "b@nordvik.example"), SENDER, "multiple_reply_to"),
        (("no-reply@nordvik.example",), SENDER, "no_reply_address"),
        ((), "noreply@forms.example.no", "no_reply_address"),
        ((), "mailer-daemon@nordvik.example", "no_reply_address"),
        ((), "not an address", "unusable_address"),
        ((), "", "unusable_address"),
        ((), "kåre@nordvik.example", "unusable_address"),
    ],
)
def test_no_automatic_recipient(reply_to: tuple[str, ...], sender: str, reason: str) -> None:
    raw = message(sender=sender).model_copy(update={"reply_to": reply_to})
    chosen = replies.choose_recipient(raw)
    assert (chosen.address, chosen.reason) == (None, reason)


def test_an_unusable_reply_to_never_falls_back_to_the_sender() -> None:
    raw = message().model_copy(update={"reply_to": ("noreply@nordvik.example",)})
    assert replies.choose_recipient(raw).address is None


def test_the_address_written_in_the_body_is_never_the_recipient(
    conn: sqlite3.Connection,
) -> None:
    raw = message()
    plan = replies.build_reply_plan(processed(raw=raw), raw, now=NOW)
    assert plan is not None and plan.action is not None
    assert plan.action.payload.to == SENDER != EXTRACTED_EMAIL
    assert plan.context.stated_email_differs is True
    assert plan.action.review_flags == ("stated_email_differs",)


# --- Subject and threading -----------------------------------------------------------


@pytest.mark.parametrize(
    ("subject", "expected"),
    [
        ("Quote request", "Re: Quote request"),
        ("RE: Quote request", "RE: Quote request"),
        ("  Quote\n\trequest  ", "Re: Quote request"),
        ("", replies.FALLBACK_SUBJECT),
        ("x" * 500, replies.FALLBACK_SUBJECT),
        ("Quote​request", replies.FALLBACK_SUBJECT),
    ],
)
def test_reply_subject(subject: str, expected: str) -> None:
    assert replies.reply_subject(subject) == expected


def test_in_reply_to_keeps_only_a_well_formed_message_id() -> None:
    assert replies.in_reply_to(" <abc@mail.example.no> ") == "<abc@mail.example.no>"
    assert replies.in_reply_to("abc@mail") is None
    assert replies.in_reply_to(None) is None


# --- Plan and storage ----------------------------------------------------------------


def test_a_checked_model_draft_becomes_version_1(conn: sqlite3.Connection) -> None:
    raw = message().model_copy(update={"rfc_message_id": "<m1@nordvik.example>"})
    result = processed(raw=raw)
    plan = replies.build_reply_plan(result, raw, now=NOW)
    assert plan is not None and isinstance(plan.action, ReplyDraftAction)
    action = plan.action
    assert action.version == 1 and action.basis.source == "ai"
    assert action.payload.subject == "Re: Quote request"
    # The checked model text, with the business's confirmation of the matched service.
    assert action.payload.body.startswith(REPLY_BODY.rsplit("\n\n", 1)[0])
    assert "Office cleaning is one of the services we offer." in action.payload.body
    assert (action.target.thread_id, action.target.in_reply_to) == (
        "thread-1",
        "<m1@nordvik.example>",
    )

    row = replies.store_reply_plan(conn, plan, actor="leadops", now=NOW)
    assert store.get_action(conn, row).status == "proposed"
    assert replies.store_reply_plan(conn, plan, actor="leadops", now=NOW) is None
    stored = replies.get_reply_context(conn, GMAIL_ID)
    assert stored == plan.context
    assert stored.request().customer.company_name == "Nordvik Logistics"


def test_a_failed_draft_keeps_its_context_but_never_its_text(conn: sqlite3.Connection) -> None:
    raw = message()
    leak = "We can start on Monday for 5000 NOK."
    result = processed(raw=raw, drafting=Drafting(f"Hello,\n\n{leak}"))
    plan = replies.build_reply_plan(result, raw, now=NOW)
    assert plan is not None and plan.action is None
    assert plan.context.ai_draft_status == "blocked"
    assert "currency_or_percent" in plan.context.ai_violations
    replies.store_reply_plan(conn, plan, actor="leadops", now=NOW)
    for table in ("reply_contexts", "actions", "action_events"):
        for row in conn.execute(f"SELECT * FROM {table}"):
            assert "5000" not in json.dumps(row, default=str)
            assert "Monday" not in json.dumps(row, default=str)


def test_no_recipient_means_context_but_no_action() -> None:
    raw = message(sender="noreply@forms.example.no")
    plan = replies.build_reply_plan(processed(raw=raw), raw, now=NOW)
    assert plan is not None and plan.action is None
    assert plan.context.no_recipient_reason == "no_reply_address"


def test_no_reply_is_planned_for_an_enquiry_that_is_not_a_lead() -> None:
    raw = message()
    result = processed(raw=raw, intent="support_request")
    assert replies.build_reply_plan(result, raw, now=NOW) is None


def test_processing_records_the_reply_with_the_enquiry(conn: sqlite3.Connection) -> None:
    raw = message()
    enquiries.process_and_record(conn, processed(raw=raw), raw, now=NOW)
    kinds = [kind for (kind,) in conn.execute("SELECT kind FROM actions ORDER BY row_id")]
    assert kinds == ["crm.create_lead", "crm.create_followup_task", REPLY_KIND]
    assert replies.get_reply_context(conn, GMAIL_ID) is not None


def test_a_reply_has_no_dependency_on_crm_actions(conn: sqlite3.Connection) -> None:
    raw = message()
    enquiries.process_and_record(conn, processed(raw=raw), raw, now=NOW)
    (depends_on,) = conn.execute(
        "SELECT depends_on FROM actions WHERE kind = ?", (REPLY_KIND,)
    ).fetchone()
    assert depends_on is None


# --- Versions bind the exact text ----------------------------------------------------


def test_recipient_and_subject_come_from_the_context_only(conn: sqlite3.Connection) -> None:
    raw = message()
    plan = replies.build_reply_plan(processed(raw=raw), raw, now=NOW)
    edited = replies.reply_envelope(
        plan.context, "Hello again.", source="edited", version=2, warnings=("contact_details",)
    )
    assert edited.payload.to == plan.action.payload.to
    assert edited.payload.subject == plan.action.payload.subject
    assert edited.action_id == plan.action.action_id
    assert edited.basis.warnings == ("contact_details",)
    from leadops.actions.envelope import payload_hash

    assert payload_hash(edited) != payload_hash(plan.action)


# --- Checks on a person's text -------------------------------------------------------


def request() -> Any:
    raw = message()
    plan = replies.build_reply_plan(processed(raw=raw), raw, now=NOW)
    return plan.context.request()


def test_prices_commitments_links_and_contact_details_are_warnings_for_a_person() -> None:
    body = (
        "Hi Ingrid,\n\nWe can start on Monday 1 December. The price is 4500 NOK per month.\n"
        "Call me on +47 012 34 567 or see https://brightwell.example.no.\n\nKari"
    )
    check = replies.check_human_text(body, request())
    assert check.blocks == ()
    assert {"availability_or_commitment", "currency_or_percent", "contact_details"} <= set(
        check.warnings
    )


@pytest.mark.parametrize(
    ("body", "block"),
    [
        ("   \n  ", "empty_body"),
        ("x" * 10_001, "body_too_long"),
        ("Hello‮Ingrid", "irregular_characters"),
        ("Hello​Ingrid", "irregular_characters"),
    ],
)
def test_security_controls_block_a_persons_text(body: str, block: str) -> None:
    assert block in replies.check_human_text(body, request()).blocks


def test_line_breaks_are_normalized_before_checking() -> None:
    check = replies.check_human_text("Hello Ingrid,  \r\n\r\nThanks.\r\n", request())
    assert check.body == "Hello Ingrid,\n\nThanks."
    assert check.blocks == ()


def test_crm_names_and_question_structure_do_not_apply_to_a_persons_text() -> None:
    check = replies.check_human_text("Hello Ingrid,\n\nThanks for writing.", request())
    assert not set(check.warnings) & {"question_not_in_body", "crm_name", "body_too_long"}


# --- Stages ------------------------------------------------------------------------


def test_a_clarification_reply_is_decided_without_any_crm_action(
    conn: sqlite3.Connection,
) -> None:
    raw = message()
    result = processed(raw=raw, company_name=None, drafting=CLARIFY)
    assert result.qualification.classification == "needs_clarification"
    enquiries.process_and_record(conn, result, raw, now=NOW)
    (row,) = conn.execute("SELECT row_id FROM actions").fetchone()
    app = AppService(conn, ttl=timedelta(hours=24), clock=lambda: NOW)
    assert app.enquiry(GMAIL_ID).stage == EnquiryStage("to_decide", "review_reply", row)

    app.approve(row, store.get_action(conn, row).payload_hash, faisa())
    view = app.enquiry(GMAIL_ID)
    assert view.stage == EnquiryStage("to_decide", "save_reply", row)

    # Once saved as a Gmail draft, the clarification enquiry is done.
    saved = tuple(replace(a, status="succeeded") for a in view.actions)
    context = replies.get_reply_context(conn, GMAIL_ID)
    assert enquiry_stage(view.record, saved, context) == EnquiryStage(
        "done", None, resolution="reply_saved"
    )


def test_a_failed_draft_asks_the_person_to_write_the_reply(conn: sqlite3.Connection) -> None:
    raw = message()
    result = processed(raw=raw, company_name=None)  # the plain fake draft lacks the question
    enquiries.process_and_record(conn, result, raw, now=NOW)
    assert conn.execute("SELECT count(*) FROM actions").fetchone()[0] == 0
    app = AppService(conn, ttl=timedelta(hours=24), clock=lambda: NOW)
    assert app.enquiry(GMAIL_ID).stage == EnquiryStage("to_decide", "write_reply")


def test_without_a_recipient_the_enquiry_keeps_its_earlier_step(conn: sqlite3.Connection) -> None:
    raw = message(sender="noreply@forms.example.no")
    result = processed(raw=raw, company_name=None, drafting=CLARIFY)
    enquiries.process_and_record(conn, result, raw, now=NOW)
    app = AppService(conn, ttl=timedelta(hours=24), clock=lambda: NOW)
    assert app.enquiry(GMAIL_ID).stage.next_step == "clarify_with_customer"


def test_the_crm_plan_ignores_the_reply(conn: sqlite3.Connection) -> None:
    raw = message()
    recorded = enquiries.process_and_record(conn, processed(raw=raw), raw, now=NOW)
    app = AppService(conn, ttl=timedelta(hours=24), clock=lambda: NOW)
    crm_rows = {recorded.stored.lead_row, recorded.stored.task_row}
    view = app.enquiry(GMAIL_ID)
    assert view.stage == EnquiryStage("to_decide", "approve", recorded.stored.lead_row)
    assert {a.row_id for a in view.actions} - crm_rows == {
        a.row_id for a in view.actions if a.kind == REPLY_KIND
    }
