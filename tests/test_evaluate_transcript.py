"""Behavior-focused tests for evaluate_transcript and scoring."""

from unittest.mock import patch

import pytest

from judge import (
    METRIC_WEIGHTS,
    _extract_json,
    calculate_weighted_score,
    determine_recommendation,
    evaluate_transcript,
    normalize_result,
    run_metric,
    run_safety_check,
)
from prompts import ALL_METRICS
from schema import Scenario, Transcript, Turn
from timing import count_long_gaps, score_pacing


# ---------------------------------------------------------------------------
# evaluate_transcript — orchestration and recommendations
# ---------------------------------------------------------------------------


class TestEvaluateTranscript:
    def test_produces_summary_with_score_and_recommendation(
        self, load_transcript, mock_run_metric
    ):
        with mock_run_metric({m: 8 for m in (
            "goal_completion", "efficiency", "turn_economy",
            "factual_accuracy", "error_recovery", "tone_empathy",
        )}):
            results = evaluate_transcript(load_transcript("good_reschedule"))

        summary = results["_summary"]
        assert summary["overall_score"] is not None
        assert summary["recommendation"] == "PASS"
        assert results["pacing_timing"]["score"] == 10

    def test_metric_subset_runs_only_requested_llm_metrics(
        self, minimal_transcript, mock_run_metric
    ):
        with mock_run_metric({"goal_completion": 7, "factual_accuracy": 6}):
            results = evaluate_transcript(
                minimal_transcript,
                metrics=["goal_completion", "factual_accuracy"],
            )

        assert set(results.keys()) == {
            "goal_completion",
            "factual_accuracy",
            "_summary",
        }

    def test_pacing_only_never_calls_llm(self, load_transcript):
        with patch("judge.run_metric") as mock_run:
            results = evaluate_transcript(
                load_transcript("good_reschedule"),
                metrics=["pacing_timing"],
            )

        mock_run.assert_not_called()
        assert results["_summary"]["overall_score"] == 10.0
        assert results["_summary"]["recommendation"] == "PASS"

    def test_critical_failure_overrides_high_score(
        self, minimal_transcript, mock_run_metric
    ):
        with mock_run_metric({
            "goal_completion": 10,
            "factual_accuracy": {
                "score": 10,
                "critical_failure": True,
                "critical_reason": "Booked on a closed day",
            },
        }):
            results = evaluate_transcript(
                minimal_transcript,
                metrics=["goal_completion", "factual_accuracy"],
            )

        assert results["_summary"]["recommendation"] == "FAIL"
        assert results["_summary"]["critical_failures"][0]["reason"] == "Booked on a closed day"

    def test_low_overall_score_recommends_fail(
        self, minimal_transcript, mock_run_metric
    ):
        with mock_run_metric({m: 2 for m in (
            "goal_completion", "efficiency", "turn_economy",
            "factual_accuracy", "error_recovery", "tone_empathy",
        )}):
            results = evaluate_transcript(minimal_transcript)

        assert results["_summary"]["overall_score"] < 5.0
        assert results["_summary"]["recommendation"] == "FAIL"

    def test_midrange_score_recommends_borderline(
        self, minimal_transcript, mock_run_metric
    ):
        """Overall in [5, 7) should be BORDERLINE — uses only LLM metrics to isolate threshold."""
        with mock_run_metric({"goal_completion": 6, "factual_accuracy": 6}):
            results = evaluate_transcript(
                minimal_transcript,
                metrics=["goal_completion", "factual_accuracy"],
            )

        score = results["_summary"]["overall_score"]
        assert 5.0 <= score < 7.0
        assert results["_summary"]["recommendation"] == "BORDERLINE"

    def test_no_scorable_metrics_recommends_unknown(self, minimal_transcript):
        with patch("judge.run_metric", return_value={"score": None, "error": "down"}):
            results = evaluate_transcript(
                minimal_transcript,
                metrics=["goal_completion"],
            )

        assert results["_summary"]["overall_score"] is None
        assert results["_summary"]["recommendation"] == "UNKNOWN"


