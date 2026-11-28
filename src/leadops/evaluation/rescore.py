"""Re-score a finished run offline: python -m leadops.evaluation.rescore RESULTS --out DIR

The stored outputs of every case (what the system actually extracted, decided,
proposed and drafted) are scored again with the current labels and evaluator. No model
is called and nothing is processed again. The original results stay unchanged; the
re-scored copy goes to its own folder and records where it came from, so a changed
score is a measurement correction, never a system change.
"""

import argparse
import json
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from leadops.evaluation.dataset import load_split
from leadops.evaluation.report import build_results, render_markdown
from leadops.evaluation.runner import CaseRun, as_evaluation_cases, score_case


def rescore(original: dict[str, Any], *, directory: Path | None = None) -> dict[str, Any]:
    meta = original["meta"]
    split = meta["split"]
    dataset = load_split(split) if directory is None else load_split(split, directory)
    cases = {case.id: case for case in as_evaluation_cases(dataset.cases, split)}
    runs: list[CaseRun] = []
    for record in original["cases"]:
        run = CaseRun(
            case=cases[record["id"]],
            actual=record["actual"],
            usage=record.get("usage") or {},
            error=record.get("error"),
        )
        if run.error is None:
            score_case(run)
        runs.append(run)
    results = build_results(runs, meta={**meta, "rescored": True})
    # Controls and generated blocked cases are not case outputs; they are carried over.
    results["safety"]["simulated_security_tests"] = original["safety"]["simulated_security_tests"]
    results["blocked_extraction"] = original.get("blocked_extraction")
    results["meta"].update(
        {
            "rescored_at": datetime.now(UTC).isoformat(),
            "rescored_from_started_at": meta.get("started_at"),
            "rescore_note": "scored again from the stored case outputs with the current "
            "labels and evaluator; no model was called; differences from the original "
            "scores are measurement corrections",
        }
    )
    return results


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m leadops.evaluation.rescore")
    parser.add_argument("results", type=Path, help="results.json of a finished run")
    parser.add_argument("--out", type=Path, required=True, help="new output directory")
    args = parser.parse_args(argv)
    if args.out.exists():
        print(f"{args.out} exists; re-scored results go to a new folder", file=sys.stderr)
        return 2
    if args.out.resolve() == args.results.parent.resolve():
        print("re-scored results never replace the original run", file=sys.stderr)
        return 2
    original = json.loads(args.results.read_text(encoding="utf-8"))
    if original["meta"].get("split") == "held_out":
        print("re-scoring the held-out split is part of the final protocol only", file=sys.stderr)
        return 2
    results = rescore(original)
    args.out.mkdir(parents=True)
    (args.out / "results.json").write_text(
        json.dumps(results, indent=2, ensure_ascii=False, default=str), "utf-8"
    )
    (args.out / "report.md").write_text(render_markdown(results), "utf-8")
    print(args.out / "results.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
