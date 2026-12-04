from datetime import UTC, datetime
from typing import Any

import anyio
import pytest
from mcp.shared.exceptions import McpError
from mcp.types import CallToolResult, ErrorData, TextContent
from pydantic import ValidationError

from leadops.crm.projection import SearchMatch
from leadops.crm.search import SEARCH_LIMIT
from leadops.duplicates import (
    STATUS_FOR_REASON,
    Candidate,
    DuplicateAssessment,
    DuplicateReason,
    PlannedSearch,
    SearchOutcome,
    SearchPlan,
    SkippedSearch,
    assess_duplicates,
    company_key,
    compare_companies,
    lookup_duplicates,
    plan_duplicate_searches,
)
from leadops.extraction import LeadDetails
from leadops.integrations.gmail_adapter import RawEmail

EXTRACTED = "ingrid.holm@nordvik.example"
SENDER = "ingrid@nordvik-logistics.example"
COMPANY = "Nordvik Logistics"

CONTACT = "003000000000001AAA"
ACCOUNT = "001000000000001AAA"
LEAD_B = "00Q000000000002AAA"
LEAD_C = "00Q000000000003AAA"
OTHER_ACCOUNT = "001000000000009AAA"


def raw_email(from_address: str = SENDER) -> RawEmail:
    return RawEmail(
        gmail_id="msg-1",
        thread_id="thread-1",
        rfc_message_id=None,
        from_address=from_address,
        subject="Cleaning quote",
        received_at=datetime(2026, 11, 20, tzinfo=UTC),
        body_text="",
    )


def plan(
    email: str | None = EXTRACTED, company: str | None = COMPANY, sender: str = SENDER
) -> SearchPlan:
    return plan_duplicate_searches(
        LeadDetails(email=email, company_name=company), raw_email(sender)
    )


def match(
    record_id: str,
    record_type: Any,
    company: str | None,
    account_id: str | None = None,
) -> SearchMatch:
    return SearchMatch(
        record_id=record_id,
        record_type=record_type,
        account_id=account_id,
        company_name=company,
        status=None,
        last_activity_date=None,
        matched_criteria=["email"],
    )


def contact(company: str | None = "Nordvik Logistics AS") -> SearchMatch:
    return match(CONTACT, "Contact", company, account_id=ACCOUNT)


def outcomes(search_plan: SearchPlan, **by_kind: Any) -> tuple[SearchOutcome, ...]:
    """Outcomes in plan order. A kind maps to a list of matches, or "failed"."""
    result = []
    for search in search_plan.searches:
        value = by_kind.get(search.kind, [])
        if value == "failed":
            result.append(SearchOutcome(kind=search.kind, failed=True))
        else:
            result.append(SearchOutcome(kind=search.kind, matches=tuple(value)))
    return tuple(result)


def assess(search_plan: SearchPlan | None = None, **by_kind: Any) -> DuplicateAssessment:
    search_plan = search_plan or plan()
    return assess_duplicates(search_plan, outcomes(search_plan, **by_kind))


def many(prefix: str, record_type: Any, count: int = SEARCH_LIMIT) -> list[SearchMatch]:
    return [match(f"{prefix}{n:015d}", record_type, f"Clean {n}") for n in range(count)]


# --- Planning ----------------------------------------------------------------------


def test_plan_searches_every_identifier_in_order() -> None:
    result = plan()

    assert result.searches == (
        PlannedSearch(kind="extracted_email", arguments={"email": EXTRACTED}),
        PlannedSearch(kind="sender_email", arguments={"email": SENDER}),
        PlannedSearch(kind="email_domain", arguments={"email_domain": "nordvik.example"}),
        PlannedSearch(kind="email_domain", arguments={"email_domain": "nordvik-logistics.example"}),
        PlannedSearch(kind="company", arguments={"company": COMPANY}),
    )
    assert result.skipped == ()


def test_sender_with_the_same_identity_is_not_searched_twice() -> None:
    result = plan(sender="ingrid.holm@NORDVIK.example")

    assert [s.kind for s in result.searches] == ["extracted_email", "email_domain", "company"]
    assert SkippedSearch(kind="sender_email", reason="same_as_extracted") in result.skipped
    assert SkippedSearch(kind="email_domain", reason="same_domain") in result.skipped


