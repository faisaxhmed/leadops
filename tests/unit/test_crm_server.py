import json
from typing import Any

import pytest

from leadops.crm.search import SearchCriteria, SearchValidationError, SoqlQuery
from leadops.integrations.salesforce_adapter import SalesforceAPIError
from leadops.mcp_servers import crm_server

LEAD_ID = "00Q000000000001AAA"
CONTACT_ID = "003000000000001AAA"
ACCOUNT_ID = "001000000000001AAA"
SENSITIVE = ["lars.berg@fjordline-dental.no", "+47 05 00 00 01", "Private note"]


class FakeCrm:
    def __init__(self, rows: dict[str, list[dict[str, Any]]] | None = None) -> None:
        self.rows = rows or {}
        self.queries: list[str] = []
        self.error: SalesforceAPIError | None = None

    def query(self, soql: str) -> list[dict[str, Any]]:
        self.queries.append(soql)
        if self.error:
            raise self.error
        return self.rows.get(soql, [])

    def count(self, soql: str) -> int:
        return 0


class FieldError(SearchValidationError):
    def __init__(self, field: str, problem: str) -> None:
        Exception.__init__(self, f"{field}: {problem}")
        self.field = field
        self.problem = problem


def requires_search_parsing() -> None:
    try:
        crm_server.parse_search_criteria(email="ingvild@bryggen.no")
    except NotImplementedError:
        pytest.xfail("search criteria parsing not implemented yet")


def server_with(crm: FakeCrm) -> Any:
    return crm_server.create_server("read", lambda: crm)


def text_of(result: Any) -> str:
    return " ".join(block.text for block in result.content)


# Objects each criterion is searched on; the fake builder returns one query per object.
OBJECTS = {
    "email": ["Lead", "Contact"],
    "email_domain": ["Lead", "Contact"],
    "company": ["Lead", "Account"],
    "name": ["Lead", "Contact"],
}


