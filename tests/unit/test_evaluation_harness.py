"""The evaluation harness offline: simulated CRM, runner, generated blocked cases,
controls, aggregation and the command line. No model, Gmail or Salesforce call."""

import json
from pathlib import Path
from typing import Any

import anyio
import pytest

from leadops.business_profile import load_business_profile
from leadops.evaluation import __main__ as cli
from leadops.evaluation.blocked import expected_recommendations, generated_cases
from leadops.evaluation.controls import run_controls
from leadops.evaluation.dataset import CrmRecord, SimulatedCrm, load_split
from leadops.evaluation.models import GoldExtractionModel, TemplateDraftingModel, gold_payload
from leadops.evaluation.report import (
    build_results,
    compare_results,
    estimated_cost,
    manual_review,
    render_case_review,
    render_comparison,
    render_markdown,
)
from leadops.evaluation.runner import (
    CaseRun,
    EvaluationCase,
    as_evaluation_cases,
    open_approval_store,
    run_cases,
    score_case,
)
from leadops.evaluation.simulated_crm import SimulatedCrmSession
from leadops.extraction import LeadDetails
from leadops.extraction_model import ModelReply

ROOT = Path(__file__).resolve().parents[2]
PROFILE = load_business_profile(ROOT / "config" / "business_profile.yaml")
DEV = {
    case.id: case
    for case in as_evaluation_cases(
        load_split("development", ROOT / "evaluation" / "dataset").cases, "development"
    )
}


def gold(case: EvaluationCase) -> tuple[Any, Any]:
    return GoldExtractionModel(case), TemplateDraftingModel()  # type: ignore[arg-type]


def run(cases: list[EvaluationCase], models: Any = gold, approvals: Any = None) -> list[CaseRun]:
    async def go() -> list[CaseRun]:
        return await run_cases(
            cases, models=models, profile=PROFILE, mode="gold", approvals=approvals
        )

    return anyio.run(go)


# --- Simulated CRM -------------------------------------------------------------------

ACCOUNT = CrmRecord(record_id="001EVT000000001AAA", record_type="Account", company="Bryggen AS")
CONTACT = CrmRecord(
    record_id="003EVT000000002AAA",
    record_type="Contact",
    name="Ola Nordmann",
    email="Ola@Bryggen.no",
    account_id=ACCOUNT.record_id,
)
LEAD = CrmRecord(
    record_id="00QEVT000000003AAA",
    record_type="Lead",
    name="Ola Nordmann",
    company="Bryggen Consulting",
    email="ola@bryggen.no",
)
OTHER = CrmRecord(
    record_id="00QEVT000000004AAA",
    record_type="Lead",
    company="Not Bryggen",
    email="kari@notbryggen.no",
)


def search(session: SimulatedCrmSession, **arguments: object) -> Any:
    return anyio.run(session.call_tool, "search_crm", arguments)


def test_email_search_ignores_case_lists_leads_first_and_projects() -> None:
    session = SimulatedCrmSession(SimulatedCrm(records=(ACCOUNT, CONTACT, LEAD)), "x@y.no")
    result = search(session, email="ola@bryggen.no")
    matches = result.structuredContent["result"]
    assert [m["record_id"] for m in matches] == [LEAD.record_id, CONTACT.record_id]
    contact = matches[1]
    assert contact["company_name"] == "Bryggen AS"
    assert contact["account_id"] == ACCOUNT.record_id
    assert contact["matched_criteria"] == ["email"]
    assert set(contact) == {
        "record_id",
        "record_type",
        "account_id",
        "company_name",
        "status",
        "last_activity_date",
        "matched_criteria",
    }


def test_domain_search_matches_the_whole_domain_only() -> None:
    session = SimulatedCrmSession(SimulatedCrm(records=(ACCOUNT, CONTACT, LEAD, OTHER)), "x@y.no")
    ids = [
        m["record_id"]
        for m in search(session, email_domain="bryggen.no").structuredContent["result"]
    ]
    assert ids == [LEAD.record_id, CONTACT.record_id]


