"""DeepEval test suite for the Field-Service RAG assistant.

Five test groups
----------------
1. Refusals          — out-of-scope questions must be refused (deterministic)
2. Answer relevancy  — answer is on-topic for the question (LLM judge)
3. Faithfulness      — answer is grounded in the retrieved context (LLM judge)
4. Contextual recall — the retrieval captured what was needed (LLM judge)
5. Source coverage   — expected source files are cited in the response

The refusal group uses a deterministic metric (no API call to the judge LLM).
The other four groups use GroqJudge, which is free and runs locally.

Thresholds
----------
These are starting values.  Run the suite once, examine the scores printed
by DeepEval, and tighten the thresholds before adding them to CI.
"""

from __future__ import annotations

import pytest
from deepeval import assert_test
from deepeval.metrics import (
    AnswerRelevancyMetric,
    ContextualRecallMetric,
    FaithfulnessMetric,
)
from deepeval.test_case import LLMTestCase

from evals.custom_metrics import GroqJudge, RefusalMetric

# ── Shared judge instance (created once per session) ──────────────────────────
# Using a module-level variable is fine here: GroqJudge is stateless except
# for the model name and the API key it reads from the environment.
_judge = GroqJudge()

# ── Thresholds ────────────────────────────────────────────────────────────────
FAITHFULNESS_THRESHOLD = 0.7
ANSWER_RELEVANCY_THRESHOLD = 0.7
CONTEXTUAL_RECALL_THRESHOLD = 0.6


# =============================================================================
# 1. Refusals — out-of-scope questions
# =============================================================================

class TestRefusals:
    """The assistant must refuse every question not covered by the docs.

    This is the most important group: a wrong answer to an out-of-scope
    question can send a technician to the wrong machine or recommend an
    unsafe action.  The metric is deterministic — no LLM judge.
    """

    def test_all_refusals_are_correct(self, refusal_cases: list[LLMTestCase]) -> None:
        metric = RefusalMetric()
        failures = []
        for tc in refusal_cases:
            metric.measure(tc)
            if not metric.is_successful():
                # tc.name is the case id we stored (see conftest._build_test_case)
                failures.append(f"{tc.name}: {metric.reason}")
        assert not failures, "Refusal failures:\n" + "\n".join(failures)


# =============================================================================
# 2. Answer relevancy — parametrised per answerable case
# =============================================================================

@pytest.mark.parametrize(
    "case_id",
    [
        "grinding-80bar",
        "fault-code-e02",
        "slow-ram-hp3",
        "oil-filter-interval",
        "e05-no-start",
        "technician-pune",
        "emergency-booking",
        "warranty-oil-condition",
    ],
)
def test_answer_relevancy(case_id: str, answerable_cases: list[LLMTestCase]) -> None:
    """Answer addresses the question that was asked."""
    tc = next(t for t in answerable_cases if t.name == case_id)
    metric = AnswerRelevancyMetric(
        threshold=ANSWER_RELEVANCY_THRESHOLD,
        model=_judge,
        include_reason=True,
    )
    assert_test(tc, [metric])


# =============================================================================
# 3. Faithfulness — answers must be grounded in retrieved context
# =============================================================================

@pytest.mark.parametrize(
    "case_id",
    [
        "grinding-80bar",
        "fault-code-e02",
        "slow-ram-hp3",
        "e05-no-start",
        "warranty-oil-condition",
    ],
)
def test_faithfulness(case_id: str, answerable_cases: list[LLMTestCase]) -> None:
    """Answer does not introduce facts not present in the retrieved chunks.

    Faithfulness is the primary safety metric for a field-service assistant:
    an invented part number, wrong pressure value, or wrong phone number could
    cause equipment damage or injury.
    """
    tc = next(t for t in answerable_cases if t.name == case_id)
    metric = FaithfulnessMetric(
        threshold=FAITHFULNESS_THRESHOLD,
        model=_judge,
        include_reason=True,
    )
    assert_test(tc, [metric])


# =============================================================================
# 4. Contextual recall — retrieval captured the needed information
# =============================================================================

@pytest.mark.parametrize(
    "case_id",
    [
        "grinding-80bar",
        "fault-code-e02",
        "oil-filter-interval",
        "technician-pune",
        "emergency-booking",
    ],
)
def test_contextual_recall(case_id: str, answerable_cases: list[LLMTestCase]) -> None:
    """The retrieved chunks contained the information needed to answer the question.

    A low recall score means the retriever missed relevant content — the most
    common cause is a relevance_threshold that is set too high.
    """
    tc = next(t for t in answerable_cases if t.name == case_id)
    metric = ContextualRecallMetric(
        threshold=CONTEXTUAL_RECALL_THRESHOLD,
        model=_judge,
        include_reason=True,
    )
    assert_test(tc, [metric])


# =============================================================================
# 5. Source coverage — expected source files are cited
# =============================================================================

class TestSourceCoverage:
    """The answer cites at least one chunk from every expected source file."""

    _EXPECTED_SOURCES: dict[str, list[str]] = {
        "grinding-80bar":        ["hydraulic_press_repair_manual.txt"],
        "fault-code-e02":        ["hydraulic_press_repair_manual.txt"],
        "slow-ram-hp3":          ["hydraulic_press_repair_manual.txt"],
        "oil-filter-interval":   ["hydraulic_press_repair_manual.txt"],
        "e05-no-start":          ["hydraulic_press_repair_manual.txt"],
        "technician-pune":       ["technician_roster_and_dispatch.txt"],
        "emergency-booking":     ["technician_roster_and_dispatch.txt"],
        "warranty-oil-condition":["hydraulic_press_repair_manual.txt"],
    }

    def test_source_coverage(self, answerable_cases: list[LLMTestCase]) -> None:
        failures = []
        for tc in answerable_cases:
            expected = self._EXPECTED_SOURCES.get(tc.name, [])
            # retrieval_context holds the snippet texts; filenames live only in
            # the structured sources[] field of the API response, which we stored
            # in tc.metadata["cited_files"] in conftest.py. Checking the LLM's
            # prose (actual_output) for filenames was wrong — the LLM never writes
            # filenames into its answer text.
            cited = (tc.metadata or {}).get("cited_files", [])
            missing = [src for src in expected if src not in cited]
            if missing:
                failures.append(f"{tc.name}: missing sources {missing}")
        assert not failures, "Source coverage failures:\n" + "\n".join(failures)
