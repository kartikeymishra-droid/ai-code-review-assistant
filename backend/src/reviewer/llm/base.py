"""The boundary between the engine and a hosted model."""

from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Protocol


@dataclass(frozen=True)
class LLMRequest:
    system: str
    user: str
    schema: dict[str, Any]
    max_output_tokens: int


@dataclass(frozen=True)
class LLMResponse:
    text: str
    stop_reason: str  # "end_turn" is the only value whose text is used
    model: str
    input_tokens: int
    output_tokens: int
    estimated_cost_usd: Decimal | None
    latency_ms: int


class LLMProvider(Protocol):
    name: str
    model: str

    def complete(self, request: LLMRequest) -> LLMResponse:
        """Raises TransientError or PermanentError. Never raises for unusable text."""
        ...
