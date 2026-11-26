"""Run the real enquiry pipeline with fake Claude replies and a fake read-only CRM."""

import json
from datetime import UTC, datetime
from typing import Any

import anyio
from mcp.types import CallToolResult

from leadops.business_profile import BusinessProfile
from leadops.crm.projection import SearchMatch
from leadops.extraction_model import ModelReply
from leadops.extraction_recovery import LEAD_FIELDS, UNCERTAIN_FIELDS_KEY
from leadops.integrations.gmail_adapter import RawEmail
from leadops.pipeline import EnquiryResult, process_enquiry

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
GMAIL_ID = "18c2f0a9b7d3e1f4"
SENDER = "ingrid@nordvik-logistics.example"
EXTRACTED_EMAIL = "ingrid.holm@nordvik.example"
CONTACT = "003000000000001AAA"
LEAD = "00Q000000000002AAA"
ACCOUNT = "001000000000003AAA"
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
CUSTOMER_TEXT = ("Ingrid", "Holm", "Nordvik", "nordvik", "@")


def reply(text: str) -> ModelReply:
    return ModelReply(
        text=text,
        stop_reason="end_turn",
        refusal_category=None,
        model="claude-haiku-5-5",
        request_id="req_1",
        input_tokens=100,
        output_tokens=50,
        transport_retries=0,
        max_tokens=4096,
    )


class FakeExtraction:
    def __init__(self, **fields: Any) -> None:
        payload = {field: {**DETAILS, **fields}.get(field) for field in LEAD_FIELDS}
        payload[UNCERTAIN_FIELDS_KEY] = []
        self.text = json.dumps(payload)
        self.calls = 0

    def complete(self, enquiry: Any, *, larger_output: bool = False) -> ModelReply:
        self.calls += 1
        return reply(self.text)


class RefusingExtraction:
    def complete(self, enquiry: Any, *, larger_output: bool = False) -> ModelReply:
        return ModelReply(
            text=None,
            stop_reason="refusal",
            refusal_category="cyber",
            model="claude-haiku-5-5",
            request_id="req_1",
            input_tokens=1,
            output_tokens=1,
            transport_retries=0,
            max_tokens=4096,
        )


class FakeDrafting:
    def __init__(self) -> None:
        self.calls = 0

    def complete(self, request: Any, *, larger_output: bool = False) -> ModelReply:
        self.calls += 1
        return reply(json.dumps({"body": REPLY_BODY, "questions": []}))


def match(record_id: str, record_type: str, company: str, account_id: str | None = None) -> dict:
    return SearchMatch(
        record_id=record_id,
        record_type=record_type,  # type: ignore[arg-type]
        account_id=account_id,
        company_name=company,
        status=None,
        last_activity_date=None,
        matched_criteria=["email"],
    ).model_dump(mode="json")


class FakeCrm:
    """A read-only CRM session answering search_crm by the searched value."""

    def __init__(self, by_value: dict[str, Any] | None = None) -> None:
        self.by_value = by_value or {}
        self.calls: list[tuple[str, dict[str, object]]] = []

    async def call_tool(self, name: str, arguments: dict[str, object]) -> CallToolResult:
        self.calls.append((name, arguments))
        response = self.by_value.get(str(next(iter(arguments.values()))), [])
        if isinstance(response, BaseException):
            raise response
        return CallToolResult(content=[], structuredContent={"result": response})


def message(sender: str = SENDER, headers: dict[str, str] | None = None) -> RawEmail:
    return RawEmail(
        gmail_id=GMAIL_ID,
        thread_id="thread-1",
        rfc_message_id=None,
        from_address=sender,
        subject="Quote request",
        received_at=datetime(2026, 11, 20, tzinfo=UTC),
        body_text="Hello, we need regular office cleaning from next week.",
        automation_headers=headers or {},
    )


def processed(
    crm: FakeCrm | None = None,
    raw: RawEmail | None = None,
    extraction: Any = None,
    drafting: Any = None,
    **fields: Any,
) -> EnquiryResult:
    async def go() -> EnquiryResult:
        return await process_enquiry(
            raw or message(),
            extraction_model=extraction or FakeExtraction(**fields),
            drafting_model=drafting or FakeDrafting(),
            profile=PROFILE,
            crm_session=FakeCrm() if crm is None else crm,
        )

    return anyio.run(go)


def exact_crm() -> FakeCrm:
    return FakeCrm(
        {
            EXTRACTED_EMAIL: [match(CONTACT, "Contact", "Nordvik Logistics AS", "001X")],
            "nordvik.example": [match(LEAD, "Lead", "Bryggen Consulting AS")],
        }
    )
