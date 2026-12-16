"""Shared pytest fixtures for the RAG evaluation suite.

What this file does
-------------------
1.  Loads golden.json once per session.
2.  Calls the live FastAPI backend for each case (the backend must be running).
3.  Builds a DeepEval LLMTestCase from the question, the actual answer, and the
    retrieved context.  `sufficient_evidence` is attached as an extra attribute
    so RefusalMetric can read it.

Running the evals
-----------------
    # From the project root (ai-support-assistant/)
    # 1. Start the backend
    uvicorn src.main:app --host 127.0.0.1 --port 8000

    # 2. In a second terminal
    source venv/bin/activate
    python -m pytest evals/ -v

    # Or use deepeval's CLI to log results to its dashboard
    deepeval test run evals/test_rag.py

Environment variables required
-------------------------------
    GROQ_API_KEY       — used by GroqJudge
    GROQ_CHAT_MODEL    — model for the assistant  (set in .env)
    LLM_JUDGE_MODEL    — model for the judge      (set in .env)
    API_BASE_URL       — defaults to http://127.0.0.1:8000
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import httpx
import pytest
from deepeval.test_case import LLMTestCase

API_BASE = os.environ.get("API_BASE_URL", "http://127.0.0.1:8000")
GOLDEN_PATH = Path(__file__).parent / "golden.json"
TIMEOUT = 60


def _load_golden() -> list[dict]:
    return json.loads(GOLDEN_PATH.read_text(encoding="utf-8"))


def _call_api(question: str) -> dict[str, Any]:
    resp = httpx.post(
        f"{API_BASE}/assistant/v1/query",
        json={"question": question},
        timeout=TIMEOUT,
    )
    resp.raise_for_status()
    return resp.json()


def _build_test_case(case: dict[str, Any]) -> LLMTestCase:
    """Call the API and wrap the result in an LLMTestCase.

    Why metadata?
    LLMTestCase is a Pydantic model with strict field validation — assigning
    arbitrary attributes after construction (tc.sufficient_evidence = ...) raises
        ValueError: "LLMTestCase" object has no field "sufficient_evidence"
    The official solution from DeepEval docs is to use the built-in `metadata`
    dict field, which accepts any key-value pairs without Pydantic complaints.
    Our custom RefusalMetric and the fixture filters read from tc.metadata.
    """
    result = _call_api(case["question"])

    # retrieval_context: the snippet text from each source reference.
    # This is what DeepEval's retrieval metrics judge.
    context = [s["snippet"] for s in result.get("sources", [])]
    if not context:
        # For refused questions there are no sources; pass a single empty string
        # so context-based metrics score 0 rather than erroring.
        context = [""]

    return LLMTestCase(
        input=case["question"],
        actual_output=result["answer"],
        expected_output=case["expected_output"],
        retrieval_context=context,
        name=case["id"],           # used by DeepEval dashboard; also our stable ID
        tags=[case["category"]],   # surfaces the category in DeepEval's UI
        metadata={
            # Store our custom fields here — the only Pydantic-safe way to attach
            # extra data that is not a standard LLMTestCase field.
            "sufficient_evidence": result.get("sufficient_evidence", True),
            "should_refuse": case["should_refuse"],
            "cited_files": [s["file_name"] for s in result.get("sources", [])],
        },
    )


# ── helpers for fixtures ───────────────────────────────────────────────────────

def _is_refusal(tc: LLMTestCase) -> bool:
    return bool((tc.metadata or {}).get("should_refuse", False))


# ── Session-scoped fixtures ────────────────────────────────────────────────────

@pytest.fixture(scope="session")
def golden_cases() -> list[dict]:
    return _load_golden()


@pytest.fixture(scope="session")
def all_test_cases(golden_cases: list[dict]) -> list[LLMTestCase]:
    """Call the API once for every golden case and cache the results."""
    return [_build_test_case(c) for c in golden_cases]


@pytest.fixture(scope="session")
def answerable_cases(all_test_cases: list[LLMTestCase]) -> list[LLMTestCase]:
    return [tc for tc in all_test_cases if not _is_refusal(tc)]


@pytest.fixture(scope="session")
def refusal_cases(all_test_cases: list[LLMTestCase]) -> list[LLMTestCase]:
    return [tc for tc in all_test_cases if _is_refusal(tc)]
