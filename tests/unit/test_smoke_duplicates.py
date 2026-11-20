import importlib.util
from pathlib import Path
from typing import Any

import anyio
import pytest
from mcp.types import CallToolResult

from leadops.crm.projection import SearchMatch

ROOT = Path(__file__).resolve().parents[2]
ACCOUNT = "001000000000001AAA"
LEAD = "00Q000000000001AAA"


@pytest.fixture
def smoke(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    path = ROOT / "scripts" / "smoke_duplicates.py"
    spec = importlib.util.spec_from_file_location("smoke_duplicates", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def found(record_id: str, record_type: Any, company: str) -> SearchMatch:
    return SearchMatch(
        record_id=record_id,
        record_type=record_type,
        account_id=None,
        company_name=company,
        status=None,
        last_activity_date=None,
        matched_criteria=["company"],
    )


# What the seeded org should return for each company search.
SEEDED_RESULTS = {
    "Fjordline Dental": [found(ACCOUNT, "Account", "Fjordline Dental")],
    "Fjordline": [found(ACCOUNT, "Account", "Fjordline Dental")],
    "Bryggen Consulting": [found(LEAD, "Lead", "Bryggen Consulting")],
    "100% Clean": [found(LEAD, "Lead", "100% Clean")],
}


class FakeSession:
    def __init__(self, results: dict[str, list[SearchMatch]]) -> None:
        self.results = results
        self.calls: list[tuple[str, dict[str, object]]] = []

    async def call_tool(self, name: str, arguments: dict[str, object]) -> CallToolResult:
        self.calls.append((name, arguments))
        matches = self.results.get(str(next(iter(arguments.values()))), [])
        content = [match.model_dump(mode="json") for match in matches]
        return CallToolResult(content=[], structuredContent={"result": content})


def run_cases(smoke: Any, session: FakeSession) -> list[bool]:
    async def all_cases() -> list[bool]:
        return [await smoke.run_case(session, case) for case in smoke.CASES]

    return anyio.run(all_cases)


def test_every_case_passes_on_the_expected_seeded_results(smoke: Any) -> None:
    session = FakeSession(SEEDED_RESULTS)

    assert run_cases(smoke, session) == [True] * len(smoke.CASES)
    assert {name for name, _ in session.calls} == {"search_crm"}


def test_wildcard_control_in_the_results_fails_the_percent_case(smoke: Any) -> None:
    results = dict(SEEDED_RESULTS)
    results["100% Clean"] = [
        *results["100% Clean"],
        found("00Q000000000002AAA", "Lead", "100X Clean"),
    ]

    outcomes = run_cases(smoke, FakeSession(results))

    labels = [case.label for case in smoke.CASES]
    assert outcomes[labels.index(next(label for label in labels if "literal %" in label))] is False


def test_missing_seeded_record_fails_its_case(smoke: Any) -> None:
    results = {**SEEDED_RESULTS, "Bryggen Consulting": []}

    outcomes = run_cases(smoke, FakeSession(results))

    assert outcomes.count(False) == 1


def test_output_holds_no_email_address(smoke: Any, capsys: pytest.CaptureFixture[str]) -> None:
    run_cases(smoke, FakeSession(SEEDED_RESULTS))

    assert "@" not in capsys.readouterr().out


def test_without_opt_in_it_exits_before_connecting(
    smoke: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LEADOPS_LIVE", raising=False)

    assert smoke.main([]) == 2
