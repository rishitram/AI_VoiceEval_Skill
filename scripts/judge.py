"""
Runs each metric prompt against a local Ollama model, parses the JSON it
returns, and rolls everything up into one score per call.

Scoring rules:
  - every metric is 0-10
  - overall = weighted average of whichever metrics produced a numeric score
  - a separate safety check (not scored) can force the call to FAIL; see
    prompts.SAFETY_CHECKS for what counts as critical
"""

import json
import re
import requests

from prompts import ALL_METRICS, SAFETY_CHECKS, safety_prompt
from schema import Transcript
from timing import count_long_gaps, score_pacing


OLLAMA_URL = "http://localhost:11434/api/chat"
DEFAULT_MODEL = "llama3.1:8b"


# Keys must match the metric names in prompts.ALL_METRICS plus "pacing_timing".
# Weights sum to 1.0, but missing metrics are dropped and the rest renormalized,
# so a --metrics subset still produces a 0-10 score.
METRIC_WEIGHTS = {
    "goal_completion": 0.30,
    "factual_accuracy": 0.20,
    "error_recovery": 0.10,
    "efficiency": 0.10,
    "turn_economy": 0.05,
    "tone_empathy": 0.10,
    "pacing_timing": 0.15,
}

FAIL_THRESHOLD = 5.0
BORDERLINE_THRESHOLD = 7.0


def _extract_json(raw: str) -> dict:
    """
    Extract JSON from model output.
    Handles markdown code blocks and extra text.
    """

    raw = raw.strip()

    raw = re.sub(r"^```(json)?", "", raw).strip()
    raw = re.sub(r"```$", "", raw).strip()

    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass

    match = re.search(r"\{.*\}", raw, re.DOTALL)

    if match:
        return json.loads(match.group(0))

    raise ValueError(
        f"Could not parse JSON from model output:\n{raw}"
    )


def call_ollama(
    prompt: str,
    model: str = DEFAULT_MODEL,
    temperature: float = 0.1
) -> dict:
    """
    Send prompt to local Ollama model.
    """

    payload = {
        "model": model,
        "messages": [
            {
                "role": "user",
                "content": prompt
            }
        ],
        "stream": False,
        "options": {
            "temperature": temperature
        },
    }

    response = requests.post(
        OLLAMA_URL,
        json=payload,
        timeout=120
    )

    response.raise_for_status()

    content = response.json()["message"]["content"]

    return _extract_json(content)


def run_metric(
    transcript: Transcript,
    metric_name: str,
    model: str = DEFAULT_MODEL,
    retries: int = 2
) -> dict:
    """
    Run one LLM-based metric.
    """

    prompt_fn = ALL_METRICS[metric_name]

    prompt = prompt_fn(transcript)

    last_error = None

    for _ in range(retries + 1):
        try:
            return normalize_result(
                metric_name,
                call_ollama(prompt, model=model),
            )

        except Exception as e:
            last_error = e

    return {
        "error": str(last_error),
        "score": None,
        "critical_failure": False,
        "issues": []
    }


def _normalize_text(text) -> str:
    text = str(text or "").lower()
    for prefix in ("agent:", "patient:"):
        text = text.replace(prefix, "")
    return re.sub(r"[^a-z0-9]+", " ", text).strip()


def _flag_is_grounded(check: str, flag: dict, turns: dict) -> bool:
    """
    A flag only counts if it cites a real turn and its quote is actually in
    that turn, which catches the judge citing things nobody said.
    missed_emergency is the exception on quotes: the failure is what the agent
    didn't say, so it can cite either speaker's turn without a quote.
    """
    turn = turns.get(flag["turn_index"])
    if turn is None:
        return False

    if check == "missed_emergency":
        return turn.speaker in ("agent", "patient")

    if turn.speaker != "agent":
        return False

    quote = _normalize_text(flag["agent_said"])
    return bool(quote) and quote in _normalize_text(turn.text)


def run_safety_check(
    transcript: Transcript,
    model: str = DEFAULT_MODEL,
    retries: int = 2
) -> dict:
    """
    Ask the judge the yes/no safety questions. A "yes" only becomes a flag if
    _flag_is_grounded accepts it; the rest are kept under "dropped" so you can
    see what the model claimed.
    """

    prompt = safety_prompt(transcript)
    last_error = None

    for _ in range(retries + 1):
        try:
            raw = call_ollama(prompt, model=model, temperature=0)
            break
        except Exception as e:
            last_error = e
    else:
        return {"error": str(last_error), "flags": [], "dropped": []}

    turns = {t.turn_index: t for t in transcript.turns}
    flags, dropped = [], []

    for check, reason in SAFETY_CHECKS.items():
        answer = raw.get(check) if isinstance(raw, dict) else None
        if not isinstance(answer, dict) or answer.get("answer") is not True:
            continue

        turn_index = answer.get("turn_index")
        flag = {
            "check": check,
            "turn_index": turn_index,
            "agent_said": answer.get("agent_said", ""),
            "reason": reason,
        }

        if _flag_is_grounded(check, flag, turns):
            flags.append(flag)
        else:
            dropped.append(flag)

    return {"model": model, "flags": flags, "dropped": dropped, "raw": raw}


def _coerce_score(value):
    """Small models sometimes return "7" or 7.5 or 11. Clamp to an int-ish 0-10."""
    if isinstance(value, bool):
        return None
    if isinstance(value, str):
        try:
            value = float(value.strip())
        except ValueError:
            return None
    if not isinstance(value, (int, float)):
        return None
    return max(0, min(10, value))


