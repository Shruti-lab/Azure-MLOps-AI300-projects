"""Prometheus exporter that publishes the latest DeepEval run as metrics.

Why this exists
---------------
`deepeval test run` uploads results to the Confident AI dashboard. This exporter
pulls the latest completed run back out and exposes it on /metrics so Grafana can
chart eval quality next to the API's SLO metrics (latency, refusals, retrieval).

Sources (EVAL_EXPORTER_SOURCE)
------------------------------
confident  Confident AI REST API (GET /v2/test-runs). Requires a trial/paid plan.
local      The file DeepEval writes after every run: .deepeval/.latest_run_full.json
auto       (default) try Confident first, fall back to the local file on any failure.

Run locally
-----------
    python monitoring/eval_exporter.py      # then: curl http://127.0.0.1:9101/metrics

Config comes from environment variables (see ExporterSettings). The API key is read
from CONFIDENT_API_KEY and is never logged.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Literal

import httpx
from prometheus_client import REGISTRY, start_http_server
from prometheus_client.core import GaugeMetricFamily
from prometheus_client.registry import Collector
from pydantic import BaseModel, Field, SecretStr, ValidationError, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s"
)
logger = logging.getLogger("eval_exporter")

HTTP_TIMEOUT_SECONDS = 5.0  # below Prometheus' default 10s scrape timeout


# ── configuration (boundary: environment) ──────────────────────────────────────
class ExporterSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="EVAL_EXPORTER_", extra="ignore", populate_by_name=True
    )

    source: Literal["auto", "confident", "local"] = "auto"
    local_run_file: Path = Path(".deepeval/.latest_run_full.json")
    refresh_seconds: int = Field(default=60, ge=5)
    host: str = "127.0.0.1"
    port: int = Field(default=9101, ge=1, le=65535)
    # US: https://api.confident-ai.com   EU: https://eu.api.confident-ai.com
    confident_base_url: str = "https://api.confident-ai.com"
    # Not prefixed: shared with `deepeval` itself.
    confident_api_key: SecretStr | None = Field(
        default=None, validation_alias="CONFIDENT_API_KEY"
    )

    @field_validator("confident_base_url")
    @classmethod
    def _https_only(cls, v: str) -> str:
        if not v.startswith("https://"):
            raise ValueError("confident_base_url must use https://")
        return v.rstrip("/")


# ── external data shapes (boundary: files / third-party API) ───────────────────
class _MetricScores(BaseModel):
    """Same shape in the Confident API and in DeepEval's local run file."""

    metric: str
    scores: list[float | None] = []
    passes: int = 0
    fails: int = 0
    errors: int = 0


class _ConfidentRun(BaseModel):
    createdAt: datetime
    testsPassed: int
    testsFailed: int
    runDuration: float | None = None
    metricsScores: list[_MetricScores] = []


class _ConfidentRunList(BaseModel):
    testRuns: list[_ConfidentRun]


class _ConfidentResponse(BaseModel):
    success: bool
    data: _ConfidentRunList


class _LocalRun(BaseModel):
    testPassed: int
    testFailed: int
    runDuration: float | None = None
    metricsScores: list[_MetricScores] = []


# ── internal, already-validated data ───────────────────────────────────────────
@dataclass
class MetricStat:
    name: str
    avg_score: float | None
    pass_ratio: float | None
    errors: int


@dataclass
class EvalSnapshot:
    source: str
    created_at: float  # unix seconds
    passed: int
    failed: int
    duration: float | None
    metrics: list[MetricStat]


def _ratio(num: int, den: int) -> float | None:
    return num / den if den else None


def _to_stats(scores: list[_MetricScores]) -> list[MetricStat]:
    stats = []
    for m in scores:
        valid = [s for s in m.scores if s is not None]
        stats.append(
            MetricStat(
                name=m.metric,
                avg_score=sum(valid) / len(valid) if valid else None,
                pass_ratio=_ratio(m.passes, m.passes + m.fails),
                errors=m.errors,
            )
        )
    return stats


# ── sources ────────────────────────────────────────────────────────────────────
def fetch_confident(cfg: ExporterSettings) -> EvalSnapshot:
    api_key = cfg.confident_api_key.get_secret_value() if cfg.confident_api_key else ""
    if not api_key:  # compose passes an empty string when the variable is unset
        raise RuntimeError("CONFIDENT_API_KEY is not set")
    resp = httpx.get(
        f"{cfg.confident_base_url}/v2/test-runs",
        params={"status": "COMPLETED", "pageSize": 1},
        headers={"DEEPEVAL_API_KEY": api_key},
        timeout=HTTP_TIMEOUT_SECONDS,
    )
    resp.raise_for_status()
    body = _ConfidentResponse.model_validate(resp.json())
    if not body.data.testRuns:
        raise RuntimeError("no completed test runs on Confident AI")
    run = body.data.testRuns[0]
    return EvalSnapshot(
        source="confident",
        created_at=run.createdAt.timestamp(),
        passed=run.testsPassed,
        failed=run.testsFailed,
        duration=run.runDuration,
        metrics=_to_stats(run.metricsScores),
    )


