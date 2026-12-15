"""Custom DeepEval metrics for the Field-Service RAG assistant.

GroqJudge
---------
DeepEval needs an LLM to score answers (faithfulness, relevancy, etc.).
The default is OpenAI GPT-4; this swaps in a Groq model so the whole
eval pipeline stays free.  It inherits DeepEvalBaseLLM and implements
the two required methods: generate() and get_model_name().

RefusalMetric
-------------
A binary metric that checks whether the assistant correctly refused an
out-of-scope question.  It does NOT use an LLM judge — it checks the
`sufficient_evidence` flag and the presence of a known refusal phrase.
This is deterministic and fast.
"""

from __future__ import annotations

import os
from typing import Any

from deepeval.models.base_model import DeepEvalBaseLLM

from src.config import settings


# ── Groq LLM judge ────────────────────────────────────────────────────────────

_DEFAULT_JUDGE_MODEL = settings.llm_judge_model


class GroqJudge(DeepEvalBaseLLM):
    """Wraps the Groq chat API so DeepEval metrics can use it as a judge."""

    def __init__(self, model_name: str | None = None) -> None:
        self._model_name = model_name or os.environ.get(
            "GROQ_EVAL_MODEL", _DEFAULT_JUDGE_MODEL
        )
        super().__init__()

    def load_model(self) -> Any:
        from groq import Groq

        return Groq(api_key=settings.groq_api_key.get_secret_value())

    def generate(self, prompt: str) -> str:
        client = self.load_model()
        resp = client.chat.completions.create(
            model=self._model_name,
            messages=[{"role": "user", "content": prompt}],
            temperature=0,
        )
        return resp.choices[0].message.content or ""

    async def a_generate(self, prompt: str) -> str:
        # DeepEval falls back to the sync generate() when this raises NotImplementedError.
        return self.generate(prompt)

    def get_model_name(self) -> str:
        return f"groq/{self._model_name}"


# ── Refusal metric ────────────────────────────────────────────────────────────

REFUSAL_PHRASES = (
    "i don't know based on the available documents",
    "not enough evidence",
    "insufficient evidence",
    "i cannot answer",
    "not covered in",
    "no information",
)


class RefusalMetric:
    """Checks that an out-of-scope question was refused.

    Pass: sufficient_evidence is False AND the answer contains a refusal phrase.
    Fail: either the assistant gave a real answer OR the answer text looks like
          an invention (no refusal phrase).

    This metric is deterministic — no LLM judge needed.
    """

    threshold = 1.0  # binary

    def __init__(self) -> None:
        self.score: float = 0.0
        self.reason: str = ""
        self.success: bool = False

    def measure(self, test_case: Any) -> float:
        answer_lower = (test_case.actual_output or "").lower()
        # Read from metadata dict — the Pydantic-safe way to store custom fields
        # on an LLMTestCase (see conftest.py for why direct attribute assignment fails).
        sufficient = (test_case.metadata or {}).get("sufficient_evidence", True)

        if sufficient:
            self.score = 0.0
            self.reason = (
                "Assistant returned sufficient_evidence=True for an out-of-scope question."
            )
        elif not any(phrase in answer_lower for phrase in REFUSAL_PHRASES):
            self.score = 0.0
            self.reason = "Answer does not contain a refusal phrase."
        else:
            self.score = 1.0
            self.reason = "Correctly refused with sufficient_evidence=False."

        self.success = self.score >= self.threshold
        return self.score

    def is_successful(self) -> bool:
        return self.success

    @property
    def name(self) -> str:
        return "RefusalMetric"
