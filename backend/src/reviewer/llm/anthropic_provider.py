"""Claude through the official SDK, with schema-constrained JSON output and no tools."""

import time
from decimal import Decimal
from typing import Any

import anthropic

from reviewer.config import Settings
from reviewer.errors import PermanentError, TransientError
from reviewer.llm.base import LLMRequest, LLMResponse

# USD per million tokens (input, output), list prices as of 2026-12. Used for estimates only;
# models missing here are reported without a cost.
_PRICES: dict[str, tuple[Decimal, Decimal]] = {
    "claude-opus-5-6": (Decimal(4), Decimal(20)),
    "claude-opus-5-5": (Decimal(4), Decimal(20)),
    "claude-opus-5": (Decimal(5), Decimal(25)),
    "claude-opus-4-8": (Decimal(5), Decimal(25)),
    "claude-sonnet-5-6": (Decimal(2), Decimal(10)),
    "claude-sonnet-5-5": (Decimal(2), Decimal(10)),
    "claude-sonnet-5": (Decimal(2), Decimal(10)),
}


def estimate_cost(model: str, input_tokens: int, output_tokens: int) -> Decimal | None:
    price = _PRICES.get(model)
    if price is None:
        return None
    return (price[0] * input_tokens + price[1] * output_tokens) / Decimal(1_000_000)


class AnthropicProvider:
    name = "anthropic"

    def __init__(self, settings: Settings, client: anthropic.Anthropic | None = None) -> None:
        self.model = settings.llm_model
        self._effort = settings.llm_effort
        # The job layer owns long waits; the SDK only smooths over brief blips.
        self._client = client or anthropic.Anthropic(
            api_key=settings.anthropic_api_key.get_secret_value(),
            timeout=settings.llm_timeout_seconds,
            max_retries=1,
        )

    def complete(self, request: LLMRequest) -> LLMResponse:
        started = time.monotonic()
        try:
            response = self._client.beta.messages.create(
                model=self.model,
                max_tokens=request.max_output_tokens,
                system=request.system,
                messages=[{"role": "user", "content": request.user}],
                output_config={
                    "effort": self._effort,
                    "format": {"type": "json_schema", "schema": request.schema},
                },
                # Security-related code can trip a safety classifier. Let the API answer with
                # its recommended fallback model; the model that answered is recorded.
                betas=["server-side-fallback-2026-07-01"],
                fallbacks="default",
            )
        except anthropic.RateLimitError as exc:
            raise TransientError(
                "llm_rate_limited", "The model provider is rate limiting requests",
                _retry_after(exc.response.headers),
            ) from exc  # fmt: skip
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as exc:
            raise PermanentError("llm_auth", "The model provider rejected the credentials") from exc
        except anthropic.APIStatusError as exc:
            message = f"The model provider returned HTTP {exc.status_code}"
            if exc.status_code >= 500 or exc.status_code in (408, 409):
                raise TransientError("llm_unavailable", message) from exc
            raise PermanentError("llm_rejected_request", message) from exc
        except anthropic.APIConnectionError as exc:  # includes timeouts
            raise TransientError(
                "llm_unreachable", "The model provider did not respond in time"
            ) from exc

        texts = [block.text for block in response.content if block.type == "text"]
        usage: Any = response.usage
        input_tokens = (
            usage.input_tokens
            + (usage.cache_creation_input_tokens or 0)
            + (usage.cache_read_input_tokens or 0)
        )
        return LLMResponse(
            text=texts[-1] if texts else "",
            stop_reason=response.stop_reason or "unknown",
            model=str(response.model),
            input_tokens=input_tokens,
            output_tokens=usage.output_tokens,
            estimated_cost_usd=estimate_cost(
                str(response.model), input_tokens, usage.output_tokens
            ),
            latency_ms=int((time.monotonic() - started) * 1000),
        )


def _retry_after(headers: Any) -> float | None:
    try:
        return float(headers.get("retry-after"))
    except (TypeError, ValueError):
        return None