def fetch_local(cfg: ExporterSettings) -> EvalSnapshot:
    path = cfg.local_run_file
    run = _LocalRun.model_validate_json(path.read_text(encoding="utf-8"))
    return EvalSnapshot(
        source="local",
        created_at=path.stat().st_mtime,
        passed=run.testPassed,
        failed=run.testFailed,
        duration=run.runDuration,
        metrics=_to_stats(run.metricsScores),
    )


def load_snapshot(cfg: ExporterSettings) -> EvalSnapshot | None:
    """Return the newest snapshot, or None when every allowed source failed."""
    fetchers = {
        "confident": [fetch_confident],
        "local": [fetch_local],
        "auto": [fetch_confident, fetch_local],
    }[cfg.source]
    for fetch in fetchers:
        try:
            return fetch(cfg)
        except (httpx.HTTPError, OSError, ValidationError, RuntimeError) as exc:
            # Log the exception type only: messages can echo URLs or payloads.
            logger.warning(
                "eval source failed source=%s error=%s",
                fetch.__name__,
                type(exc).__name__,
            )
    return None


# ── Prometheus collector ───────────────────────────────────────────────────────
class EvalCollector(Collector):
    """Serves a cached snapshot; refreshes at most once per refresh_seconds."""

    def __init__(self, cfg: ExporterSettings) -> None:
        self._cfg = cfg
        self._lock = threading.Lock()
        self._snapshot: EvalSnapshot | None = None
        self._ok = False
        self._fetched_at = 0.0

    def _refresh_if_stale(self) -> None:
        with self._lock:
            if time.monotonic() - self._fetched_at < self._cfg.refresh_seconds:
                return
            snap = load_snapshot(self._cfg)
            self._fetched_at = time.monotonic()
            self._ok = snap is not None
            if snap is not None:
                self._snapshot = snap  # keep the last good snapshot on failure

    def collect(self) -> Iterable[GaugeMetricFamily]:
        self._refresh_if_stale()
        up = GaugeMetricFamily(
            "rag_eval_exporter_up", "1 if the last refresh of the eval source worked"
        )
        up.add_metric([], 1.0 if self._ok else 0.0)
        yield up

        snap = self._snapshot
        if snap is None:
            return

        info = GaugeMetricFamily(
            "rag_eval_source_info",
            "Where the eval numbers came from",
            labels=["source"],
        )
        info.add_metric([snap.source], 1.0)
        yield info

        last_run = GaugeMetricFamily(
            "rag_eval_last_run_timestamp_seconds", "Unix time of the latest eval run"
        )
        last_run.add_metric([], snap.created_at)
        yield last_run

        tests = GaugeMetricFamily(
            "rag_eval_tests", "Test cases in the latest eval run", labels=["result"]
        )
        tests.add_metric(["passed"], snap.passed)
        tests.add_metric(["failed"], snap.failed)
        yield tests

        ratio = _ratio(snap.passed, snap.passed + snap.failed)
        if ratio is not None:
            pass_ratio = GaugeMetricFamily(
                "rag_eval_pass_ratio", "Share of test cases that passed (0-1)"
            )
            pass_ratio.add_metric([], ratio)
            yield pass_ratio

        if snap.duration is not None:
            duration = GaugeMetricFamily(
                "rag_eval_run_duration_seconds",
                "Wall-clock time of the latest eval run",
            )
            duration.add_metric([], snap.duration)
            yield duration

        score = GaugeMetricFamily(
            "rag_eval_metric_score_avg",
            "Mean score per DeepEval metric in the latest run",
            labels=["metric"],
        )
        m_ratio = GaugeMetricFamily(
            "rag_eval_metric_pass_ratio",
            "Share of test cases passing each metric (0-1)",
            labels=["metric"],
        )
        errors = GaugeMetricFamily(
            "rag_eval_metric_errors",
            "Test cases where the metric errored (judge failure, timeout)",
            labels=["metric"],
        )
        for m in snap.metrics:
            if m.avg_score is not None:
                score.add_metric([m.name], m.avg_score)
            if m.pass_ratio is not None:
                m_ratio.add_metric([m.name], m.pass_ratio)
            errors.add_metric([m.name], m.errors)
        yield score
        yield m_ratio
        yield errors


def main() -> None:
    cfg = ExporterSettings()
    REGISTRY.register(EvalCollector(cfg))
    start_http_server(cfg.port, addr=cfg.host)
    logger.info(
        "eval exporter listening host=%s port=%s source=%s",
        cfg.host,
        cfg.port,
        cfg.source,
    )
    threading.Event().wait()


if __name__ == "__main__":
    main()