@pytest.mark.parametrize(
    "sender", ["", "not an address", "noreply@nordvik.example", "postmaster@x.no"]
)
def test_unusable_sender_is_skipped(sender: str) -> None:
    result = plan(sender=sender)

    assert "sender_email" not in [s.kind for s in result.searches]
    assert SkippedSearch(kind="sender_email", reason="sender_unusable") in result.skipped
    assert [s.arguments for s in result.searches if s.kind == "email_domain"] == [
        {"email_domain": "nordvik.example"}
    ]


@pytest.mark.parametrize(
    "address",
    ["kari-synthetic@gmail.com", "kari-synthetic@Proton.me", "kari-synthetic@online.no"],
)
def test_free_mail_domains_are_not_searched(address: str) -> None:
    result = plan(email=address, sender="")

    assert "email_domain" not in [s.kind for s in result.searches]
    assert SkippedSearch(kind="email_domain", reason="free_mail_domain") in result.skipped
    # The exact address is still searched; only the domain search is skipped.
    assert result.searches[0].kind == "extracted_email"


def test_internationalized_domain_is_searched_in_unicode_form() -> None:
    result = plan(email="kari@blåbær.no", sender="")

    assert PlannedSearch(kind="email_domain", arguments={"email_domain": "blåbær.no"}) in (
        result.searches
    )


def test_missing_company_is_a_visible_gap() -> None:
    result = plan(company=None)

    assert "company" not in [s.kind for s in result.searches]
    assert SkippedSearch(kind="company", reason="company_missing") in result.skipped


def test_one_letter_company_is_not_searched() -> None:
    result = plan(company="X")

    assert SkippedSearch(kind="company", reason="company_too_short") in result.skipped


def test_nothing_searchable() -> None:
    result = plan(email=None, company=None, sender="")

    assert result.searches == ()
    assert {s.reason for s in result.skipped} == {
        "no_valid_email",
        "sender_unusable",
        "company_missing",
    }


def test_every_planned_search_is_accepted_by_search_criteria() -> None:
    from leadops.crm.search import parse_search_criteria

    for search in plan().searches + plan(email="kari@blåbær.no").searches:
        parse_search_criteria(**search.arguments)


# --- The worked example --------------------------------------------------------------


def test_example_is_an_exact_match_on_the_sender_with_review_evidence() -> None:
    result = assess(
        sender_email=[contact()],
        email_domain=[match(LEAD_B, "Lead", "Nordvik Logistics")],
        company=[
            match(ACCOUNT, "Account", "Nordvik Logistics AS"),
            match(LEAD_B, "Lead", "Nordvik Logistics"),
            match(LEAD_C, "Lead", "Nordvik Logistics Trondheim"),
        ],
    )

    assert (result.status, result.reason) == ("exact_match", "unique_email_match")
    assert result.primary_record_id == CONTACT
    assert result.candidates == (
        Candidate(
            record_id=CONTACT,
            record_type="Contact",
            account_id=ACCOUNT,
            evidence=("email_sender",),
            company="equal",
        ),
        Candidate(
            record_id=LEAD_B,
            record_type="Lead",
            evidence=("email_domain", "company_equal"),
            company="equal",
        ),
        Candidate(
            record_id=ACCOUNT,
            record_type="Account",
            evidence=("company_equal", "account_of_email_match"),
            company="equal",
        ),
        Candidate(
            record_id=LEAD_C, record_type="Lead", evidence=("company_partial",), company="partial"
        ),
    )
    assert result.searched == ("extracted_email", "sender_email", "email_domain", "company")
    assert result.truncated == result.failed == ()


def test_exact_match_on_the_extracted_email() -> None:
    result = assess(extracted_email=[match(LEAD_B, "Lead", "Nordvik Logistics")])

    assert result.status == "exact_match"
    assert result.candidates[0].evidence == ("email_extracted",)


