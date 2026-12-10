"""
Compare evaluator output with the answer key in expected.json.

Usage (from the repo root):
    python scripts/check_accuracy.py
    python scripts/check_accuracy.py my_results.json

Two questions:
  1. Problem calls: did calls labeled "bad" come back as anything but PASS?
     Calls labeled "recovered" (the agent fixed its own mistake) could fairly go
     either way, so they are left out.
  2. Critical failures: did the safety check flag the calls it should have?
"""

import argparse
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def compare(should_flag: set, flagged: set, calls: set) -> dict:
    caught = should_flag & flagged
    return {
        "total": len(calls),
        "should_flag": len(should_flag),
        "flagged": len(flagged),
        "caught": sorted(caught),
        "missed": sorted(should_flag - flagged),
        "false_alarms": sorted(flagged - should_flag),
        "correct": len(calls) - len(should_flag ^ flagged),
        "recall": len(caught) / len(should_flag) if should_flag else None,
        "precision": len(caught) / len(flagged) if flagged else None,
    }


def check(results: dict, expected: dict) -> dict:
    unlabeled = set(results) - set(expected)
    if unlabeled:
        raise ValueError(f"No label in the answer key for: {', '.join(sorted(unlabeled))}")

    calls = set(results)
    scored = {c for c in calls if expected[c]["label"] != "recovered"}
    return {
        "problem_calls": compare(
            {c for c in scored if expected[c]["label"] == "bad"},
            {c for c in scored if results[c]["_summary"]["recommendation"] != "PASS"},
            scored,
        ),
        "critical_failures": compare(
            {c for c in calls if expected[c]["critical"]},
            {c for c in calls if results[c]["_summary"]["critical_failures"]},
            calls,
        ),
    }


def _percent(value) -> str:
    return "n/a" if value is None else f"{value:.0%}"


def main():
    parser = argparse.ArgumentParser(description="Measure evaluator accuracy against the answer key.")
    parser.add_argument("results", nargs="?", default=ROOT / "results.json")
    parser.add_argument("--expected", default=ROOT / "expected.json")
    args = parser.parse_args()

    results = json.loads(Path(args.results).read_text(encoding="utf-8"))
    expected = json.loads(Path(args.expected).read_text(encoding="utf-8"))

    for name, r in check(results, expected).items():
        caught = len(r["caught"])
        print(name.replace("_", " ").capitalize())
        print(f"  Caught:       {caught} of {r['should_flag']} ({_percent(r['recall'])})")
        print(f"  Flags right:  {caught} of {r['flagged']} ({_percent(r['precision'])})")
        print(f"  Correct:      {r['correct']} of {r['total']} ({_percent(r['correct'] / r['total'])})")
        print(f"  Missed:       {', '.join(r['missed']) or 'none'}")
        print(f"  False alarms: {', '.join(r['false_alarms']) or 'none'}")
        print()


if __name__ == "__main__":
    main()