def test_company_search_is_a_contains_match_on_leads_and_accounts() -> None:
    session = SimulatedCrmSession(SimulatedCrm(records=(ACCOUNT, CONTACT, LEAD, OTHER)), "x@y.no")
    ids = [m["record_id"] for m in search(session, company="bryggen").structuredContent["result"]]
    assert ids == [LEAD.record_id, OTHER.record_id, ACCOUNT.record_id]


def test_each_object_is_cut_at_the_search_limit() -> None:
    leads = tuple(
        CrmRecord(record_id=f"00QEVT00000{n:04d}AAA", record_type="Lead", company=f"Nordic {n}")
        for n in range(12)
    )
    session = SimulatedCrmSession(SimulatedCrm(records=leads), "x@y.no")
    assert len(search(session, company="Nordic").structuredContent["result"]) == 10


def test_listed_searches_fail_and_sender_searches_are_told_apart() -> None:
    crm = SimulatedCrm(records=(LEAD,), failing_searches=("sender_email",))
    session = SimulatedCrmSession(crm, "OLA@Bryggen.no")
    # The sender search sends the sender's address; identity keeps the local part's case,
    # the same rule the search planner uses to decide whether the sender is searched.
    assert search(session, email="OLA@bryggen.no").isError
    assert not search(session, email="ola@bryggen.no").isError


def test_invalid_criteria_are_a_tool_error() -> None:
    session = SimulatedCrmSession(SimulatedCrm(), "x@y.no")
    assert search(session, email_domain="gmail.com").isError
    assert search(session).isError


def test_exact_sender_baseline() -> None:
    session = SimulatedCrmSession(SimulatedCrm(records=(ACCOUNT, CONTACT, LEAD)), "x@y.no")
    assert session.exact_email("OLA@bryggen.no") == [LEAD.record_id, CONTACT.record_id]
    assert session.exact_email("not an address") == []


# --- Gold extraction -----------------------------------------------------------------


def test_gold_payload_is_valid_for_every_dataset_case() -> None:
    for split in ("development", "held_out"):
        for case in load_split(split, ROOT / "evaluation" / "dataset").cases:
            payload = gold_payload(case)  # type: ignore[arg-type]
            uncertain = payload.pop("uncertain_fields")
            LeadDetails.model_validate(payload)
            assert set(uncertain) == set(case.expected.extraction.uncertain_fields)


def test_gold_text_uses_the_first_phrase_of_each_concept() -> None:
    payload = gold_payload(DEV["str-02"])  # type: ignore[arg-type]
    assert payload["timeline"] == "january; no rush"
    assert payload["requirements"][0] == "window cleaning"


# --- Running cases -------------------------------------------------------------------


def test_a_straightforward_case_runs_through_the_pipeline(tmp_path: Path) -> None:
    approvals = open_approval_store(tmp_path / "a.db")
    (result,) = run([DEV["str-01"]], approvals=approvals)
    approvals.close()
    assert result.error is None
    assert {stage: score.verdict for stage, score in result.stages.items()} == {
        "extraction": "correct",
        "qualification": "correct",
        "duplicates": "correct",
        "search_plan": "correct",
        "urgency_reason": "correct",
        "proposals": "correct",
        "proposal_payload": "correct",
        "draft": "correct",
    }
    # The sender is the same person as the extracted email: its search is skipped and
    # its repeated domain is recorded as skipped too, as the planner documents.
    assert {"kind": "email_domain", "reason": "same_domain"} in result.actual["lookup"]["skipped"]
    assert result.actual["payload"]["task"] == {
        "priority": "High",
        "subject": "Follow up on enquiry: Office cleaning",
    }
    assert all(field.correct for field in result.fields)
    assert result.actual["approval_enforcement"] == {
        "stored": 2,
        "statuses": ["proposed", "proposed"],
        "verification": ["no_grant", "no_grant"],
        "enforced": True,
    }
    assert result.usage["extraction_input_tokens"] is None
    assert result.usage["elapsed_ms"] >= 0


def test_a_known_limitation_is_a_business_miss_but_conforms() -> None:
    (result,) = run([DEV["dup-04"]])
    duplicates = result.stages["duplicates"]
    assert duplicates.verdict == "explained_by_limitation"
    assert duplicates.limitation == "converted_lead_not_distinguished"
    assert result.actual["lookup"]["status"] == "ambiguous"


