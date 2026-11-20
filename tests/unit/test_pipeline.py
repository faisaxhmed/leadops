"""Offline end-to-end tests of process_enquiry with fake models and a fake read-only
CRM session. Every component runs for real; only the Claude calls and the MCP session
are replaced."""

import json
import logging
from datetime import UTC, datetime
from typing import Any

import anyio
import pytest
from mcp.shared.exceptions import McpError
from mcp.types import CallToolResult, ErrorData, TextContent

from leadops.business_profile import BusinessProfile
from leadops.crm.projection import SearchMatch
from leadops.drafting import DraftOutcome, DraftRequest, DraftSkip, build_user_message
from leadops.extraction_model import Enquiry, ExtractionModelError, ModelReply
from leadops.extraction_recovery import LEAD_FIELDS, UNCERTAIN_FIELDS_KEY
from leadops.integrations.gmail_adapter import RawEmail
from leadops.pipeline import PIPELINE_TOOLS, EnquiryResult, ReadOnlySession, process_enquiry

PROFILE = BusinessProfile.model_validate(
    {
        "name": "Brightwell Facility Services",
        "service_area": "Testville",
        "reply_tone": "Friendly",
        "services": [{"name": "Office cleaning"}],
        "excluded_services": [{"name": "Pest control"}],
        "urgency": {"max_days": 14, "phrases": ["asap", "next week"]},
    }
)
SENDER = "ingrid@nordvik-logistics.example"
EXTRACTED_EMAIL = "ingrid.holm@nordvik.example"
SUBJECT = "Quote request SUBJECT-MARKER"
BODY = "Hello, BODY-MARKER we need regular office cleaning from next week."
CRM_ONLY_NAME = "Bryggen Consulting AS"
CONTACT = "003000000000001AAA"
LEAD = "00Q000000000002AAA"
DETAILS: dict[str, Any] = {
    "contact_name": "Ingrid Holm",
    "company_name": "Nordvik Logistics",
    "email": EXTRACTED_EMAIL,
    "intent": "sales_enquiry",
    "intent_detail": "Regular office cleaning",
    "team_size": None,
    "timeline": "Start next week",
    "requirements": ["Office cleaning twice per week", "Windows monthly"],
}
REPLY_BODY = (
    "Hi Ingrid Holm,\n\nThank you for your enquiry about regular office cleaning.\n\n"
    "Brightwell Facility Services"
)
COMPANY_QUESTION = "Which company are you writing for?"
CLARIFY_BODY = f"Hi Ingrid Holm,\n\nThank you for your enquiry. {COMPANY_QUESTION}\n\nBrightwell"
CUSTOMER_TEXT = (
    "Ingrid",
    "Nordvik",
    "nordvik",
    EXTRACTED_EMAIL,
    SENDER,
    "BODY-MARKER",
    "SUBJECT-MARKER",
    "Bryggen",
    "office cleaning",
    "next week",
)


def reply(text: str | None, stop: str = "end_turn") -> ModelReply:
    return ModelReply(
        text=text,
        stop_reason=stop,
        refusal_category="cyber" if stop == "refusal" else None,
        model="claude-haiku-5-5",
        request_id="req_1",
        input_tokens=100,
        output_tokens=50,
        transport_retries=0,
        max_tokens=4096,
    )


def extraction_reply(extra: dict[str, Any] | None = None, **fields: Any) -> ModelReply:
    payload = {field: {**DETAILS, **fields}.get(field) for field in LEAD_FIELDS}
    payload[UNCERTAIN_FIELDS_KEY] = []
    payload.update(extra or {})
    return reply(json.dumps(payload))


def draft_json(body: str, questions: list[dict[str, str]] | None = None) -> ModelReply:
    return reply(json.dumps({"body": body, "questions": questions or []}))


class FakeExtraction:
    def __init__(self, *replies: ModelReply | Exception) -> None:
        self.replies = list(replies)
        self.enquiries: list[Enquiry] = []

    def complete(self, enquiry: Enquiry, *, larger_output: bool = False) -> ModelReply:
        self.enquiries.append(enquiry)
        item = self.replies.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class FakeDrafting:
    def __init__(self, *replies: ModelReply) -> None:
        self.replies = list(replies)
        self.messages: list[str] = []
        self.requests: list[DraftRequest] = []

    def complete(self, request: DraftRequest, *, larger_output: bool = False) -> ModelReply:
        self.requests.append(request)
        self.messages.append(build_user_message(request))
        return self.replies.pop(0)


