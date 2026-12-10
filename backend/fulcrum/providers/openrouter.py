import httpx2

from .openai import ChatCompletionsProvider
from .types import ErrorKind, GenerationRequest, ProviderError


class OpenRouterProvider(ChatCompletionsProvider):
    """Use OpenRouter's named free variants for text chat."""

    def __init__(self, client: httpx2.AsyncClient, api_key: str) -> None:
        super().__init__(client, api_key=api_key, base_url="https://openrouter.ai/api/v1")

    def _payload(self, request: GenerationRequest, stream: bool) -> dict:
        if not request.model.endswith(":free"):
            raise ProviderError(ErrorKind.INVALID_REQUEST)
        payload = super()._payload(request, stream)
        payload["provider"] = {"max_price": {"prompt": 0, "completion": 0, "request": 0}}
        return payload