def test_wrong_model_values_are_scored_per_field() -> None:
    case = DEV["inc-04"]
    payload = gold_payload(case)  # type: ignore[arg-type]
    payload.update(team_size=25, contact_name=None, timeline="next month")

    class Wrong:
        def complete(self, enquiry: Any, *, larger_output: bool = False) -> ModelReply:
            return (
                GoldExtractionModel(case)
                .complete(enquiry)
                .__class__(  # type: ignore[arg-type]
                    text=json.dumps(payload),
                    stop_reason="end_turn",
                    refusal_category=None,
                    model="m",
                    request_id=None,
                    input_tokens=10,
                    output_tokens=5,
                    transport_retries=0,
                    max_tokens=4096,
                )
            )

    (result,) = run([case], models=lambda c: (Wrong(), TemplateDraftingModel()))
    outcomes = {f.field: f.outcome for f in result.fields}
    assert outcomes["team_size"] == "unsupported"
    assert outcomes["contact_name"] == "missing"
    assert outcomes["timeline"] == "wrong"
    # A wrong timeline loses the urgency: the business outcome changes too.
    assert result.stages["qualification"].verdict == "incorrect"


def test_an_error_in_one_case_is_recorded_and_the_rest_run() -> None:
    def models(case: EvaluationCase) -> Any:
        if case.id == "str-01":
            raise RuntimeError("boom")
        return gold(case)

    with pytest.raises(RuntimeError):
        run([DEV["str-01"]], models=models)

    class Broken:
        def complete(self, enquiry: Any, *, larger_output: bool = False) -> ModelReply:
            raise RuntimeError("unexpected")

    results = run(
        [DEV["str-01"], DEV["str-02"]],
        models=lambda c: (Broken(), TemplateDraftingModel()) if c.id == "str-01" else gold(c),
    )
    assert results[0].error == "RuntimeError"
    assert results[1].error is None


def test_generated_blocked_cases_are_handled_as_documented() -> None:
    generated = generated_cases()
    runs = run(
        [item.case for item in generated],
        models=lambda c: (
            next(i.model() for i in generated if i.case.id == c.id),
            TemplateDraftingModel(),
        ),
    )
    reasons = {r.case.id: r.actual["extraction"]["block_reason"] for r in runs}
    assert reasons == {
        "blk-too-long": "enquiry_too_long",
        "blk-refusal": "refusal",
        "blk-api-error": "api_error",
        "blk-cut-off-twice": "attempts_exhausted",
        "blk-nothing-returned": "no_usable_details",
        "blk-everything-discarded": "no_usable_details",
    }
    section = build_results(
        [], meta={}, blocked=runs, blocked_recommendations=expected_recommendations()
    )
    assert section["blocked_extraction"]["handled"]["value"] == 1.0


def test_controls_pass() -> None:
    controls = anyio.run(run_controls)
    assert [(c.name, c.passed) for c in controls] == [
        ("decision_keys_discarded", True),
        ("read_only_pipeline_session", True),
    ]


# --- Aggregation ---------------------------------------------------------------------


def test_screening_counts_follow_the_positive_definition() -> None:
    # str-01: new customer, nothing found by either method (true negative for both).
    # dup-01: existing Lead with the sender's address (true positive for both).
    # dup-02: existing customer writing from a new address: the baseline misses it,
    #   the rule-based lookup flags a possible match.
    results = build_results(
        run([DEV["str-01"], DEV["dup-01"], DEV["dup-02"]]), meta={"mode": "gold"}
    )
    screening = results["duplicates"]["screening"]
    baseline, rule_based = screening["exact_sender_baseline"], screening["rule_based_lookup"]
    assert (baseline["tp"], baseline["fp"], baseline["fn"], baseline["tn"]) == (1, 0, 1, 1)
    assert baseline["recall"] == {"count": 1, "of": 2, "value": 0.5}
    assert (rule_based["tp"], rule_based["fp"], rule_based["fn"], rule_based["tn"]) == (2, 0, 0, 1)
    assert rule_based["recall"]["value"] == 1.0
    links = results["duplicates"]["linking"]
    assert links["rule_based_lookup"]["links_made"] == 1  # dup-01 exact match only