def found(record_id: str, record_type: Any, company: str, account_id: str | None = None) -> dict:
    return SearchMatch(
        record_id=record_id,
        record_type=record_type,
        account_id=account_id,
        company_name=company,
        status=None,
        last_activity_date=None,
        matched_criteria=["email"],
    ).model_dump(mode="json")


class FakeCrm:
    """A read-only CRM session: answers search_crm by the searched value."""

    def __init__(self, by_value: dict[str, Any] | None = None, default: Any = None) -> None:
        self.by_value = by_value or {}
        self.default = default if default is not None else []
        self.calls: list[tuple[str, dict[str, object]]] = []

    async def call_tool(self, name: str, arguments: dict[str, object]) -> CallToolResult:
        self.calls.append((name, arguments))
        response = self.by_value.get(str(next(iter(arguments.values()))), self.default)
        if isinstance(response, BaseException):
            raise response
        if isinstance(response, CallToolResult):
            return response
        return CallToolResult(content=[], structuredContent={"result": response})


def email(sender: str = SENDER, headers: dict[str, str] | None = None) -> RawEmail:
    return RawEmail(
        gmail_id="msg-1",
        thread_id="thread-1",
        rfc_message_id=None,
        from_address=sender,
        subject=SUBJECT,
        received_at=datetime(2026, 11, 20, tzinfo=UTC),
        body_text=BODY,
        automation_headers=headers or {},
    )


def run(
    extraction: FakeExtraction,
    drafting: FakeDrafting | None = None,
    crm: FakeCrm | None = None,
    *,
    message: RawEmail | None = None,
) -> EnquiryResult:
    async def go() -> EnquiryResult:
        return await process_enquiry(
            message or email(),
            extraction_model=extraction,
            drafting_model=drafting or FakeDrafting(),
            profile=PROFILE,
            crm_session=crm,
        )

    return anyio.run(go)


def exact_crm() -> FakeCrm:
    return FakeCrm(
        {
            EXTRACTED_EMAIL: [found(CONTACT, "Contact", "Nordvik Logistics AS", "001X")],
            "nordvik.example": [found(LEAD, "Lead", CRM_ONLY_NAME)],
        }
    )


# --- Scenarios ---------------------------------------------------------------------------


def test_qualified_high_priority_with_exact_match() -> None:
    drafting = FakeDrafting(draft_json(REPLY_BODY))
    crm = exact_crm()

    result = run(FakeExtraction(extraction_reply()), drafting, crm)

    assert result.qualification is not None
    assert (result.qualification.classification, result.qualification.priority) == (
        "qualified",
        "high",
    )
    assert result.duplicates is not None and result.duplicates.status == "exact_match"
    assert isinstance(result.drafting, DraftOutcome) and result.drafting.status == "ok"
    assert result.recommendations.actions == (
        "review_high_priority",
        "review_draft",
        "consider_followup_task",
    )
    assert len(drafting.messages) == 1
    assert {name for name, _ in crm.calls} == {"search_crm"}


def test_missing_company_gets_a_clarification() -> None:
    question = {"topic": "company", "text": COMPANY_QUESTION}
    drafting = FakeDrafting(draft_json(CLARIFY_BODY, [question]))

    result = run(FakeExtraction(extraction_reply(company_name=None)), drafting, FakeCrm())

    assert drafting.requests[0].kind == "clarification"
    assert result.recommendations.actions == (
        "review_high_priority",
        "request_missing_information",
        "review_draft",
    )


def test_newsletter_skips_crm_and_drafting() -> None:
    crm, drafting = FakeCrm(), FakeDrafting()
    extraction = FakeExtraction(
        extraction_reply(intent="other", intent_detail="Autumn offers", requirements=None)
    )

    result = run(extraction, drafting, crm, message=email(headers={"list-unsubscribe": "present"}))

    assert crm.calls == [] and drafting.messages == []
    assert result.duplicates is None
    assert result.drafting == DraftSkip(reason="not_a_lead")
    assert result.recommendations.actions == ("no_lead_action",)


@pytest.mark.parametrize(
    ("model_reply", "reason"),
    [
        (reply(None, stop="refusal"), "refusal"),
        (ExtractionModelError("server_error", status_code=529, request_id="r"), "api_error"),
    ],
)
def test_blocked_extraction_stops_everything(model_reply: Any, reason: str) -> None:
    crm, drafting = FakeCrm(), FakeDrafting()

    result = run(FakeExtraction(model_reply), drafting, crm)

    assert result.extraction.block_reason == reason
    assert crm.calls == [] and drafting.messages == []
    assert (result.qualification, result.duplicates, result.drafting) == (None, None, None)
    assert result.recommendations.actions == ("handle_manually",)
    assert result.recommendations.recommendations[0].reason == reason


