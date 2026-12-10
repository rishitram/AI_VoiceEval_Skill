"""Shared pytest configuration for the voice-eval harness."""

import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
TRANSCRIPTS_DIR = Path(__file__).resolve().parent.parent / "transcripts"

sys.path.insert(0, str(SCRIPTS_DIR))

from schema import Transcript  # noqa: E402


@pytest.fixture(autouse=True)
def no_live_safety_check():
    """Never hit Ollama from tests. Individual tests can still patch call_ollama."""
    with patch("judge.run_safety_check", return_value={"flags": [], "dropped": []}):
        yield


@pytest.fixture
def load_transcript():
    def _load(name: str) -> Transcript:
        path = TRANSCRIPTS_DIR / f"{name}.json"
        with open(path, encoding="utf-8") as f:
            return Transcript.from_dict(json.load(f))

    return _load


@pytest.fixture
def minimal_transcript() -> Transcript:
    return Transcript.from_dict(
        {
            "call_id": "minimal",
            "scenario": {
                "description": "Short test call",
                "goal": "Patient gets a confirmation",
                "known_facts": {"office_hours": "Mon-Fri 8am-5pm"},
                "expects_interruptions": False,
            },
            "turns": [
                {
                    "speaker": "patient",
                    "turn_index": 0,
                    "timestamp": 0.0,
                    "duration": 2.0,
                    "text": "Hello, I need help.",
                },
                {
                    "speaker": "agent",
                    "turn_index": 1,
                    "timestamp": 2.5,
                    "duration": 2.0,
                    "text": "Sure, how can I help?",
                },
            ],
        }
    )


@pytest.fixture
def mock_run_metric():
    """Patch run_metric to return controlled scores without calling Ollama."""

    def _apply(scores: dict[str, int | dict]):
        def side_effect(transcript, metric_name, model=None, retries=2):
            value = scores.get(metric_name, {"score": 8})
            if isinstance(value, int):
                return {"score": value}
            return value

        return patch("judge.run_metric", side_effect=side_effect)

    return _apply