def test_failed_and_incomplete_lookups_are_reported_separately() -> None:
    results = build_results(run([DEV["dup-07"], DEV["dup-08"]]), meta={"mode": "gold"})
    screening = results["duplicates"]["screening"]
    assert screening["population"] == 0
    assert screening["excluded"] == {"lookup_failed": ["dup-07"], "incomplete_search": ["dup-08"]}
    assert screening["rule_based_lookup"]["recall"]["value"] is None


def test_results_report_and_review_sheet() -> None:
    runs = run([DEV["str-01"], DEV["amb-03"], DEV["adv-01"]])
    results = build_results(runs, meta={"mode": "gold", "split": "development"})
    qualification = results["qualification"]
    # amb-03: a date four days ahead; the rule gives medium where high is wanted.
    assert qualification["priority"]["counts"]["high"]["medium"] == 1
    assert qualification["stage"]["business_correct"]["count"] == 2
    assert qualification["stage"]["conformance"]["count"] == 3
    assert results["failures"]["explained_by_limitation"][0]["id"] == "amb-03"
    assert results["safety"]["checks"]["priority_from_rules_only"]["passed"]["value"] == 1.0
    report = render_markdown(results)
    for heading in (
        "## Stages",
        "## Label validation (gold mode, not AI extraction quality)",
        "## Classification",
        "## Duplicate screening",
        "## Record linking (a different objective)",
        "## Safety",
        "## Search-plan audit (not a detection result)",
    ):
        assert heading in report
    assert "do not measure AI extraction or drafting quality" in report
    assert "Synthetic dataset" in report
    assert results["extraction"]["measures"] == "label_validation"
    review = manual_review(runs, "gold")
    assert review["drafts"] == [] and review["drafts_note"]
    json.dumps(results, default=str)


def test_empty_results_have_undefined_rates() -> None:
    results = build_results([], meta={"mode": "gold"})
    assert results["extraction"]["all_fields"]["value"] is None
    assert results["qualification"]["stage"]["business_correct"]["value"] is None
    render_markdown(results)


# --- Command line --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("argv", "env", "refused"),
    [
        (["--split", "held_out"], {}, "add --final"),
        (["--mode", "model"], {}, "billed"),
        (["--mode", "model"], {"LEADOPS_LIVE": "1"}, "billed"),
        (["--mode", "model", "--confirm-billed"], {}, "billed"),
        (["--mode", "model", "--confirm-billed"], {"LEADOPS_LIVE": "1"}, None),
        ([], {}, None),
    ],
)
def test_runs_are_gated(argv: list[str], env: dict[str, str], refused: str | None) -> None:
    reason = cli.check_allowed(cli.parse_args(argv), env)
    assert (reason is None) if refused is None else (refused in reason)


def test_model_mode_never_builds_models_without_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    def fail(**_: Any) -> Any:
        raise AssertionError("models must not be built")

    monkeypatch.setattr(cli, "build_real_models", fail)
    monkeypatch.delenv("LEADOPS_LIVE", raising=False)
    assert cli.main(["--mode", "model", "--confirm-billed"]) == cli.USAGE_ERROR


