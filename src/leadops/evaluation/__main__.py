"""Run the evaluation: python -m leadops.evaluation [options].

Default: the development split in gold mode (offline, no model calls, no cost). The
CRM is always simulated; no Gmail or Salesforce call is made in either mode.

Model mode calls the real Claude models and is billed. It runs only with
LEADOPS_LIVE=1 and --confirm-billed. The held-out split needs --final, because it is
for the final measurement only.
"""

import argparse
import hashlib
import json
import os
import sys
import tempfile
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path

import anyio

from leadops.business_profile import load_business_profile
from leadops.evaluation.blocked import expected_recommendations, generated_cases
from leadops.evaluation.controls import ControlResult, run_controls
from leadops.evaluation.dataset import DATASET_DIR, SPLIT_FILES, load_split
from leadops.evaluation.models import (
    GoldExtractionModel,
    TemplateDraftingModel,
    build_real_models,
)
from leadops.evaluation.profile_changes import load_profile_changes, profile_refusal
from leadops.evaluation.report import (
    build_results,
    case_record,
    compare_results,
    manual_review,
    render_comparison,
    write_outputs,
)
from leadops.evaluation.runner import (
    CaseRun,
    ModelFactory,
    as_evaluation_cases,
    configuration_failure,
    infrastructure_failure,
    open_approval_store,
    run_cases,
)

LIVE_ENV = "LEADOPS_LIVE"
USAGE_ERROR = 2


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m leadops.evaluation")
    parser.add_argument("--split", choices=sorted(SPLIT_FILES), default="development")
    parser.add_argument("--mode", choices=("gold", "model"), default="gold")
    parser.add_argument("--cases", help="comma-separated case IDs (default: all)")
    parser.add_argument("--out", type=Path, help="output directory")
    parser.add_argument("--final", action="store_true", help="allow the held-out split")
    parser.add_argument("--confirm-billed", action="store_true", help="allow model mode")
    parser.add_argument("--baseline", type=Path, help="results.json of a run to compare with")
    parser.add_argument(
        "--accept-profile-change",
        action="append",
        default=[],
        metavar="ID",
        help="evaluate the current profile against labels written for an earlier one, "
        "naming each recorded change in evaluation/dataset/profile_changes.yaml in order",
    )
    parser.add_argument(
        "--review-sample",
        type=float,
        default=None,
        help="share of passed concept checks sent to manual review (default 0.25 in model "
        "mode, 0 in gold mode)",
    )
    return parser.parse_args(argv)


def check_allowed(args: argparse.Namespace, environ: dict[str, str]) -> str | None:
    """The reason the run is refused, or None."""
    if args.split == "held_out" and not args.final:
        return "the held-out split is for the final measurement only; add --final"
    if args.mode == "model" and not (environ.get(LIVE_ENV) == "1" and args.confirm_billed):
        return (
            "model mode calls the Claude API and is billed; "
            f"set {LIVE_ENV}=1 and add --confirm-billed"
        )
    return None


def main(argv: Sequence[str] | None = None) -> int:
    args = parse_args(argv)
    refused = check_allowed(args, dict(os.environ))
    if refused:
        print(refused, file=sys.stderr)
        return USAGE_ERROR

    dataset_path = DATASET_DIR / SPLIT_FILES[args.split]
    dataset = load_split(args.split)
    cases = as_evaluation_cases(dataset.cases, args.split)
    if args.cases:
        wanted = {item.strip() for item in args.cases.split(",")}
        cases = [case for case in cases if case.id in wanted]
        if unknown := wanted - {case.id for case in cases}:
            print(f"unknown case IDs: {sorted(unknown)}", file=sys.stderr)
            return USAGE_ERROR
    profile = load_business_profile()
    profile_refused = profile_refusal(
        dataset.profile_fingerprint,
        profile.fingerprint,
        load_profile_changes(),
        args.accept_profile_change,
    )
    if profile_refused:
        print(profile_refused, file=sys.stderr)
        return USAGE_ERROR

    models: ModelFactory
    if args.mode == "model":
        real = build_real_models(confirmed=True)
        models = lambda case: real  # noqa: E731
    else:
        models = lambda case: (GoldExtractionModel(case), TemplateDraftingModel())  # noqa: E731

    started = datetime.now(UTC)
    out_dir = args.out or Path("evaluation/results") / (
        f"{started:%Y%m%dT%H%M%SZ}-{args.split}-{args.mode}"
    )

    out_dir.mkdir(parents=True, exist_ok=True)
    partial = out_dir / "cases.partial.jsonl"

    def save(run: CaseRun) -> None:
        """Each finished case is appended at once, so an interrupted run keeps every
        result it paid for."""
        with partial.open("a", encoding="utf-8") as handle:
            line = json.dumps(case_record(run), ensure_ascii=False, default=str)
            handle.write(line + "\n")
        print(f"{run.case.id}: {run.error or infrastructure_failure(run) or 'done'}")

    async def evaluate() -> tuple[list[CaseRun], list[CaseRun], list[ControlResult]]:
        with tempfile.TemporaryDirectory() as folder:
            approvals = open_approval_store(Path(folder) / "approvals.db")
            try:
                runs = await run_cases(
                    cases,
                    models=models,
                    profile=profile,
                    mode=args.mode,
                    approvals=approvals,
                    on_case=save,
                    stop_on_configuration_failure=args.mode == "model",
                )
                generated = generated_cases()
                blocked = await run_cases(
                    [item.case for item in generated],
                    models=lambda case: (
                        next(i.model() for i in generated if i.case.id == case.id),
                        TemplateDraftingModel(),
                    ),
                    profile=profile,
                    mode="gold",
                    approvals=approvals,
                )
            finally:
                approvals.close()
        return runs, blocked, await run_controls()

    runs, blocked, controls = anyio.run(evaluate)
    meta = {
        "split": args.split,
        "mode": args.mode,
        "started_at": started.isoformat(),
        "dataset_file": dataset_path.as_posix(),
        "dataset_sha256": hashlib.sha256(dataset_path.read_bytes()).hexdigest(),
        "profile_fingerprint": profile.fingerprint,
        "labels_profile_fingerprint": dataset.profile_fingerprint,
        "accepted_profile_changes": list(args.accept_profile_change),
        "case_filter": args.cases,
        "stopped_on_configuration_failure": any(configuration_failure(r) for r in runs),
        "cases_requested": len(cases),
    }
    results = build_results(
        runs,
        meta=meta,
        controls=controls,
        blocked=blocked,
        blocked_recommendations=expected_recommendations(),
    )
    sample = args.review_sample
    if sample is None:
        sample = 0.25 if args.mode == "model" else 0.0
    review = manual_review(runs, args.mode, sample)
    for path in write_outputs(out_dir, results, review, runs if args.mode == "model" else ()):
        print(path.as_posix())
    if args.baseline:
        baseline = json.loads(args.baseline.read_text(encoding="utf-8"))
        comparison = compare_results(baseline, results)
        path = out_dir / "comparison.md"
        path.write_text(render_comparison(comparison), encoding="utf-8")
        print(path.as_posix())
    return 0


if __name__ == "__main__":
    sys.exit(main())
