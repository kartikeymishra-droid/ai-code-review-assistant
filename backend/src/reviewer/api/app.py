"""FastAPI application."""

import time
import uuid
from collections.abc import Awaitable, Callable

import structlog
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from starlette.middleware.sessions import SessionMiddleware

from reviewer.api import auth, dashboard, ops, webhooks
from reviewer.config import get_settings
from reviewer.observability import configure_logging, get_logger

log = get_logger(__name__)


def create_app() -> FastAPI:
    settings = get_settings()
    configure_logging(settings.log_level)
    docs = settings.environment == "development"
    app = FastAPI(
        title="AI Code Review Assistant",
        docs_url="/docs" if docs else None,
        redoc_url=None,
        openapi_url="/openapi.json" if docs else None,
    )
    app.add_middleware(
        SessionMiddleware,
        secret_key=settings.session_secret.get_secret_value(),
        session_cookie="reviewer_session",
        max_age=settings.session_max_age_seconds,
        same_site="lax",
        https_only=settings.public_url.startswith("https://"),
    )

    @app.middleware("http")
    async def observe(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        structlog.contextvars.clear_contextvars()
        request_id = uuid.uuid4().hex
        structlog.contextvars.bind_contextvars(request_id=request_id)
        started = time.monotonic()
        try:
            response = await call_next(request)
        except Exception:
            log.exception("request_failed", method=request.method)
            response = JSONResponse({"detail": "Internal error"}, 500)
        route = getattr(request.scope.get("route"), "path", "unmatched")
        elapsed = time.monotonic() - started
        ops.HTTP_REQUESTS.labels(request.method, route, response.status_code).inc()
        ops.HTTP_LATENCY.labels(route).observe(elapsed)
        if route not in ("/healthz", "/readyz", "/metrics"):
            log.info(
                "request", method=request.method, route=route, status=response.status_code,
                duration_ms=int(elapsed * 1000),
            )  # fmt: skip
        response.headers["X-Request-ID"] = request_id
        if route.startswith("/api"):
            response.headers["Cache-Control"] = "no-store"
        return response

    for router in (webhooks.router, auth.router, dashboard.router, ops.router):
        app.include_router(router)
    return app
