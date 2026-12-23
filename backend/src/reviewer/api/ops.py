"""Health, readiness and metrics.

Queue and run metrics are read from PostgreSQL at scrape time. That makes them correct
across API, dispatcher and worker processes, and across restarts.
"""

import hmac
from collections.abc import Iterable
from typing import Any

import redis
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from prometheus_client import CollectorRegistry, Counter, Histogram, generate_latest
from prometheus_client.core import GaugeMetricFamily, Metric
from prometheus_client.exposition import CONTENT_TYPE_LATEST
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from reviewer.config import Settings, get_settings
from reviewer.db import transaction

router = APIRouter()

registry = CollectorRegistry()
HTTP_REQUESTS = Counter(
    "reviewer_http_requests_total", "HTTP requests", ["method", "route", "status"],
    registry=registry,
)  # fmt: skip
HTTP_LATENCY = Histogram(
    "reviewer_http_request_seconds", "HTTP request time", ["route"], registry=registry
)


class DatabaseCollector:
    _GROUPED = (
        ("reviewer_runs", "Review runs by status", "status",
         "SELECT status, count(*) FROM review_runs GROUP BY 1"),
        ("reviewer_failed_runs_24h", "Runs that failed in the last day, by error", "error_code",
         "SELECT coalesce(error_code,'none'), count(*) FROM review_runs "
         "WHERE status='failed' AND finished_at > now() - interval '1 day' GROUP BY 1"),
        ("reviewer_findings", "Findings by placement", "placement",
         "SELECT placement, count(*) FROM findings GROUP BY 1"),
        ("reviewer_feedback", "Developer feedback by verdict", "verdict",
         "SELECT verdict, count(*) FROM feedback GROUP BY 1"),
        ("reviewer_webhook_events", "Webhook deliveries by outcome", "outcome",
         "SELECT outcome, count(*) FROM webhook_events GROUP BY 1"),
        ("reviewer_llm_tokens_24h", "Tokens used in the last day", "direction",
         "SELECT d, n FROM (SELECT coalesce(sum(input_tokens),0) i, coalesce(sum(output_tokens),0)"
         " o FROM llm_calls WHERE created_at > now() - interval '1 day') s, "
         "LATERAL (VALUES ('input', i), ('output', o)) v(d, n)"),
        ("reviewer_run_seconds_24h", "Time from creation to success in the last day", "quantile",
         "SELECT q::text, coalesce(percentile_cont(q) WITHIN GROUP "
         "(ORDER BY extract(epoch FROM finished_at - created_at)), 0) FROM review_runs, "
         "unnest(ARRAY[0.5, 0.95]::float8[]) q WHERE status='succeeded' "
         "AND finished_at > now() - interval '1 day' GROUP BY q"),
    )  # fmt: skip
    _SINGLE = (
        ("reviewer_outbox_unpublished", "Messages waiting to reach the queue",
         "SELECT count(*) FROM outbox_messages WHERE published_at IS NULL"),
        ("reviewer_outbox_overdue_seconds", "How late the oldest due message is",
         "SELECT coalesce(extract(epoch FROM now() - min(available_at)), 0) FROM outbox_messages "
         "WHERE published_at IS NULL AND available_at <= now()"),
        ("reviewer_expired_leases", "Running runs whose worker is presumed dead",
         "SELECT count(*) FROM review_runs WHERE status='running' AND lease_expires_at < now()"),
        ("reviewer_unconfirmed_publications", "Reviews sent but not confirmed",
         "SELECT count(*) FROM publications WHERE status='sending'"),
    )  # fmt: skip

    def collect(self) -> Iterable[Metric]:
        with transaction() as session:
            for name, help_text, label, sql in self._GROUPED:
                metric = GaugeMetricFamily(name, help_text, labels=[label])
                for key, value in session.execute(text(sql)):
                    metric.add_metric([str(key)], float(value))
                yield metric
            for name, help_text, sql in self._SINGLE:
                yield GaugeMetricFamily(name, help_text, float(session.scalar(text(sql)) or 0))

    def describe(self) -> Iterable[Metric]:
        return []


registry.register(DatabaseCollector())


@router.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok"}


@router.get("/readyz")
def readyz(response: Response, settings: Settings = Depends(get_settings)) -> dict[str, Any]:
    """Ready means the database works. Without Redis, webhooks are still accepted and stored,
    so a queue outage is reported but does not take the API out of rotation."""
    checks = {"database": "ok", "queue": "ok"}
    try:
        with transaction() as session:
            session.execute(text("SELECT 1 FROM review_runs LIMIT 1"))
    except SQLAlchemyError:
        checks["database"] = "unavailable"
        response.status_code = 503
    try:
        redis.Redis.from_url(settings.redis_url, socket_connect_timeout=1, socket_timeout=1).ping()
    except redis.RedisError:
        checks["queue"] = "unavailable"
    return {"status": "ready" if checks["database"] == "ok" else "not_ready", "checks": checks}


@router.get("/metrics")
def metrics(request: Request, settings: Settings = Depends(get_settings)) -> Response:
    if settings.metrics_token is not None:
        expected = f"Bearer {settings.metrics_token.get_secret_value()}"
        given = request.headers.get("authorization", "")
        if not hmac.compare_digest(expected.encode(), given.encode()):
            raise HTTPException(401, "Metrics token required")
    return Response(generate_latest(registry), media_type=CONTENT_TYPE_LATEST)
