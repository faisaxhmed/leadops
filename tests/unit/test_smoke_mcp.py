import importlib.util
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import pytest

ROOT = Path(__file__).resolve().parents[2]
PERCENT_ID = "00Q000000000001AAA"
CONTROL_ID = "00Q000000000002AAA"
SEEDED = {"100% Clean": PERCENT_ID, "100X Clean": CONTROL_ID}


@pytest.fixture
def smoke_mcp(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location("smoke_mcp", ROOT / "scripts" / "smoke_mcp.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


COMPANIES = {PERCENT_ID: "100% Clean", CONTROL_ID: "100X Clean"}


class FakeSession:
    """Returns the given record IDs as search matches, with their company names."""

    def __init__(self, found_ids: list[str], companies: dict[str, str] = COMPANIES) -> None:
        self.found_ids = found_ids
        self.companies = companies
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> SimpleNamespace:
        self.calls.append((name, arguments))
        matches = [
            {"record_id": record_id, "company_name": self.companies.get(record_id)}
            for record_id in self.found_ids
        ]
        return SimpleNamespace(isError=False, structuredContent={"result": matches}, content=[])


def check(smoke_mcp: Any, session: FakeSession, seeded: dict[str, str]) -> bool:
    return anyio.run(smoke_mcp._check_literal_percent, session, seeded)


def test_literal_percent_passes_when_only_the_exact_company_is_found(smoke_mcp) -> None:
    session = FakeSession([PERCENT_ID])

    assert check(smoke_mcp, session, SEEDED) is True
    assert session.calls == [("search_crm", {"company": "100% Clean"})]


@pytest.mark.parametrize(
    "found", [[PERCENT_ID, CONTROL_ID], [CONTROL_ID], []], ids=["wildcard", "only-control", "none"]
)
def test_literal_percent_fails_when_the_control_matches_or_the_record_is_missed(
    smoke_mcp, found: list[str]
) -> None:
    assert check(smoke_mcp, FakeSession(found), SEEDED) is False


OTHER_ID = "00Q000000000009AAA"


def test_literal_percent_fails_when_an_unrelated_company_is_returned(smoke_mcp, capsys) -> None:
    session = FakeSession([PERCENT_ID, OTHER_ID], {**COMPANIES, OTHER_ID: "Fjordline Dental"})

    assert check(smoke_mcp, session, SEEDED) is False
    assert "unrelated: ['Fjordline Dental']" in capsys.readouterr().out


def test_literal_percent_fails_when_a_match_has_no_company_name(smoke_mcp) -> None:
    session = FakeSession([PERCENT_ID, OTHER_ID], {**COMPANIES, OTHER_ID: None})

    assert check(smoke_mcp, session, SEEDED) is False


def test_literal_percent_accepts_other_companies_containing_the_text(smoke_mcp) -> None:
    companies = {**COMPANIES, OTHER_ID: "Nordic 100% CLEAN Services"}

    assert check(smoke_mcp, FakeSession([PERCENT_ID, OTHER_ID], companies), SEEDED) is True


def test_crm_check_has_no_skip_for_an_unavailable_search(smoke_mcp) -> None:
    assert not hasattr(smoke_mcp, "_search_implemented")


@pytest.mark.parametrize("missing", ["100% Clean", "100X Clean"])
def test_literal_percent_fails_without_both_seeded_leads(smoke_mcp, missing: str) -> None:
    seeded = {name: record_id for name, record_id in SEEDED.items() if name != missing}
    session = FakeSession([PERCENT_ID])

    assert check(smoke_mcp, session, seeded) is False
    assert session.calls == []


def test_unique_seeded_records_pass_and_keep_their_ids(smoke_mcp) -> None:
    passed, seeded = smoke_mcp._unique_seeded(
        {"100% Clean": [PERCENT_ID], "100X Clean": [CONTROL_ID]}
    )

    assert passed is True
    assert seeded == SEEDED


def test_duplicated_seeded_record_fails_and_is_not_used(smoke_mcp, capsys) -> None:
    passed, seeded = smoke_mcp._unique_seeded(
        {"100% Clean": [PERCENT_ID, "00Q000000000003AAA"], "100X Clean": [CONTROL_ID]}
    )

    assert passed is False
    assert seeded == {"100X Clean": CONTROL_ID}
    output = capsys.readouterr().out
    assert "FAIL  each seeded record exists exactly once; duplicated: ['100% Clean']" in output
    assert "PASS  all 2 seeded records exist" in output


def test_missing_seeded_record_fails_separately_from_duplicates(smoke_mcp, capsys) -> None:
    passed, seeded = smoke_mcp._unique_seeded({"100% Clean": [], "100X Clean": [CONTROL_ID]})

    assert passed is False
    assert seeded == {"100X Clean": CONTROL_ID}
    output = capsys.readouterr().out
    assert "FAIL  all 2 seeded records exist; missing: ['100% Clean']" in output
    assert "PASS  each seeded record exists exactly once" in output
