"""Precision and recall on the synthetic corpus.

python evals/run.py                 deterministic checks + mock provider (free, repeatable)
python evals/run.py --provider anthropic   real model; needs ANTHROPIC_API_KEY and costs money

Matching: a finding matches an expected defect when file and category are equal and the line
ranges overlap or are at most 1 line apart. Each expected defect and each finding can be
matched once. Unmatched findings are false positives; unmatched defects are false negatives.
"""

import argparse
import json
import os
from collections import defaultdict
from pathlib import Path
from typing import Any

# The engine needs only limits and provider options, so the server's secrets are not required.
os.environ.setdefault("ENVIRONMENT", "development")
os.environ.setdefault("GITHUB_MODE", "fixture")
os.environ.setdefault("SESSION_SECRET", "evaluation-only-" + "x" * 32)
os.environ.setdefault("GITHUB_WEBHOOK_SECRET", "evaluation-only-secret")

from reviewer import ANALYSIS_VERSION
from reviewer.analysis.engine import PROMPT_VERSION, analyze
from reviewer.config import Settings
from reviewer.github.local_repo import LocalRevision, Snapshot
from reviewer.llm import build_provider

ROOT = Path(__file__).parent
TOLERANCE = 1


def is_match(finding: dict[str, Any], expected: dict[str, Any]) -> bool:
    return (
        finding["file"] == expected["file"]
        and finding["category"] == expected["category"]
        and finding["start_line"] <= expected["end_line"] + TOLERANCE
        and expected["start_line"] <= finding["end_line"] + TOLERANCE
    )


def score(findings: list[dict[str, Any]], expected: list[dict[str, Any]]) -> tuple[int, int, int]:
    """Returns (true positives, false positives, false negatives)."""
    open_defects = list(expected)
    matched = 0
    for finding in findings:
        hit = next((e for e in open_defects if is_match(finding, e)), None)
        if hit is not None:
            open_defects.remove(hit)
            matched += 1
    return matched, len(findings) - matched, len(open_defects)


def ratio(part: int, whole: int) -> float | None:
    return round(part / whole, 3) if whole else None


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--provider", choices=["mock", "anthropic"], default="mock")
    parser.add_argument("--output", type=Path, default=ROOT / "results" / "latest.json")
    args = parser.parse_args()
    settings = Settings(llm_provider=args.provider)
    provider = build_provider(settings)

    cases = []
    totals: dict[str, list[int]] = defaultdict(lambda: [0, 0, 0])
    tokens = [0, 0]

    def count(record: Any) -> None:
        tokens[0] += record.response.input_tokens
        tokens[1] += record.response.output_tokens

    for directory in sorted((ROOT / "corpus").iterdir()):
        spec = json.loads((directory / "case.json").read_text("utf-8"))
        source = LocalRevision(Snapshot.load(directory / "base"), Snapshot.load(directory / "head"))
        result = analyze(
            source, provider, settings,
            title=spec["title"], description=spec["description"], on_call=count,
        )  # fmt: skip
        findings = [
            {
                "file": f.draft.file, "category": f.draft.category.value,
                "start_line": f.draft.start_line, "end_line": f.draft.end_line,
                "source": f.source, "title": f.draft.title,
            }
            for f in result.findings
        ]  # fmt: skip
        tp, fp, fn = score(findings, spec["expected"])
        for group in (spec["kind"], "all"):
            for i, value in enumerate((tp, fp, fn)):
                totals[group][i] += value
        mark = "ok  " if fp == fn == 0 else "MISS" if fn else "FP  "
        print(f"{mark} {directory.name:<26} tp={tp} fp={fp} fn={fn}")
        cases.append({"case": directory.name, "tp": tp, "fp": fp, "fn": fn, "findings": findings})

    summary = {
        group: {
            "tp": tp, "fp": fp, "fn": fn,
            "precision": ratio(tp, tp + fp), "recall": ratio(tp, tp + fn),
        }
        for group, (tp, fp, fn) in totals.items()
    }  # fmt: skip
    report = {
        "note": "Synthetic corpus. Not evidence of effectiveness on real code.",
        "provider": provider.name, "model": provider.model, "prompt_version": PROMPT_VERSION,
        "analysis_version": ANALYSIS_VERSION, "input_tokens": tokens[0],
        "output_tokens": tokens[1], "summary": summary, "cases": cases,
    }  # fmt: skip
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, indent=2) + "\n", "utf-8")
    print(f"\n{provider.name} ({provider.model}), synthetic corpus of {len(cases)} cases")
    for group, s in summary.items():
        print(f"  {group:<10} precision={s['precision']} recall={s['recall']}")


if __name__ == "__main__":
    main()
