import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from leadops.business_profile import load_business_profile
from leadops.drafting import Draft, DraftOutcome, DraftRequest, plan_draft
from leadops.qualification import message_signals, qualify

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def smoke(monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.syspath_prepend(str(ROOT / "scripts"))
    path = ROOT / "scripts" / "smoke_drafting.py"
    spec = importlib.util.spec_from_file_location("smoke_drafting", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def planned(smoke: Any, fields: dict[str, Any]) -> Any:
    profile = load_business_profile(ROOT / "config" / "business_profile.yaml")
    extraction = smoke.synthetic_extraction(fields)
    qualification = qualify(extraction, message_signals(smoke.synthetic_email()), profile)
    return plan_draft(extraction, qualification, profile)


def test_exits_before_any_call_unless_live_is_confirmed(
    smoke: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("LEADOPS_LIVE", raising=False)

    assert smoke.main([]) == 2


def test_cases_plan_the_expected_draft_kinds_with_the_shipped_profile(smoke: Any) -> None:
    for name, fields, expected_kind in smoke.CASES:
        request = planned(smoke, fields)
        assert isinstance(request, DraftRequest), name
        assert request.kind == (expected_kind or "reply"), name


def test_cases_use_synthetic_addresses_only(smoke: Any) -> None:
    assert smoke.SENDER.endswith("@synthetic-example.no")
    assert all("email" not in fields for _, fields, _ in smoke.CASES)


def ok_outcome(request: DraftRequest) -> DraftOutcome:
    return DraftOutcome(
        status="ok",
        kind=request.kind,
        required_topics=request.required_topics,
        draft=Draft(body="SECRET-LOOKING DRAFT TEXT"),
    )


def test_check_and_summary(smoke: Any) -> None:
    request = planned(smoke, smoke.BASE)
    blocked = DraftOutcome(
        status="blocked",
        block_reason="policy_violation",
        kind="reply",
        violations=("currency_or_percent",),
    )

    assert smoke.check("reply", request, ok_outcome(request)) is None
    assert smoke.check("clarification", request, ok_outcome(request)) == (
        "planned reply, expected clarification"
    )
    assert smoke.check("reply", request, blocked) == (
        "blocked: policy_violation (currency_or_percent)"
    )
    assert smoke.check(None, request, blocked) is None

    hidden = "\n".join(smoke.summarize(request, ok_outcome(request), show=False))
    shown = "\n".join(smoke.summarize(request, ok_outcome(request), show=True))
    assert "SECRET-LOOKING" not in hidden
    assert "SECRET-LOOKING" in shown


def test_show_prints_every_line_and_word_unchanged(smoke: Any) -> None:
    request = planned(smoke, smoke.BASE)
    body = "Hi Kari,\n\nWe want to make sure it\nfits the service you need next week and more."
    outcome = DraftOutcome(status="ok", kind="reply", draft=Draft(body=body))

    shown = [line for line in smoke.summarize(request, outcome, show=True) if "| " in line]

    assert [line.split("| ", 1)[1] for line in shown] == body.splitlines()
    rendered = " ".join(line.split("| ", 1)[1] for line in shown)
    for joined in ("sureit", "serviceyou", "theservice", "weekand"):
        assert joined not in rendered


def test_raw_lines_escape_invisible_characters(smoke: Any) -> None:
    soft_hyphen, zero_width_space = chr(0xAD), chr(0x200B)
    body = f"make sure{soft_hyphen}it, the{zero_width_space}service"
    text = json.dumps({"body": body, "questions": []}, ensure_ascii=False)

    line = reassemble(smoke.raw_lines([text]))

    assert line.isascii()
    assert "u00ad" in line and "u200b" in line
    assert soft_hyphen not in line and zero_width_space not in line


def test_recording_model_keeps_every_raw_reply(smoke: Any) -> None:
    class Inner:
        def complete(self, request: Any, *, larger_output: bool = False) -> Any:
            return SimpleNamespace(text=f"reply larger={larger_output}")

    model = smoke.RecordingModel(Inner())
    model.complete(None)
    model.complete(None, larger_output=True)

    assert model.texts == ["reply larger=False", "reply larger=True"]


def test_one_case_can_be_selected(smoke: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("LEADOPS_LIVE", raising=False)

    assert smoke.main(["--case", "qualified_reply", "--show", "--raw"]) == 2
    with pytest.raises(SystemExit):
        smoke.main(["--case", "no_such_case"])


def reassemble(lines: list[str]) -> str:
    """The escaped reply, joined back from the parts between ": " and the final "|"."""
    return "".join(line.split(": ", 1)[1][:-1] for line in lines)


BACKSLASH = chr(92)


@pytest.mark.parametrize(
    ("middle", "decoded"),
    [
        (" ", " "),  # a plain space: shown as a space in both views
        (BACKSLASH + "u0020", " "),  # JSON escape: raw shows the escape, the draft a space
        (BACKSLASH + "n", "\n"),  # JSON escape: the draft has a line break here
        ("", ""),  # nothing: decoding never adds a space
    ],
)
def test_raw_view_and_displayed_body_come_from_the_same_reply(
    smoke: Any, middle: str, decoded: str
) -> None:
    text = '{"body": "regular office' + middle + 'cleaning", "questions": []}'
    raw = reassemble(smoke.raw_lines([text]))

    assert json.loads(raw) == text
    assert json.loads(text)["body"] == "regular office" + decoded + "cleaning"
    request = planned(smoke, smoke.BASE)
    body = json.loads(text)["body"]
    outcome = DraftOutcome(status="ok", kind="reply", draft=Draft(body=body))
    shown = [
        line.split("| ", 1)[1] for line in smoke.summarize(request, outcome, True) if "| " in line
    ]
    assert "\n".join(shown) == body


def test_raw_lines_are_short_and_keep_a_space_at_a_cut(smoke: Any) -> None:
    body = "x" * 50 + " office cleaning " + "y" * 200
    text = json.dumps({"body": body, "questions": []})
    lines = smoke.raw_lines([text])

    assert len(lines) > 1
    assert all(line.endswith("|") for line in lines)
    assert all(len(line.split(": ", 1)[1]) <= smoke.RAW_CHUNK + 1 for line in lines)
    assert reassemble(lines) == json.dumps(text)
    assert "office cleaning" in reassemble(lines)
    # A cut placed exactly after "office " keeps the space before the end marker.
    cut = json.dumps(text).index("office ") + len("office ")
    smoke.RAW_CHUNK, original = cut, smoke.RAW_CHUNK
    try:
        first = smoke.raw_lines([text])[0]
    finally:
        smoke.RAW_CHUNK = original
    assert first.endswith("office |")