def test_exact_contact_keeps_a_separate_lead_found_only_by_company() -> None:
    result = assess(
        extracted_email=[contact()],
        company=[match(LEAD_B, "Lead", "Nordvik Logistics AS")],
    )

    assert (result.status, result.reason) == ("exact_match", "unique_email_match")
    assert result.primary_record_id == CONTACT
    assert result.candidates == (
        Candidate(
            record_id=CONTACT,
            record_type="Contact",
            account_id=ACCOUNT,
            evidence=("email_extracted",),
            company="equal",
        ),
        Candidate(
            record_id=LEAD_B, record_type="Lead", evidence=("company_equal",), company="equal"
        ),
    )


def test_same_record_found_by_both_emails_is_one_exact_match() -> None:
    result = assess(extracted_email=[contact()], sender_email=[contact()])

    assert result.status == "exact_match"
    assert result.candidates[0].evidence == ("email_extracted", "email_sender")


# --- Ambiguity and conflicts ---------------------------------------------------------


def test_lead_and_contact_with_the_same_email_are_ambiguous() -> None:
    result = assess(extracted_email=[match(LEAD_B, "Lead", "Nordvik Logistics"), contact()])

    assert (result.status, result.reason) == ("ambiguous", "multiple_email_matches")
    assert result.primary_record_id is None


def test_extracted_and_sender_emails_finding_different_records_are_ambiguous() -> None:
    result = assess(
        extracted_email=[match(LEAD_B, "Lead", "Nordvik Logistics")], sender_email=[contact()]
    )

    assert result.reason == "multiple_email_matches"


def test_unique_email_match_with_a_different_company_is_ambiguous() -> None:
    result = assess(sender_email=[contact("Bryggen Consulting")])

    assert (result.status, result.reason) == ("ambiguous", "email_match_company_conflict")
    assert result.candidates[0].company == "different"
    assert result.primary_record_id is None


@pytest.mark.parametrize("crm_company", ["Nordvik", "Nordvik Logistics Trondheim AS", None])
def test_partial_or_unknown_company_is_not_a_conflict(crm_company: str | None) -> None:
    result = assess(sender_email=[contact(crm_company)])

    assert result.status == "exact_match"


def test_unique_email_match_without_an_extracted_company_is_exact() -> None:
    search_plan = plan(company=None)
    result = assess(search_plan, sender_email=[contact()])

    assert result.status == "exact_match"
    assert result.candidates[0].company == "unknown"
    assert SkippedSearch(kind="company", reason="company_missing") in result.skipped


def test_email_domain_matches_beside_a_unique_email_match_stay_candidates() -> None:
    result = assess(
        sender_email=[contact()],
        email_domain=[contact(), match(LEAD_B, "Lead", "Someone Else AS")],
    )

    assert result.status == "exact_match"
    assert result.candidates[1].evidence == ("email_domain",)


# --- Truncation ----------------------------------------------------------------------


def test_truncated_email_search_is_ambiguous() -> None:
    result = assess(extracted_email=many("00Q", "Lead"))

    assert (result.status, result.reason) == ("ambiguous", "email_search_truncated")
    assert result.truncated == ("extracted_email",)


@pytest.mark.parametrize("kind", ["company", "email_domain"])
def test_truncated_company_or_domain_search_is_incomplete(kind: str) -> None:
    result = assess(**{kind: many("001", "Account")})

    assert (result.status, result.reason) == ("incomplete_search", "search_truncated")
    assert result.truncated == (kind,)


def test_truncated_search_with_an_equal_company_is_still_incomplete() -> None:
    result = assess(company=[match(LEAD_B, "Lead", COMPANY), *many("001", "Account")])

    assert result.status == "incomplete_search"
    assert any(c.record_id == LEAD_B and "company_equal" in c.evidence for c in result.candidates)


def test_truncation_is_counted_per_record_type() -> None:
    nine_each = many("00Q", "Lead", SEARCH_LIMIT - 1) + many("001", "Account", SEARCH_LIMIT - 1)
    result = assess(company=nine_each)

    assert result.truncated == ()
    assert result.status == "no_match"


def test_unique_email_match_stands_when_the_company_search_is_truncated() -> None:
    result = assess(sender_email=[contact()], company=many("001", "Account"))

    assert result.status == "exact_match"
    assert result.truncated == ("company",)


# --- Failures ------------------------------------------------------------------------