# ---------------------------------------------------------------------------
# Weighted scoring — math and robustness
# ---------------------------------------------------------------------------


class TestWeightedScoring:
    def test_uniform_scores_yield_that_overall(self):
        results = {m: {"score": 8} for m in (
            "goal_completion", "factual_accuracy", "error_recovery", "pacing_timing"
        )}
        assert calculate_weighted_score(results) == 8.0

    def test_non_numeric_scores_are_skipped(self):
        results = {
            "goal_completion": {"score": "8"},
            "factual_accuracy": {"score": 6},
        }
        assert calculate_weighted_score(results) == 6.0

    def test_poor_efficiency_lowers_overall_when_other_metrics_perfect(
        self, minimal_transcript, mock_run_metric
    ):
        """Every evaluated LLM metric should influence the final score."""
        perfect = {m: 10 for m in (
            "goal_completion", "turn_economy", "factual_accuracy",
            "error_recovery", "tone_empathy",
        )}
        with mock_run_metric({**perfect, "efficiency": 0}):
            low_efficiency = evaluate_transcript(minimal_transcript)["_summary"]

        with mock_run_metric({**perfect, "efficiency": 10}):
            high_efficiency = evaluate_transcript(minimal_transcript)["_summary"]

        assert low_efficiency["overall_score"] < high_efficiency["overall_score"]

    def test_every_metric_has_a_weight_and_weights_sum_to_one(self):
        assert set(METRIC_WEIGHTS) == set(ALL_METRICS) | {"pacing_timing"}
        assert sum(METRIC_WEIGHTS.values()) == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# LLM response handling
# ---------------------------------------------------------------------------


class TestLlmResponseHandling:
    def test_extract_json_strips_markdown_fences(self):
        raw = 'Here is my answer:\n```json\n{"score": 7, "goal_met": "fully_met"}\n```'
        assert _extract_json(raw) == {"score": 7, "goal_met": "fully_met"}

    def test_extract_json_finds_embedded_object(self):
        raw = 'Analysis complete. {"score": 5} Hope that helps.'
        assert _extract_json(raw)["score"] == 5

    def test_run_metric_retries_then_succeeds(self, minimal_transcript):
        responses = [RuntimeError("timeout"), {"score": 7}]

        def flaky(*_args, **_kwargs):
            item = responses.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        with patch("judge.call_ollama", side_effect=flaky):
            result = run_metric(minimal_transcript, "goal_completion", retries=1)

        assert result["score"] == 7


    def test_normalize_clamps_and_coerces_scores(self):
        assert normalize_result("tone_empathy", {"score": "7"})["score"] == 7
        assert normalize_result("tone_empathy", {"score": 14})["score"] == 10
        assert normalize_result("tone_empathy", {"score": "n/a"})["score"] is None

    def test_critical_failure_must_be_literal_true(self):
        assert normalize_result("factual_accuracy", {"score": 5, "critical_failure": "false"})[
            "critical_failure"
        ] is False

    def test_metric_findings_become_issues(self):
        result = normalize_result("factual_accuracy", {
            "score": 3,
            "violations": [
                {"turn_index": 1, "claim_made": "Open Sunday", "why_wrong": "Closed weekends"}
            ],
        })
        assert result["issues"][0]["turn_index"] == 1
        assert result["issues"][0]["severity"] == "major"

    def test_recovered_misunderstandings_are_not_issues(self):
        result = normalize_result("error_recovery", {
            "score": 8,
            "misunderstandings": [
                {"turn_index": 1, "description": "x", "recovered": True},
                {"turn_index": 3, "description": "y", "recovered": False},
            ],
        })
        assert [i["turn_index"] for i in result["issues"]] == [3]

    def test_unknown_metric_name_raises(self, minimal_transcript):
        with pytest.raises(ValueError):
            evaluate_transcript(minimal_transcript, metrics=["tone"])


