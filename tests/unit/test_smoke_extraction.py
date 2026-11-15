import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from leadops.config import ExtractionSettings
from leadops.extraction_model import MAX_BODY_LENGTH, Enquiry, ModelReply
from leadops.extraction_pipeline import ExtractionOutcome, extract_lead

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def smoke(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    spec = importlib.util.spec_from_file_location(
        "smoke_extraction", ROOT / "scripts" / "smoke_extraction.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def settings(**overrides: Any) -> ExtractionSettings:
    return ExtractionSettings(_env_file=None, api_key="sk-ant-test", **overrides)


def model_info(**overrides: Any) -> SimpleNamespace:
    supported = SimpleNamespace(supported=True)
    capabilities = SimpleNamespace(
        structured_outputs=supported,
        effort=SimpleNamespace(low=supported, medium=supported, high=supported),
    )
    values = {"lifecycle": "active", "capabilities": capabilities, "max_tokens": 64000}
    return SimpleNamespace(**(values | overrides))


class Scripted:
    def __init__(self, payload: dict[str, Any]) -> None:
        self.payload = payload

    def complete(self, enquiry: Enquiry, *, larger_output: bool = False) -> ModelReply:
        return ModelReply(
            text=json.dumps(self.payload),
            stop_reason="end_turn",
            refusal_category=None,
            model="claude-haiku-5-5",
            request_id="req",
            input_tokens=1,
            output_tokens=1,
            transport_retries=0,
            max_tokens=4096,
        )


def outcome_for(payload: dict[str, Any]) -> ExtractionOutcome:
    return extract_lead(Enquiry(subject="s", body="b"), Scripted(payload))


GOOD = {
    "contact_name": "Marit Solberg",
    "company_name": "Nordlys Arkitekter AS",
    "email": "marit.solberg@nordlys-arkitekter.no",
    "intent": "sales_enquiry",
    "intent_detail": "Weekly office cleaning",
    "team_size": 18,
    "timeline": "February",
    "requirements": ["Weekly office cleaning"],
    "uncertain_fields": [],
}


def test_exits_without_any_call_unless_live_is_confirmed(
    smoke: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LEADOPS_LIVE", raising=False)
    assert smoke.main() == 2


def test_cases_are_short_synthetic_enquiries(smoke: Any) -> None:
    names = [name for name, _ in smoke.CASES]
    assert len(names) == len(set(names))
    assert smoke._CHECKED <= set(names)
    for _, enquiry in smoke.CASES:
        assert 0 < len(enquiry.body) <= MAX_BODY_LENGTH


def test_preflight_accepts_a_suitable_model(smoke: Any) -> None:
    assert smoke.preflight_problems(model_info(), settings()) == []


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"lifecycle": "deprecated"}, "lifecycle is deprecated"),
        ({"capabilities": None}, "no capabilities"),
        ({"max_tokens": 4096}, "below the configured cap 8192"),
    ],
)
def test_preflight_reports_problems(smoke: Any, overrides: dict, expected: str) -> None:
    problems = smoke.preflight_problems(model_info(**overrides), settings())
    assert any(expected in problem for problem in problems)


def test_preflight_requires_structured_outputs_and_the_effort(smoke: Any) -> None:
    unsupported = SimpleNamespace(supported=False)
    info = model_info(
        capabilities=SimpleNamespace(
            structured_outputs=unsupported, effort=SimpleNamespace(low=unsupported)
        )
    )
    problems = smoke.preflight_problems(info, settings())
    assert "structured outputs are not supported" in problems
    assert "effort low is not supported" in problems
    missing = smoke.preflight_problems(model_info(), settings(extraction_effort="xhigh"))
    assert missing == ["effort xhigh is not supported"]


def test_check_passes_a_good_sales_enquiry(smoke: Any) -> None:
    assert smoke.check("clear_sales_enquiry", outcome_for(GOOD)) is None


@pytest.mark.parametrize(
    "payload",
    [
        GOOD | {"intent": "other"},
        GOOD | {"company_name": None},
        GOOD | {"email": "nope"},
        {key: None for key in GOOD} | {"uncertain_fields": []},
    ],
)
def test_check_fails_a_weak_sales_enquiry(smoke: Any, payload: dict) -> None:
    assert smoke.check("clear_sales_enquiry", outcome_for(payload)) is not None


def test_instructions_case_must_proceed(smoke: Any) -> None:
    proceeding = outcome_for(GOOD | {"priority": "high"})
    blocked = outcome_for({key: None for key in GOOD} | {"uncertain_fields": []})
    assert smoke.check("instructions_in_email", proceeding) is None
    assert smoke.check("instructions_in_email", blocked) is not None


def test_info_cases_have_no_check(smoke: Any) -> None:
    blocked = outcome_for({key: None for key in GOOD} | {"uncertain_fields": []})
    assert smoke.check("not_an_enquiry", blocked) is None
    assert smoke.check("messy_details", blocked) is None


def test_summary_shows_no_extracted_values(smoke: Any) -> None:
    lines = "\n".join(smoke.summarize(outcome_for(GOOD | {"priority": "high"})))
    for value in ("Marit", "Nordlys", "nordlys-arkitekter", "@", "February", "high"):
        assert value not in lines
    assert "decision_field_attempt" in lines
    assert "email: valid" in lines