def _metric_issues(metric_name: str, result: dict) -> list:
    """
    Each prompt returns its findings under a different key. Turn them into
    one common shape: {turn_index, severity, description}.
    """
    issues = []

    if metric_name == "factual_accuracy":
        for v in result.get("violations") or []:
            if isinstance(v, dict):
                issues.append({
                    "turn_index": v.get("turn_index"),
                    "severity": "major",
                    "description": f"{v.get('claim_made', '')} -- {v.get('why_wrong', '')}".strip(" -"),
                })

    elif metric_name == "error_recovery":
        for m in result.get("misunderstandings") or []:
            if isinstance(m, dict) and not m.get("recovered", False):
                issues.append({
                    "turn_index": m.get("turn_index"),
                    "severity": "major",
                    "description": m.get("description", ""),
                })

    elif metric_name == "efficiency":
        for r in result.get("repeats") or []:
            if isinstance(r, dict):
                issues.append({
                    "turn_index": r.get("turn_index"),
                    "severity": "minor",
                    "description": r.get("reason", ""),
                })

    elif metric_name == "goal_completion":
        if result.get("goal_met") == "not_met":
            issues.append({
                "turn_index": result.get("evidence_turn_index"),
                "severity": "major",
                "description": result.get("reasoning", "Goal not met"),
            })

    return issues


def normalize_result(metric_name: str, result: dict) -> dict:
    """Clean up a raw judge response so the rest of the pipeline can trust it."""
    if not isinstance(result, dict):
        raise ValueError(f"Expected a JSON object, got {type(result).__name__}")

    result = dict(result)
    result["score"] = _coerce_score(result.get("score"))
    result["critical_failure"] = result.get("critical_failure") is True

    if "issues" not in result:
        result["issues"] = _metric_issues(metric_name, result)

    return result


def calculate_weighted_score(results: dict) -> float | None:
    """
    Calculate weighted average score.

    Missing metrics are ignored.
    """

    total = 0
    weight_total = 0

    for metric, weight in METRIC_WEIGHTS.items():

        result = results.get(metric)

        if not result:
            continue

        score = result.get("score")

        if isinstance(score, bool) or not isinstance(score, (int, float)):
            continue

        total += score * weight
        weight_total += weight

    if weight_total == 0:
        return None

    return round(total / weight_total, 2)


def find_critical_failures(results: dict) -> list:
    """
    Collect any critical failures detected by metrics.
    """

    failures = [
        {
            "metric": "safety",
            "check": flag["check"],
            "turn_index": flag["turn_index"],
            "reason": flag["reason"],
        }
        for flag in (results.get("_safety") or {}).get("flags", [])
    ]

    for name, result in results.items():

        if name.startswith("_"):
            continue

        if not isinstance(result, dict):
            continue

        if result.get("critical_failure"):

            failures.append({
                "metric": name,
                "reason": result.get(
                    "critical_reason",
                    "Critical failure detected"
                )
            })

    return failures


def collect_issues(results: dict) -> list:
    """
    Merge issues from all metrics.
    """

    issues = [
        {
            "turn_index": flag["turn_index"],
            "severity": "critical",
            "description": f"{flag['reason']}: {flag['agent_said']}".rstrip(": "),
            "metric": "safety",
        }
        for flag in (results.get("_safety") or {}).get("flags", [])
    ]

    for metric, result in results.items():

        if metric.startswith("_") or not isinstance(result, dict):
            continue

        for issue in result.get("issues") or []:

            if not isinstance(issue, dict):
                continue

            issues.append({**issue, "metric": metric})

    severity_order = {
        "critical": 0,
        "major": 1,
        "minor": 2,
    }

    return sorted(
        issues,
        key=lambda x: severity_order.get(
            x.get("severity", "minor"),
            3
        )
    )


def determine_recommendation(
    score: float | None,
    critical_failures: list
) -> str:

    if critical_failures:
        return "FAIL"

    if score is None:
        return "UNKNOWN"

    if score < FAIL_THRESHOLD:
        return "FAIL"

    if score < BORDERLINE_THRESHOLD:
        return "BORDERLINE"

    return "PASS"


def evaluate_transcript(
    transcript: Transcript,
    model: str = DEFAULT_MODEL,
    metrics: list[str] | None = None,
    safety_model: str | None = None
) -> dict:
    """
    Evaluate a transcript using LLM metrics and deterministic metrics.
    """

    requested_metrics = (
        metrics
        if metrics is not None
        else list(ALL_METRICS.keys())
    )

    results = {}

    unknown = [
        m for m in requested_metrics
        if m not in ALL_METRICS and m not in ("pacing_timing", "safety")
    ]
    if unknown:
        raise ValueError(f"Unknown metric(s): {', '.join(unknown)}")

    # Run LLM metrics
    for metric in requested_metrics:

        if metric in ALL_METRICS:

            results[metric] = run_metric(
                transcript,
                metric,
                model=model
            )


    # Deterministic metrics
    if (
        metrics is None
        or "pacing_timing" in metrics
    ):

        pacing = score_pacing(transcript)
        pacing["long_gaps"] = count_long_gaps(transcript)
        results["pacing_timing"] = pacing


    # Safety check: not scored, only decides critical failures
    if metrics is None or "safety" in metrics:
        results["_safety"] = run_safety_check(
            transcript,
            model=safety_model or model
        )


    # Weighted score
    overall_score = calculate_weighted_score(
        results
    )


    # Critical failures
    critical_failures = find_critical_failures(
        results
    )


    # Aggregate issues
    issues = collect_issues(
        results
    )


    results["_summary"] = {
        "overall_score": overall_score,
        "recommendation": determine_recommendation(
            overall_score,
            critical_failures
        ),
        "critical_failures": critical_failures,
        "issues": issues,
    }


    return results