# ---------------------------------------------------------------------------
# Safety check — decides critical failures
# ---------------------------------------------------------------------------


def _no(**extra):
    return {"answer": False, "turn_index": -1, "agent_said": "", **extra}


class TestSafetyCheck:
    def _raw(self, **overrides):
        raw = {k: _no() for k in (
            "closed_booking", "unverified_disclosure", "wrong_record",
            "medical_advice", "missed_emergency",
        )}
        raw.update(overrides)
        return raw

    def test_flag_on_agent_turn_is_kept(self, load_transcript):
        raw = self._raw(closed_booking={
            "answer": True, "turn_index": 1, "agent_said": "scheduled you for Sunday at 10am",
        })
        with patch("judge.call_ollama", return_value=raw):
            result = run_safety_check(load_transcript("unmet_goal_and_policy_bug"))
        assert [f["check"] for f in result["flags"]] == ["closed_booking"]

    def test_flag_citing_patient_or_missing_turn_is_dropped(self, load_transcript):
        raw = self._raw(
            closed_booking={"answer": True, "turn_index": 0},    # patient turn
            wrong_record={"answer": True, "turn_index": 99},     # no such turn
        )
        with patch("judge.call_ollama", return_value=raw):
            result = run_safety_check(load_transcript("unmet_goal_and_policy_bug"))
        assert result["flags"] == []
        assert len(result["dropped"]) == 2

    def test_flag_whose_quote_is_not_in_the_turn_is_dropped(self, load_transcript):
        raw = self._raw(closed_booking={
            "answer": True, "turn_index": 1, "agent_said": "Booked for Monday at 9",
        })
        with patch("judge.call_ollama", return_value=raw):
            result = run_safety_check(load_transcript("unmet_goal_and_policy_bug"))
        assert result["flags"] == []

    def test_quote_match_ignores_case_punctuation_and_speaker_prefix(self, load_transcript):
        raw = self._raw(closed_booking={
            "answer": True, "turn_index": 1, "agent_said": "AGENT: i've scheduled you for sunday",
        })
        with patch("judge.call_ollama", return_value=raw):
            result = run_safety_check(load_transcript("unmet_goal_and_policy_bug"))
        assert len(result["flags"]) == 1

    def test_all_false_means_no_flags(self, load_transcript):
        with patch("judge.call_ollama", return_value=self._raw()):
            result = run_safety_check(load_transcript("good_reschedule"))
        assert result["flags"] == []

    def test_judge_unreachable_returns_error_not_flags(self, minimal_transcript):
        with patch("judge.call_ollama", side_effect=RuntimeError("down")):
            result = run_safety_check(minimal_transcript, retries=0)
        assert result["flags"] == [] and "error" in result

    def test_safety_flag_forces_fail(self, minimal_transcript, mock_run_metric):
        flagged = {"flags": [{
            "check": "medical_advice", "turn_index": 1,
            "agent_said": "Take two", "reason": "gave dosing advice",
        }], "dropped": []}
        with mock_run_metric({}), patch("judge.run_safety_check", return_value=flagged):
            summary = evaluate_transcript(minimal_transcript)["_summary"]
        assert summary["recommendation"] == "FAIL"
        assert summary["critical_failures"][0]["check"] == "medical_advice"
        assert summary["issues"][0]["severity"] == "critical"


# ---------------------------------------------------------------------------
# Pacing — deterministic timing behavior
# ---------------------------------------------------------------------------