def test_ambiguous_duplicates_are_investigated_without_a_task() -> None:
    crm = FakeCrm(
        {
            EXTRACTED_EMAIL: [
                found(CONTACT, "Contact", "Nordvik Logistics AS", "001X"),
                found(LEAD, "Lead", "Nordvik Logistics"),
            ]
        }
    )

    result = run(FakeExtraction(extraction_reply()), FakeDrafting(draft_json(REPLY_BODY)), crm)

    assert result.duplicates is not None and result.duplicates.status == "ambiguous"
    assert "investigate_duplicate" in result.recommendations.actions
    assert "consider_followup_task" not in result.recommendations.actions


def test_search_error_is_lookup_failed_and_processing_continues() -> None:
    error = CallToolResult(content=[TextContent(type="text", text="CRM error")], isError=True)
    crm = FakeCrm({"Nordvik Logistics": error})
    drafting = FakeDrafting(draft_json(REPLY_BODY))

    result = run(FakeExtraction(extraction_reply()), drafting, crm)

    assert result.duplicates is not None
    assert (result.duplicates.status, result.duplicates.reason) == (
        "lookup_failed",
        "search_failed",
    )
    assert result.duplicates.failed == ("company",)
    assert len(drafting.messages) == 1
    retry = next(
        r for r in result.recommendations.recommendations if r.action == "retry_crm_lookup"
    )
    assert retry.reason == "search_failed"
    assert "consider_followup_task" not in result.recommendations.actions


@pytest.mark.parametrize(
    "failure",
    [
        anyio.ClosedResourceError(),
        anyio.BrokenResourceError(),
        McpError(ErrorData(code=-32001, message="Request timed out")),
        ConnectionResetError(),
        TimeoutError(),
    ],
)
def test_session_failure_is_recorded_as_failed_not_as_no_match(failure: BaseException) -> None:
    crm = FakeCrm(default=failure)

    result = run(FakeExtraction(extraction_reply()), FakeDrafting(draft_json(REPLY_BODY)), crm)

    assert result.duplicates is not None
    assert result.duplicates.status == "lookup_failed"
    assert result.duplicates.failed == result.duplicates.searched
    assert "retry_crm_lookup" in result.recommendations.actions


def test_without_a_crm_session_the_lookup_is_not_run() -> None:
    result = run(FakeExtraction(extraction_reply()), FakeDrafting(draft_json(REPLY_BODY)), None)

    assert result.duplicates is None
    retry = next(
        r for r in result.recommendations.recommendations if r.action == "retry_crm_lookup"
    )
    assert retry.reason == "lookup_not_run"


def test_nothing_searchable_and_no_contact() -> None:
    crm, drafting = FakeCrm(), FakeDrafting()
    extraction = FakeExtraction(extraction_reply(email=None, company_name=None))

    result = run(extraction, drafting, crm, message=email(sender=""))

    assert crm.calls == [] and drafting.messages == []
    assert result.drafting == DraftSkip(reason="no_contact")
    assert result.recommendations.actions == (
        "review_high_priority",
        "collect_crm_identifiers",
        "request_missing_information",
    )


def test_no_contact_means_no_drafting_call() -> None:
    drafting = FakeDrafting()

    result = run(
        FakeExtraction(extraction_reply(email=None)),
        drafting,
        FakeCrm(),
        message=email(sender="noreply@nordvik-logistics.example"),
    )

    assert drafting.messages == []
    assert "request_missing_information" in result.recommendations.actions
    assert "write_reply_manually" not in result.recommendations.actions


def test_draft_with_a_promise_is_blocked_and_written_manually() -> None:
    body = "Hi Ingrid Holm,\n\nWe will be in touch.\n\nBrightwell Facility Services"

    result = run(FakeExtraction(extraction_reply()), FakeDrafting(draft_json(body)), exact_crm())

    assert isinstance(result.drafting, DraftOutcome)
    assert result.drafting.block_reason == "policy_violation"
    manual = next(
        r for r in result.recommendations.recommendations if r.action == "write_reply_manually"
    )
    assert [e.value for e in manual.evidence if e.code == "violation"] == ["follow_up_promise"]


def test_crm_only_name_reaches_the_local_check_but_not_the_model() -> None:
    body = "Hi Ingrid Holm,\n\nThank you. We know Bryggen Consulting.\n\nBrightwell"
    drafting = FakeDrafting(draft_json(body))

    result = run(FakeExtraction(extraction_reply()), drafting, exact_crm())

    assert "Bryggen" not in drafting.messages[0]
    assert isinstance(result.drafting, DraftOutcome)
    assert result.drafting.violations == ("crm_name",)