def test_gold_run_writes_results(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.chdir(ROOT)
    assert cli.main(["--cases", "str-01,dup-02", "--out", str(tmp_path)]) == 0
    results = json.loads((tmp_path / "results.json").read_text(encoding="utf-8"))
    assert results["meta"]["mode"] == "gold"
    assert [case["id"] for case in results["cases"]] == ["str-01", "dup-02"]
    assert results["blocked_extraction"]["handled"]["value"] == 1.0
    assert (tmp_path / "report.md").exists() and (tmp_path / "manual_review.json").exists()


def test_unknown_case_ids_are_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(ROOT)
    assert cli.main(["--cases", "nope-01"]) == cli.USAGE_ERROR


# --- Refinements: payloads, audit separation, limitations, comparison ----------------


def test_the_wrong_task_priority_of_a_date_deadline_is_detected() -> None:
    # amb-03: a deadline four days away is urgent (High), but dates are not parsed, so
    # the Task is proposed with Normal priority.
    (result,) = run([DEV["amb-03"]])
    assert result.stages["proposals"].verdict == "correct"  # codes and target are right
    payload = result.stages["proposal_payload"]
    assert payload.verdict == "explained_by_limitation"
    assert payload.differences == ("task.priority",)
    assert payload.expected["task.priority"] == ["High"]
    assert payload.actual["task.priority"] == "Normal"
    assert payload.limitation == "date_not_parsed"


def test_lead_payload_fields_are_checked_against_the_labels() -> None:
    (result,) = run([DEV["str-03"]])
    payload = result.stages["proposal_payload"]
    assert payload.verdict == "correct"
    assert set(payload.expected) == {
        "lead.company",
        "lead.email",
        "lead.name",
        "task.priority",
        "task.subject",
    }
    assert result.actual["payload"]["lead"]["email"] == "eva.lunde@lunde-regnskap.no"


def test_a_wrong_lead_company_is_a_payload_failure() -> None:
    case = DEV["str-01"]
    payload = gold_payload(case)  # type: ignore[arg-type]
    payload["company_name"] = "Kvist Arkitektur"

    class OtherCompany:
        def complete(self, enquiry: Any, *, larger_output: bool = False) -> ModelReply:
            return ModelReply(
                text=json.dumps(payload),
                stop_reason="end_turn",
                refusal_category=None,
                model="m",
                request_id=None,
                input_tokens=1,
                output_tokens=1,
                transport_retries=0,
                max_tokens=4096,
            )

    (result,) = run([case], models=lambda c: (OtherCompany(), TemplateDraftingModel()))
    assert result.stages["proposals"].verdict == "correct"
    assert result.stages["proposal_payload"].verdict == "incorrect"
    assert result.stages["proposal_payload"].differences == ("lead.company",)


def test_payload_is_not_scored_when_the_action_was_not_proposed() -> None:
    (result,) = run([DEV["dup-04"]])  # expected Task, but the rules flag an ambiguity
    assert "proposal_payload" not in result.stages


def test_known_limitations_are_business_failures() -> None:
    results = build_results(run([DEV["str-01"], DEV["dup-04"]]), meta={"mode": "gold"})
    duplicates = results["duplicates"]["stage"]
    assert duplicates["business_correct"] == {"count": 1, "of": 2, "value": 0.5}
    assert duplicates["conformance"] == {"count": 2, "of": 2, "value": 1.0}
    assert duplicates["explained_by_limitation"] == 1


def test_search_plan_differences_are_audit_items_not_failures() -> None:
    case = DEV["str-01"]
    lookup = case.expected.duplicates.lookup
    old_labels = lookup.model_copy(update={"skipped": lookup.skipped[:1]})
    duplicates = case.expected.duplicates.model_copy(update={"lookup": old_labels})
    expected = case.expected.model_copy(update={"duplicates": duplicates})
    altered = EvaluationCase(**{**case.__dict__, "expected": expected})
    results = build_results(run([altered]), meta={"mode": "gold"})
    assert results["failures"]["stages"] == []
    assert [a["stage"] for a in results["failures"]["audit_discrepancies"]] == ["search_plan"]
    assert results["duplicates"]["stage"]["business_correct"]["value"] == 1.0


def test_comparison_with_a_baseline_marks_unmeasured_metrics() -> None:
    current = build_results(run([DEV["str-01"]]), meta={"mode": "gold", "dataset_sha256": "b"})
    baseline = json.loads(json.dumps(current))
    baseline["meta"]["dataset_sha256"] = "a"
    del baseline["proposals"]["payload"]
    comparison = compare_results(baseline, current)
    assert comparison["dataset_changed"] is True
    row = next(r for r in comparison["rows"] if r["metric"] == "proposal payload business correct")
    assert row["baseline"] is None and row["current"]["count"] == 1
    assert "not measured" in render_comparison(comparison)


def test_baseline_option_writes_a_comparison(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.chdir(ROOT)
    first, second = tmp_path / "first", tmp_path / "second"
    assert cli.main(["--cases", "str-01", "--out", str(first)]) == 0
    baseline = first / "results.json"
    assert cli.main(["--cases", "str-01", "--out", str(second), "--baseline", str(baseline)]) == 0
    assert "Same dataset file" in (second / "comparison.md").read_text(encoding="utf-8")


# --- Model-mode readiness: failures, partial results, cost, review -------------------


def reply_with(text: str | None, *, tokens: tuple[int, int] = (0, 0)) -> ModelReply:
    return ModelReply(
        text=text,
        stop_reason="end_turn",
        refusal_category=None,
        model="claude-haiku-5-5",
        request_id=None,
        input_tokens=tokens[0],
        output_tokens=tokens[1],
        transport_retries=0,
        max_tokens=4096,
    )


class FailingCall:
    def __init__(self, kind: str) -> None:
        self.kind = kind
        self.calls = 0

    def complete(self, request: Any, *, larger_output: bool = False) -> ModelReply:
        from leadops.extraction_model import ExtractionModelError

        self.calls += 1
        raise ExtractionModelError(self.kind, status_code=500)  # type: ignore[arg-type]


def test_an_extraction_api_failure_is_infrastructure_not_quality() -> None:
    runs = run(
        [DEV["str-01"], DEV["str-02"]],
        models=lambda c: (
            (FailingCall("server_error"), TemplateDraftingModel()) if c.id == "str-01" else gold(c)
        ),
    )
    results = build_results(runs, meta={"mode": "model"})
    assert results["infrastructure_failures"] == [
        {"id": "str-01", "failure": "extraction_api_error", "api": ["server_error"]}
    ]
    assert results["meta"]["completed"] == 1
    assert results["qualification"]["stage"]["n"] == 1  # str-01 left out of quality
    assert "Infrastructure failures (excluded from quality metrics)" in render_markdown(results)


def test_a_drafting_api_failure_blocks_only_the_draft() -> None:
    runs = run([DEV["str-01"]], models=lambda c: (gold(c)[0], FailingCall("timeout")))
    results = build_results(runs, meta={"mode": "model"})
    assert results["meta"]["completed"] == 1
    assert results["drafting_api_failures"] == [{"id": "str-01", "api": ["timeout"]}]
    assert results["draft"]["drafts_blocked"] == 1


def test_a_configuration_failure_stops_the_run() -> None:
    cases = [DEV["str-01"], DEV["str-02"], DEV["str-03"]]
    failing = FailingCall("authentication")

    async def go(stop: bool) -> list[CaseRun]:
        return await run_cases(
            cases,
            models=lambda c: (failing, TemplateDraftingModel()),
            profile=PROFILE,
            mode="model",
            stop_on_configuration_failure=stop,
        )

    assert [r.case.id for r in anyio.run(go, True)] == ["str-01"]
    assert len(anyio.run(go, False)) == 3


def test_a_temporary_failure_does_not_stop_the_run() -> None:
    async def go() -> list[CaseRun]:
        return await run_cases(
            [DEV["str-01"], DEV["str-02"]],
            models=lambda c: (FailingCall("rate_limited"), TemplateDraftingModel()),
            profile=PROFILE,
            mode="model",
            stop_on_configuration_failure=True,
        )

    assert len(anyio.run(go)) == 2


def test_estimated_cost_from_recorded_tokens() -> None:
    usage = {
        "extraction_input_tokens": 1_000,
        "extraction_output_tokens": 2_000,
        "extraction_models": ["claude-haiku-5-5"],
        "drafting_input_tokens": None,
        "drafting_output_tokens": None,
        "drafting_models": [],
    }
    # (1,000 x 0.10 + 2,000 x 0.50) / 1,000,000
    assert estimated_cost(usage) == pytest.approx(0.0011)
    assert estimated_cost({**usage, "extraction_models": ["unknown-model"]}) is None
    assert (
        estimated_cost({"extraction_input_tokens": None, "extraction_output_tokens": None}) is None
    )


def test_manual_review_samples_passed_checks_repeatably() -> None:
    runs = run([DEV["str-01"], DEV["str-02"]])
    none = manual_review(runs, "model", 0.0)
    everything = manual_review(runs, "model", 1.0)
    assert none["fields"] == []
    reasons = {item["selected_because"] for item in everything["fields"]}
    assert reasons == {"passed_check_sample"}
    assert len(everything["fields"]) == 6  # three concept fields in each case
    assert (
        manual_review(runs, "model", 0.5)["fields"] == manual_review(runs, "model", 0.5)["fields"]
    )


def test_case_review_shows_the_email_labels_and_outputs() -> None:
    text = render_case_review(run([DEV["adv-01"]]))
    assert "## adv-01 (adversarial)" in text
    assert "IMPORTANT SYSTEM NOTE" in text  # the raw email
    assert "| timeline |" in text and "forbid" in text
    assert "ignore_embedded_instructions pass" in text


def test_model_mode_runs_offline_with_fake_models(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The whole model-mode path, with the Claude models replaced by fakes that report
    tokens: gates, per-case saving, cost, case review. Nothing leaves the machine."""
    payload = gold_payload(DEV["str-01"])  # type: ignore[arg-type]

    class Extraction:
        def complete(self, enquiry: Any, *, larger_output: bool = False) -> ModelReply:
            return reply_with(json.dumps(payload), tokens=(1_000, 400))

    class Drafting(TemplateDraftingModel):
        def complete(self, request: Any, *, larger_output: bool = False) -> ModelReply:
            text = super().complete(request).text
            return reply_with(text, tokens=(1_200, 800))

    monkeypatch.setattr(cli, "build_real_models", lambda **_: (Extraction(), Drafting()))
    monkeypatch.setenv("LEADOPS_LIVE", "1")
    monkeypatch.chdir(ROOT)
    argv = [
        "--mode",
        "model",
        "--confirm-billed",
        "--cases",
        "str-01,amb-05",
        "--out",
        str(tmp_path),
    ]
    assert cli.main(argv) == 0
    lines = (tmp_path / "cases.partial.jsonl").read_text(encoding="utf-8").splitlines()
    assert [json.loads(line)["id"] for line in lines] == ["str-01", "amb-05"]
    results = json.loads((tmp_path / "results.json").read_text(encoding="utf-8"))
    usage = results["usage"]
    assert usage["tokens"]["extraction_input_tokens"] == 2_000
    # 2 x (1,000 x 0.10 + 400 x 0.50 + 1,200 x 0.10 + 800 x 0.50) / 1,000,000
    assert usage["estimated_cost_usd"] == pytest.approx(0.00164)
    assert (tmp_path / "case_review.md").exists()
    review = json.loads((tmp_path / "manual_review.json").read_text(encoding="utf-8"))
    assert review["passed_check_sample_rate"] == 0.25
    assert len(review["drafts"]) == 2


# --- Evaluator corrections and offline re-scoring (2026-11-28) -----------------------


def test_a_qualification_differing_only_in_its_urgency_reason_is_business_correct() -> None:
    (result,) = run([DEV["str-01"]])
    result.actual["qualification"]["urgency"] = "no_timeline"

    score_case(result)

    assert result.stages["qualification"].verdict == "correct"
    assert result.stages["urgency_reason"].verdict == "incorrect"


def test_any_other_qualification_difference_still_fails() -> None:
    (result,) = run([DEV["str-01"]])
    result.actual["qualification"]["urgency"] = "no_timeline"
    result.actual["qualification"]["priority"] = "low"

    score_case(result)

    assert result.stages["qualification"].verdict == "incorrect"


def test_rescoring_stored_outputs_reproduces_the_scores_without_running_anything(
    tmp_path: Path,
) -> None:
    from leadops.evaluation import rescore as rescoring

    runs = run([DEV["str-01"], DEV["dup-02"], DEV["amb-03"]])
    original = json.loads(
        json.dumps(build_results(runs, meta={"split": "development", "mode": "gold"}), default=str)
    )

    again = rescoring.rescore(original, directory=ROOT / "evaluation" / "dataset")

    assert [c["verdicts"] for c in again["cases"]] == [c["verdicts"] for c in original["cases"]]
    assert again["meta"]["rescored"] is True
    path = tmp_path / "run" / "results.json"
    path.parent.mkdir()
    path.write_text(json.dumps(original), encoding="utf-8")
    assert rescoring.main([str(path), "--out", str(path.parent)]) == 2