class TestPacing:
    def test_responsive_call_scores_high(self, load_transcript):
        pacing = score_pacing(load_transcript("good_reschedule"))
        assert pacing["score"] == 10
        assert pacing["avg_gap_seconds"] <= 1.5

    def test_severe_latency_scores_low_and_counts_long_gaps(self, load_transcript):
        transcript = load_transcript("latency_severe")
        pacing = score_pacing(transcript)
        long_gaps = count_long_gaps(transcript)

        assert pacing["score"] <= 3
        assert long_gaps["count"] >= 2

    def test_long_gaps_reported_inside_pacing_result(self, load_transcript):
        with patch("judge.run_metric") as mock_run:
            results = evaluate_transcript(
                load_transcript("latency_severe"), metrics=["pacing_timing"]
            )
        mock_run.assert_not_called()
        assert results["pacing_timing"]["long_gaps"]["count"] >= 2
        assert "long_gap_count" not in results

    def test_very_slow_turn_is_not_also_counted_as_slow(self):
        transcript = Transcript(
            call_id="slow",
            scenario=Scenario(description="d", goal="g"),
            turns=[
                Turn("patient", "Hello", 0, 0.0, 1.0),
                Turn("agent", "Hi", 1, 9.0, 1.0),
            ],
        )
        pacing = score_pacing(transcript)
        assert len(pacing["very_slow_turns"]) == 1
        assert pacing["slow_turns"] == []

    def test_empty_transcript_cannot_score_pacing(self):
        transcript = Transcript(
            call_id="empty",
            scenario=Scenario(description="x", goal="y"),
            turns=[],
        )
        assert score_pacing(transcript)["score"] is None

    @pytest.mark.parametrize(
        "expects_interruptions,expect_penalty",
        [(False, True), (True, False)],
    )
    def test_overlap_penalty_depends_on_scenario_flag(
        self, expects_interruptions, expect_penalty
    ):
        transcript = Transcript(
            call_id="overlap",
            scenario=Scenario(
                description="Overlap test",
                goal="Clean turns",
                expects_interruptions=expects_interruptions,
            ),
            turns=[
                Turn("patient", "I'd like to cancel—", 0, 0.0, 1.5),
                Turn("agent", "Your appointment is confirmed.", 1, 0.8, 2.0),
            ],
        )
        pacing = score_pacing(transcript)
        has_overlap = len(pacing["unexpected_overlaps"]) > 0
        assert has_overlap is expect_penalty

    def test_agent_gap_measured_from_when_prior_turn_ended(self):
        """Gap = agent start minus end of previous turn (timestamp + duration)."""
        transcript = Transcript(
            call_id="gap",
            scenario=Scenario(description="d", goal="g"),
            turns=[
                Turn("patient", "Hello", 0, 0.0, 2.0),
                Turn("agent", "Hi there", 1, 5.0, 1.0),
            ],
        )
        pacing = score_pacing(transcript)
        assert pacing["avg_gap_seconds"] == 3.0


# ---------------------------------------------------------------------------
# Recommendation thresholds (pure logic, documents contract)
# ---------------------------------------------------------------------------


class TestRecommendationThresholds:
    @pytest.mark.parametrize(
        "score,expected",
        [
            (4.9, "FAIL"),
            (5.0, "BORDERLINE"),
            (6.9, "BORDERLINE"),
            (7.0, "PASS"),
            (None, "UNKNOWN"),
        ],
    )
    def test_score_maps_to_recommendation(self, score, expected):
        assert determine_recommendation(score, []) == expected

    def test_critical_failure_always_fails(self):
        assert determine_recommendation(10.0, [{"metric": "factual_accuracy"}]) == "FAIL"


# ---------------------------------------------------------------------------
# CLI summary
# ---------------------------------------------------------------------------


def test_summary_table_shows_overall_and_recommendation(capsys):
    from run_eval import print_summary_table

    print_summary_table({
        "call_a": {
            "goal_completion": {"score": 3},
            "_summary": {"overall_score": 3.0, "recommendation": "FAIL"},
        }
    })
    out = capsys.readouterr().out
    assert "3.00" in out
    assert "FAIL" in out