def test_failed_search_is_lookup_failed_never_no_match() -> None:
    result = assess(company="failed")

    assert (result.status, result.reason) == ("lookup_failed", "search_failed")
    assert result.failed == ("company",)


def test_failure_takes_precedence_and_keeps_the_other_results() -> None:
    result = assess(sender_email=[contact()], extracted_email="failed")

    assert result.status == "lookup_failed"
    assert result.primary_record_id is None
    assert [c.record_id for c in result.candidates] == [CONTACT]


def test_outcomes_must_match_the_plan() -> None:
    search_plan = plan()

    with pytest.raises(ValueError, match="one to one"):
        assess_duplicates(search_plan, outcomes(search_plan)[1:])


def test_failed_outcome_cannot_have_matches() -> None:
    with pytest.raises(ValidationError):
        SearchOutcome(kind="company", failed=True, matches=(contact(),))


# --- Possible, no match, nothing searchable --------------------------------------------


def test_domain_match_alone_is_possible() -> None:
    result = assess(email_domain=[match(LEAD_B, "Lead", "Someone Else AS")])

    assert (result.status, result.reason) == ("possible_match", "domain_or_company_match")


def test_equal_company_alone_is_possible() -> None:
    result = assess(company=[match(ACCOUNT, "Account", "NORDVIK-LOGISTICS, AS")])

    assert result.status == "possible_match"
    assert result.candidates[0].evidence == ("company_equal",)


def test_partial_company_matches_alone_are_no_match_but_stay_visible() -> None:
    result = assess(company=[match(LEAD_C, "Lead", "Nordvik Logistics Trondheim")])

    assert (result.status, result.reason) == ("no_match", "only_partial_company_matches")
    assert result.candidates[0].evidence == ("company_partial",)


def test_nothing_found_lists_the_gaps() -> None:
    search_plan = plan(company=None)
    result = assess(search_plan)

    assert (result.status, result.reason) == ("no_match", "nothing_found")
    assert result.candidates == ()
    assert SkippedSearch(kind="company", reason="company_missing") in result.skipped


def test_nothing_searchable_is_incomplete_not_no_match() -> None:
    search_plan = plan(email=None, company=None, sender="")
    result = assess(search_plan)

    assert (result.status, result.reason) == ("incomplete_search", "nothing_searchable")


def test_assessment_holds_no_email_or_company_text() -> None:
    result = assess(
        sender_email=[contact()], company=[match(LEAD_C, "Lead", "Nordvik Logistics Trondheim")]
    )
    dumped = result.model_dump_json()

    for text in (EXTRACTED, SENDER, "nordvik", "Nordvik", "Trondheim"):
        assert text not in dumped


# --- Company normalization -----------------------------------------------------------


@pytest.mark.parametrize(
    ("name", "key"),
    [
        ("Nordvik Logistics AS", "nordvik logistics"),
        ("Nordvik Logistics A/S", "nordvik logistics a s"),
        ("Bryggen Consulting Ltd.", "bryggen consulting"),
        ("Acme Holding Co. Ltd", "acme holding"),
        ("AS", "as"),
        ("100% Clean", "100 clean"),
        ("  ", ""),
        (None, ""),
    ],
)
def test_company_key(name: str | None, key: str) -> None:
    assert company_key(name) == key


@pytest.mark.parametrize(
    ("extracted", "crm", "comparison"),
    [
        ("Nordvik Logistics", "NORDVIK LOGISTICS AS", "equal"),
        ("Fjordline Dental", "Fjordline Dental AS", "equal"),
        ("Fjordline", "Fjordline Dental", "partial"),
        ("Fjordline Dental Bergen", "Fjordline Dental", "partial"),
        ("100% Clean", "100X Clean", "different"),
        ("100% Clean", "100% Clean", "equal"),
        ("Nordvik", "Nordvikveien Bil", "different"),
        (None, "Nordvik", "unknown"),
        ("Nordvik", None, "unknown"),
    ],
)
def test_compare_companies(extracted: str | None, crm: str | None, comparison: str) -> None:
    assert compare_companies(extracted, crm) == comparison


# --- Record consistency --------------------------------------------------------------


