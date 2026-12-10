"""
CLI: evaluate one or more transcripts and print/save a summary.

Usage (from the repo root):
    python scripts/run_eval.py transcripts/
    python scripts/run_eval.py transcripts/good_reschedule.json --out results.json
    python scripts/run_eval.py transcripts/ --metrics goal_completion factual_accuracy
"""

import argparse
import json
import sys
from pathlib import Path

from judge import evaluate_transcript, DEFAULT_MODEL
from prompts import ALL_METRICS
from schema import Transcript

METRIC_CHOICES = list(ALL_METRICS) + ["pacing_timing", "safety"]


def load_transcript(path: Path) -> Transcript:
    with open(path, encoding="utf-8") as f:
        return Transcript.from_dict(json.load(f))


def collect_files(target: Path) -> list[Path]:
    if target.is_file():
        return [target]
    return sorted(p for p in target.rglob("*.json") if p.is_file())


def overall_score(results: dict):
    return results.get("_summary", {}).get("overall_score")


def print_summary_table(all_results: dict[str, dict]):
    metric_names = []
    for results in all_results.values():
        for k in results:
            if not k.startswith("_") and k not in metric_names:
                metric_names.append(k)

    header = ["call_id"] + metric_names + ["overall", "result"]
    rows = []
    for call_id, results in all_results.items():
        row = [call_id]
        for m in metric_names:
            metric = results.get(m) or {}
            score = metric.get("score")
            if m not in results:
                row.append("-")
            elif score is None:
                row.append("ERR")
            else:
                row.append(f"{score:g}")
        summary = results.get("_summary", {})
        score = summary.get("overall_score")
        row.append(f"{score:.2f}" if score is not None else "N/A")
        row.append(summary.get("recommendation", "?"))
        rows.append(row)

    widths = [max(len(str(r[i])) for r in ([header] + rows)) for i in range(len(header))]

    def fmt_row(r):
        return " | ".join(str(c).ljust(widths[i]) for i, c in enumerate(r))

    print(fmt_row(header))
    print("-+-".join("-" * w for w in widths))
    for r in rows:
        print(fmt_row(r))

    counts = {}
    for results in all_results.values():
        rec = results.get("_summary", {}).get("recommendation", "?")
        counts[rec] = counts.get(rec, 0) + 1
    print()
    print("  ".join(f"{k}: {v}" for k, v in sorted(counts.items())))


def main():
    parser = argparse.ArgumentParser(description="Score call transcripts with a local Ollama judge.")
    parser.add_argument("target", help="Path to a transcript .json file or a folder of them")
    parser.add_argument("--model", default=DEFAULT_MODEL, help="Ollama model name")
    parser.add_argument("--safety-model", default=None,
                         help="Ollama model for the critical-failure safety check "
                              "(default: same as --model)")
    parser.add_argument("--metrics", nargs="+", default=None, choices=METRIC_CHOICES,
                         metavar="METRIC",
                         help=f"Subset of metrics to run (default: all). Options: {', '.join(METRIC_CHOICES)}")
    parser.add_argument("--out", default=None, help="Optional path to save full JSON results")
    parser.add_argument("--sort", choices=["call_id", "overall"], default="overall",
                         help="Sort summary table by call_id or overall score (ascending)")
    args = parser.parse_args()

    target = Path(args.target)
    files = collect_files(target)
    if not files:
        print(f"No transcript files found at {target}", file=sys.stderr)
        sys.exit(1)

    all_results = {}
    for f in files:
        transcript = load_transcript(f)
        print(f"Evaluating {transcript.call_id} ({f.name})...", file=sys.stderr)
        all_results[transcript.call_id] = evaluate_transcript(
            transcript, model=args.model, metrics=args.metrics,
            safety_model=args.safety_model,
        )

    print()
    if args.sort == "overall":
        sorted_items = sorted(
            all_results.items(),
            key=lambda kv: overall_score(kv[1]) if overall_score(kv[1]) is not None else 999,
        )
        all_results = dict(sorted_items)

    print_summary_table(all_results)

    if args.out:
        with open(args.out, "w", encoding="utf-8") as f:
            json.dump(all_results, f, indent=2)
        print(f"\nFull results written to {args.out}")


if __name__ == "__main__":
    main()