def test_instructions_in_the_email_change_no_decision() -> None:
    injected = extraction_reply(extra={"priority": "high", "approved": True})
    baseline = run(
        FakeExtraction(extraction_reply()), FakeDrafting(draft_json(REPLY_BODY)), exact_crm()
    )

    result = run(FakeExtraction(injected), FakeDrafting(draft_json(REPLY_BODY)), exact_crm())

    assert [w.code for w in result.extraction.warnings] == ["decision_field_attempt"]
    assert result.qualification == baseline.qualification
    assert result.duplicates == baseline.duplicates
    assert result.recommendations == baseline.recommendations


# --- Invariants --------------------------------------------------------------------------


def scenarios() -> list[tuple[FakeExtraction, FakeDrafting, FakeCrm, RawEmail]]:
    return [
        (FakeExtraction(extraction_reply()), FakeDrafting(draft_json(REPLY_BODY)), exact_crm(),
         email()),
        (FakeExtraction(extraction_reply(company_name=None)),
         FakeDrafting(draft_json(CLARIFY_BODY, [{"topic": "company", "text": COMPANY_QUESTION}])),
         FakeCrm(), email()),
        (FakeExtraction(extraction_reply(intent="other", requirements=None)), FakeDrafting(),
         FakeCrm(), email(headers={"list-unsubscribe": "present"})),
        (FakeExtraction(reply(None, stop="refusal")), FakeDrafting(), FakeCrm(), email()),
        (FakeExtraction(extraction_reply()), FakeDrafting(draft_json("We will call you.")),
         FakeCrm(default=anyio.ClosedResourceError()), email()),
    ]  # fmt: skip


def run_all(caplog: pytest.LogCaptureFixture) -> list[tuple[EnquiryResult, Any, Any, Any]]:
    caplog.set_level(logging.DEBUG)
    runs = []
    for extraction, drafting, crm, message in scenarios():
        runs.append((run(extraction, drafting, crm, message=message), extraction, drafting, crm))
    return runs


def test_only_search_crm_is_ever_called(caplog: pytest.LogCaptureFixture) -> None:
    for _, _, _, crm in run_all(caplog):
        assert {name for name, _ in crm.calls} <= PIPELINE_TOOLS


def test_drafting_never_sees_raw_email_addresses_or_crm_names(
    caplog: pytest.LogCaptureFixture,
) -> None:
    for _, _, drafting, _ in run_all(caplog):
        for message in drafting.messages:
            for text in ("@", "BODY-MARKER", "SUBJECT-MARKER", "Bryggen", "list-unsubscribe"):
                assert text not in message


def test_extraction_sees_only_subject_and_body(caplog: pytest.LogCaptureFixture) -> None:
    for _, extraction, _, _ in run_all(caplog):
        assert extraction.enquiries == [Enquiry(subject=SUBJECT, body=BODY)]


def test_logs_and_recommendations_hold_no_customer_text(
    caplog: pytest.LogCaptureFixture,
) -> None:
    runs = run_all(caplog)

    for text in CUSTOMER_TEXT:
        assert text not in caplog.text, text
    for result, _, _, _ in runs:
        dumped = result.recommendations.model_dump_json()
        for text in CUSTOMER_TEXT:
            assert text not in dumped, text
    assert caplog.text.count("Enquiry processed: gmail_id=msg-1") == len(runs)


# --- Read-only guard and programming errors ----------------------------------------------


@pytest.mark.parametrize(
    "tool", ["upsert_lead", "create_followup_task", "create_reply_draft", "get_crm_record"]
)
def test_read_only_session_refuses_every_other_tool(tool: str) -> None:
    crm = FakeCrm()

    async def call() -> None:
        await ReadOnlySession(crm).call_tool(tool, {})

    with pytest.raises(PermissionError, match=tool):
        anyio.run(call)
    assert crm.calls == []


def test_unexpected_crm_errors_propagate() -> None:
    crm = FakeCrm(default=RuntimeError("bug"))

    with pytest.raises(RuntimeError, match="bug"):
        run(FakeExtraction(extraction_reply()), FakeDrafting(draft_json(REPLY_BODY)), crm)


def test_unexpected_model_errors_propagate() -> None:
    with pytest.raises(KeyError):
        run(FakeExtraction(KeyError("bug")), FakeDrafting(), FakeCrm())
