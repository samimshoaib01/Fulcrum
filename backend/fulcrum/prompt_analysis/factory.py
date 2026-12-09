from collections.abc import Iterator
from contextlib import contextmanager

import httpx2

from fulcrum.config import Settings
from fulcrum.providers.ollama import OllamaChatClient

from .hybrid import HybridPromptAnalyzer
from .ollama import OllamaPromptAnalyzer
from .types import PromptAnalyzer


@contextmanager
def create_prompt_analyzer(
    settings: Settings | None = None,
    *,
    local_analyzer: PromptAnalyzer | None = None,
) -> Iterator[PromptAnalyzer]:
    """Create the configured pipeline and own its optional HTTP client's lifetime."""
    config = Settings() if settings is None else settings
    local = HybridPromptAnalyzer() if local_analyzer is None else local_analyzer
    model = config.ollama_model.strip()
    if not model:
        yield local
        return

    with httpx2.Client() as http_client:
        ollama = OllamaChatClient(
            http_client,
            endpoint=str(config.ollama_endpoint),
            model=model,
            timeout_seconds=config.ollama_timeout_seconds,
            api_key=config.ollama_api_key.get_secret_value() if config.ollama_api_key else None,
        )
        yield OllamaPromptAnalyzer(local, ollama)
