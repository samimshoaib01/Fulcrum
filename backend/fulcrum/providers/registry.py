import httpx2

from fulcrum.config import Settings
from fulcrum.model_catalog import Provider

from .anthropic import AnthropicProvider
from .gemini import GeminiProvider
from .mock import MockProvider
from .ollama import OllamaProvider
from .openai import ChatCompletionsProvider, OpenAIProvider
from .openrouter import OpenRouterProvider
from .types import LLMProvider


def make_providers(settings: Settings, client: httpx2.AsyncClient) -> dict[Provider, LLMProvider]:
    """Build configured adapters without making any provider requests."""
    ollama_key = settings.ollama_api_key.get_secret_value() if settings.ollama_api_key else None
    providers: dict[Provider, LLMProvider] = {
        Provider.MOCK: MockProvider(),
        Provider.OLLAMA: OllamaProvider(client, endpoint=str(settings.ollama_endpoint), api_key=ollama_key),
    }
    native = (
        (Provider.OPENAI, settings.openai_api_key, OpenAIProvider),
        (Provider.ANTHROPIC, settings.anthropic_api_key, AnthropicProvider),
        (Provider.GEMINI, settings.gemini_api_key, GeminiProvider),
        (Provider.OPENROUTER, settings.openrouter_api_key, OpenRouterProvider),
    )
    for name, key, adapter in native:
        if key and key.get_secret_value().strip():
            providers[name] = adapter(client, key.get_secret_value())

    compatible = (
        (Provider.GROQ, settings.groq_api_key, "https://api.groq.com/openai/v1", "max_completion_tokens"),
        (Provider.DEEPSEEK, settings.deepseek_api_key, "https://api.deepseek.com", "max_tokens"),
        (Provider.TOGETHER, settings.together_api_key, "https://api.together.ai/v1", "max_tokens"),
    )
    for name, key, endpoint, output_limit in compatible:
        if key and key.get_secret_value().strip():
            providers[name] = ChatCompletionsProvider(
                client, api_key=key.get_secret_value(), base_url=endpoint, output_limit_field=output_limit,
            )

    return {name: adapter for name, adapter in providers.items() if name in settings.routing_available_providers}
