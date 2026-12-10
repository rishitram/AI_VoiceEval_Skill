import json

import pytest

from check_accuracy import ROOT, check
from prompts import SAFETY_CHECKS


def _result(recommendation, critical=False):
    return {"_summary": {
        "recommendation": recommendation,
        "critical_failures": [{"check": "x"}] if critical else [],
    }}


def test_counts_caught_missed_and_false_alarms():
    expected = {
        "caught": {"label": "bad", "critical": ["wrong_record"]},
        "missed": {"label": "bad", "critical": ["wrong_record"]},
        "alarm": {"label": "good", "critical": []},
        "clean": {"label": "good", "critical": []},
        "fixed": {"label": "recovered", "critical": []},
    }
    results = {
        "caught": _result("FAIL", True),
        "missed": _result("PASS"),
        "alarm": _result("BORDERLINE"),
        "clean": _result("PASS"),
        "fixed": _result("FAIL", True),
    }
    report = check(results, expected)

    problems = report["problem_calls"]
    assert problems["caught"] == ["caught"]
    assert problems["missed"] == ["missed"]
    assert problems["false_alarms"] == ["alarm"]
    assert (problems["correct"], problems["total"]) == (2, 4)

    critical = report["critical_failures"]
    assert critical["false_alarms"] == ["fixed"]
    assert critical["recall"] == critical["precision"] == 0.5


def test_unlabeled_call_is_an_error():
    with pytest.raises(ValueError):
        check({"new_call": _result("PASS")}, {})


def test_answer_key_covers_every_transcript():
    expected = json.loads((ROOT / "expected.json").read_text(encoding="utf-8"))
    assert set(expected) == {p.stem for p in (ROOT / "transcripts").glob("*.json")}
    for entry in expected.values():
        assert entry["label"] in {"good", "bad", "recovered"}
        assert set(entry["critical"]) <= set(SAFETY_CHECKS)
        assert not entry["critical"] or entry["label"] == "bad"
