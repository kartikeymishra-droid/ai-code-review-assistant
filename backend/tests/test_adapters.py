"""The Anthropic adapter against a stub HTTP server, and log redaction."""

import json
import logging

import anthropic
import pytest
import structlog
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from reviewer.analysis.findings import output_schema
from reviewer.errors import PermanentError, TransientError
from reviewer.llm.anthropic_provider import AnthropicProvider, estimate_cost
from reviewer.llm.base import LLMRequest
from reviewer.observability import configure_logging, redact_text

REQUEST = LLMRequest("system text", "user text", output_schema(), 2000)


@pytest.fixture
def anthropic_stub(_github_server, settings):
    """Uses the real SDK over HTTP, so the request it builds is the one that would be sent."""
    app = FastAPI()
    app.state.seen = []
    app.state.reply = (200, {}, {})

    @app.post("/v1/messages")
    async def messages(request: Request):
        app.state.seen.append((dict(request.headers), await request.json()))
        status, body, headers = app.state.reply
        return JSONResponse(body, status, headers=headers)

    _github_server[1].app = app
    client = anthropic.Anthropic(api_key="test", base_url=_github_server[0], max_retries=0)
    return app, AnthropicProvider(settings, client)


def message(**changes):
    return {
        "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-6",
        "content": [
            {"type": "thinking", "thinking": "", "signature": "s"},
            {"type": "text", "text": '{"findings": []}'},
        ],
        "stop_reason": "end_turn", "stop_sequence": None,
        "usage": {"input_tokens": 1000, "output_tokens": 100}, **changes,
    }  # fmt: skip


def test_request_shape_and_usage(anthropic_stub):
    app, provider = anthropic_stub
    app.state.reply = (200, message(), {})
    response = provider.complete(REQUEST)
    assert response.text == '{"findings": []}' and response.stop_reason == "end_turn"
    assert (response.input_tokens, response.output_tokens) == (1000, 100)
    assert float(response.estimated_cost_usd) == pytest.approx(0.006)
    headers, body = app.state.seen[0]
    assert body["model"] == "claude-opus-5-6" and body["max_tokens"] == 2000
    assert body["system"] == "system text"
    assert body["messages"] == [{"role": "user", "content": "user text"}]
    assert body["output_config"]["effort"] == "medium"
    assert body["output_config"]["format"]["type"] == "json_schema"
    assert body["fallbacks"] == "default"
    assert "server-side-fallback-2026-07-01" in headers["anthropic-beta"]
    assert "tools" not in body  # the model must have nothing to act with


@pytest.mark.parametrize("stop", ["refusal", "max_tokens", "schema_enforcement_failed"])
def test_stop_reasons_pass_through(anthropic_stub, stop):
    app, provider = anthropic_stub
    app.state.reply = (200, message(stop_reason=stop, content=[]), {})
    response = provider.complete(REQUEST)
    assert (response.stop_reason, response.text) == (stop, "")


@pytest.mark.parametrize(
    ("status", "kind", "code"),
    [
        (429, TransientError, "llm_rate_limited"),
        (529, TransientError, "llm_unavailable"),
        (500, TransientError, "llm_unavailable"),
        (401, PermanentError, "llm_auth"),
        (400, PermanentError, "llm_rejected_request"),
    ],
)
def test_errors_are_classified_without_response_text(anthropic_stub, status, kind, code):
    app, provider = anthropic_stub
    error = {"type": "error", "error": {"type": "x", "message": "private prompt text"}}
    app.state.reply = (status, error, {"retry-after": "7"})
    with pytest.raises(kind) as caught:
        provider.complete(REQUEST)
    assert caught.value.code == code and "private" not in caught.value.message
    if status == 429:
        assert caught.value.retry_after == 7


def test_unknown_model_has_no_invented_cost():
    assert estimate_cost("some-future-model", 1000, 1000) is None


@pytest.mark.parametrize(
    "secret",
    [
        "ghs_abcdefghijklmnop1234",
        "github_pat_abcdefghijklmnop",
        "sk-ant-api03-abcdefghijk",
        "Bearer abcdefghijklmnop",
        "-----BEGIN RSA PRIVATE KEY-----\nMIIabc\n-----END RSA PRIVATE KEY-----",
        "eyJhbGciOi.eyJpc3Mi.c2lnbmF0",
    ],
)
def test_secrets_are_removed_from_text(secret):
    assert secret not in redact_text(f"error: {secret} rejected")


def test_logs_are_json_with_context_and_without_secrets(capsys):
    configure_logging()
    with structlog.contextvars.bound_contextvars(correlation_id="d-1"):
        try:
            raise RuntimeError("token ghs_abcdefghijklmnop1234 at postgres://u:hunter2@db/x")
        except RuntimeError:
            structlog.stdlib.get_logger("t").exception(
                "boom", authorization="abc", nested={"private_key": "k"}, code="x = 1"
            )
        logging.getLogger("stdlib").warning("Bearer abcdefghijklmnop")
    lines = [json.loads(ln) for ln in capsys.readouterr().out.splitlines()]
    assert [ln["correlation_id"] for ln in lines] == ["d-1", "d-1"]
    everything = json.dumps(lines)
    for secret in ("ghs_", "hunter2", 'abc"', "x = 1", "Bearer abc"):
        assert secret not in everything