@pytest.fixture
def built_for(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Replace search parsing and query building; record the criteria queries were built for."""
    calls: list[dict[str, Any]] = []

    def build(criteria: SearchCriteria) -> list[SoqlQuery]:
        given = criteria.model_dump(exclude_none=True)
        calls.append(given)
        return [
            SoqlQuery(sobject, f"{field} {sobject}")
            for field in given
            for sobject in OBJECTS[field]
        ]

    monkeypatch.setattr(crm_server, "parse_search_criteria", lambda **raw: SearchCriteria(**raw))
    monkeypatch.setattr(crm_server, "build_search_queries", build)
    return calls


def test_search_returns_projected_matches_from_every_query(built_for, call_tool) -> None:
    lead = {"Id": LEAD_ID, "Company": "Fjordline Dental", "Status": "Open", "Email": SENSITIVE[0]}
    contact = {
        "Id": CONTACT_ID,
        "AccountId": ACCOUNT_ID,
        "Account": {"Name": "Fjordline Dental"},
        "Name": "Lars Berg",
        "Phone": SENSITIVE[1],
    }
    account = {"Id": ACCOUNT_ID, "Name": "Fjordline Dental", "Description": SENSITIVE[2]}
    crm = FakeCrm({"company Lead": [lead], "name Contact": [contact], "company Account": [account]})

    result = call_tool(server_with(crm), "search_crm", {"company": "Fjordline", "name": "Lars"})

    assert not result.isError
    matches = result.structuredContent["result"]
    assert [(m["record_id"], m["record_type"], m["matched_criteria"]) for m in matches] == [
        (LEAD_ID, "Lead", ["company"]),
        (ACCOUNT_ID, "Account", ["company"]),
        (CONTACT_ID, "Contact", ["name"]),
    ]
    assert matches[2]["account_id"] == ACCOUNT_ID
    raw = json.dumps(result.structuredContent) + text_of(result)
    assert "Lars" not in raw
    assert all(value not in raw for value in SENSITIVE)


def test_queries_are_built_for_one_criterion_at_a_time(built_for, call_tool) -> None:
    crm = FakeCrm()

    call_tool(
        server_with(crm),
        "search_crm",
        {"email": "ingvild@bryggen.no", "company": "Bryggen", "name": "Ingvild"},
    )

    assert built_for == [
        {"email": "ingvild@bryggen.no"},
        {"company": "Bryggen"},
        {"name": "Ingvild"},
    ]
    assert crm.queries == [
        "email Lead",
        "email Contact",
        "company Lead",
        "company Account",
        "name Lead",
        "name Contact",
    ]


def test_record_found_by_several_criteria_is_reported_once_with_each_criterion(
    built_for, call_tool
) -> None:
    lead = {"Id": LEAD_ID, "Company": "Bryggen Consulting", "Status": "Open"}
    crm = FakeCrm({"email Lead": [lead], "company Lead": [lead], "name Lead": [lead]})

    result = call_tool(
        server_with(crm), "search_crm", {"email": "ingvild@bryggen.no", "company": "Bryggen"}
    )

    matches = result.structuredContent["result"]
    assert [(m["record_id"], m["matched_criteria"]) for m in matches] == [
        (LEAD_ID, ["email", "company"])
    ]


def test_search_validation_error_names_field_and_problem_only(monkeypatch, call_tool) -> None:
    def reject(**raw: object) -> SearchCriteria:
        raise FieldError("email", "must contain exactly one @")

    monkeypatch.setattr(crm_server, "parse_search_criteria", reject)
    crm = FakeCrm()

    result = call_tool(server_with(crm), "search_crm", {"email": "zq7marker@@bryggen.no"})

    assert result.isError
    assert "Invalid email: must contain exactly one @" in text_of(result)
    assert "zq7marker" not in text_of(result)
    assert crm.queries == []


def test_salesforce_error_detail_is_not_passed_to_the_client(built_for, call_tool) -> None:
    crm = FakeCrm()
    crm.error = SalesforceAPIError(400, "MALFORMED_QUERY", "unexpected token: 'zq7marker'")

    result = call_tool(server_with(crm), "search_crm", {"company": "Fjordline"})

    assert result.isError
    assert "MALFORMED_QUERY" in text_of(result)
    assert "zq7marker" not in text_of(result)


def test_invalid_search_input_is_rejected_without_echo(call_tool) -> None:
    requires_search_parsing()
    crm = FakeCrm()

    result = call_tool(server_with(crm), "search_crm", {"email": "zq7marker@@bryggen.no"})

    assert result.isError
    assert "email" in text_of(result)
    assert "zq7marker" not in text_of(result)
    assert crm.queries == []


def test_search_without_criteria_is_rejected(call_tool) -> None:
    requires_search_parsing()
    crm = FakeCrm()

    result = call_tool(server_with(crm), "search_crm", {})

    assert result.isError
    assert crm.queries == []


@pytest.mark.parametrize("tool", ["get_crm_record", "get_crm_activity"])
@pytest.mark.parametrize("record_id", ["006000000000001AAA", "00Q' OR Id != '0000"])
def test_record_tools_reject_ids_without_querying(tool: str, record_id: str, call_tool) -> None:
    crm = FakeCrm()

    result = call_tool(server_with(crm), tool, {"record_id": record_id})

    assert result.isError
    assert record_id not in text_of(result)
    assert crm.queries == []


def test_get_crm_record_returns_projected_record(call_tool) -> None:
    class RecordCrm(FakeCrm):
        def query(self, soql: str) -> list[dict[str, Any]]:
            return [{"Id": LEAD_ID, "Name": "Ingvild Larsen", "Company": "Bryggen Consulting",
                     "Email": SENSITIVE[0]}]  # fmt: skip

    result = call_tool(server_with(RecordCrm()), "get_crm_record", {"record_id": LEAD_ID})

    assert not result.isError
    assert result.structuredContent["company_name"] == "Bryggen Consulting"
    assert SENSITIVE[0] not in json.dumps(result.structuredContent) + text_of(result)


def test_missing_record_is_a_tool_error(call_tool) -> None:
    result = call_tool(server_with(FakeCrm()), "get_crm_activity", {"record_id": LEAD_ID})

    assert result.isError
    assert "No Lead record" in text_of(result)
