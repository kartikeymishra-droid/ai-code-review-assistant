from reviewer.config import Settings
from reviewer.llm.base import LLMProvider


def build_provider(settings: Settings) -> LLMProvider:
    if settings.llm_provider == "anthropic":
        from reviewer.llm.anthropic_provider import AnthropicProvider

        return AnthropicProvider(settings)
    from reviewer.llm.mock import MockProvider

    return MockProvider()