def test_every_reason_maps_to_a_status() -> None:
    from typing import get_args

    assert set(STATUS_FOR_REASON) == set(get_args(DuplicateReason))


def exact() -> dict[str, Any]:
    return assess(sender_email=[contact()]).model_dump()


@pytest.mark.parametrize(
    "changes",
    [
        {"reason": "nothing_found"},
        {"primary_record_id": None},
        {"primary_record_id": LEAD_B},
        {"status": "no_match", "reason": "nothing_found"},
        {"failed": ("company",)},
        {"status": "ambiguous", "reason": "multiple_email_matches", "primary_record_id": None},
        {"searched": ()},
    ],
)
def test_inconsistent_assessments_are_rejected(changes: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        DuplicateAssessment.model_validate({**exact(), **changes})


def test_truncated_no_match_is_rejected() -> None:
    data = assess(company=[match(LEAD_C, "Lead", "Nordvik Logistics Trondheim")]).model_dump()

    with pytest.raises(ValidationError, match="truncated"):
        DuplicateAssessment.model_validate({**data, "truncated": ("company",)})


def test_exact_match_with_a_company_conflict_is_rejected() -> None:
    data = exact()
    data["candidates"][0]["company"] = "different"

    with pytest.raises(ValidationError, match="exact_match"):
        DuplicateAssessment.model_validate(data)


def test_duplicate_candidates_are_rejected() -> None:
    data = exact()
    data["candidates"] = [data["candidates"][0], data["candidates"][0]]

    with pytest.raises(ValidationError, match="more than once"):
        DuplicateAssessment.model_validate(data)


def test_possible_match_without_strong_evidence_is_rejected() -> None:
    data = assess(company=[match(LEAD_C, "Lead", "Nordvik Logistics Trondheim")]).model_dump()

    with pytest.raises(ValidationError, match="possible_match"):
        DuplicateAssessment.model_validate(
            {**data, "status": "possible_match", "reason": "domain_or_company_match"}
        )


def test_consistent_assessment_round_trips() -> None:
    result = assess(sender_email=[contact()])

    assert DuplicateAssessment.model_validate(result.model_dump()) == result


# --- Lookup through the MCP session --------------------------------------------------


class FakeSession:
    def __init__(self, responses: dict[str, Any]) -> None:
        self.responses = responses
        self.calls: list[dict[str, object]] = []

    async def call_tool(self, name: str, arguments: dict[str, object]) -> CallToolResult:
        assert name == "search_crm"
        self.calls.append(arguments)
        response = self.responses.get(next(iter(arguments.values())), [])
        if isinstance(response, Exception):
            raise response
        if isinstance(response, CallToolResult):
            return response
        content = [m.model_dump(mode="json") for m in response]
        return CallToolResult(content=[], structuredContent={"result": content})


def run_lookup(session: FakeSession, search_plan: SearchPlan) -> tuple[SearchOutcome, ...]:
    return anyio.run(lookup_duplicates, session, search_plan)


def test_lookup_calls_search_crm_once_per_planned_search() -> None:
    search_plan = plan()
    session = FakeSession({SENDER: [contact()]})

    results = run_lookup(session, search_plan)

    assert session.calls == [search.arguments for search in search_plan.searches]
    assert [r.kind for r in results] == [s.kind for s in search_plan.searches]
    assert results[1].matches == (contact(),)
    assert assess_duplicates(search_plan, results).status == "exact_match"


def tool_error() -> CallToolResult:
    return CallToolResult(content=[TextContent(type="text", text="CRM error")], isError=True)


@pytest.mark.parametrize(
    "response",
    [
        tool_error(),
        McpError(ErrorData(code=-1, message="closed")),
        CallToolResult(content=[], structuredContent={"result": [{"record_id": "x"}]}),
        CallToolResult(content=[], structuredContent=None),
    ],
)
def test_lookup_marks_failed_searches_and_continues(response: Any) -> None:
    search_plan = plan()
    session = FakeSession({SENDER: response, COMPANY: [contact()]})

    results = run_lookup(session, search_plan)

    assert len(session.calls) == len(search_plan.searches)
    assert results[1].failed is True
    assert results[-1].matches == (contact(),)
    assert assess_duplicates(search_plan, results).status == "lookup_failed"
