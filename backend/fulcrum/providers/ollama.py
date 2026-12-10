from typing import Any, Literal

import httpx2
from pydantic import BaseModel, StrictStr

from .http import HttpProvider, StreamText, as_object, chat_messages, text_result, token_usage
from .types import ErrorKind, GenerationRequest, GenerationResult, ProviderError, TextSink, TokenUsage


def _chat_url(endpoint: str) -> str:
    return f"{endpoint.rstrip('/')}/api/chat"


class _ChatMessage(BaseModel):
    content: StrictStr


class _ChatResponse(BaseModel):
    done: Literal[True]
    message: _ChatMessage


class OllamaChatClient:
    """Small adapter for non-streaming, schema-constrained Ollama chat."""

    def __init__(
        self,
        http_client: httpx2.Client,
        *,
        endpoint: str,
        model: str,
        timeout_seconds: float,
        api_key: str | None = None,
    ) -> None:
        self._http_client = http_client
        self._chat_url = _chat_url(endpoint)
        self._model = model
        self._timeout_seconds = timeout_seconds
        self._headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}

    def classify(self, *, system: str, content: str, schema: dict[str, Any]) -> str:
        response = self._http_client.post(
            self._chat_url,
            headers=self._headers,
            timeout=self._timeout_seconds,
            json={
                "model": self._model,
                "stream": False,
                "think": False,
                "format": schema,
                "options": {"temperature": 0, "num_predict": 96},
                "messages": [
                    {"role": "system", "content": system},
                    {"role": "user", "content": content},
                ],
            },
        )
        response.raise_for_status()
        return _ChatResponse.model_validate_json(response.content).message.content


class OllamaProvider(HttpProvider):
    def __init__(self, client: httpx2.AsyncClient, *, endpoint: str, api_key: str | None = None) -> None:
        super().__init__(client, {"Authorization": f"Bearer {api_key}"} if api_key else {})
        self._url = _chat_url(endpoint)

    @staticmethod
    def _payload(request: GenerationRequest, stream: bool) -> dict:
        return {
            "model": request.model, "messages": chat_messages(request), "stream": stream,
            "options": {"num_predict": request.max_output_tokens, **request.sampling.params()},
        }

    @staticmethod
    def _usage(body: dict) -> TokenUsage | None:
        return token_usage(
            input_tokens=body.get("prompt_eval_count"),
            output_tokens=body.get("eval_count"),
            cached_input_tokens=body.get("prompt_eval_cached_count"),
        )

    async def generate(self, request: GenerationRequest) -> GenerationResult:
        body, request_id = await self._post(self._url, self._payload(request, False), request.timeout_seconds)
        usage = self._usage(body)
        if body.get("done") is not True:
            raise ProviderError(ErrorKind.INVALID_RESPONSE, usage=usage, provider_request_id=request_id)
        return text_result(as_object(body.get("message")).get("content"), body.get("done_reason"), usage, request_id)

    async def stream(self, request: GenerationRequest, emit: TextSink) -> GenerationResult:
        output = StreamText(emit)
        async with self._events(
            self._url, self._payload(request, True), request.timeout_seconds, ndjson=True,
        ) as (events, request_id):
            async for event in events:
                if event.get("error"):
                    raise ProviderError(ErrorKind.UNAVAILABLE, provider_request_id=request_id)
                await output.append(as_object(event.get("message")).get("content"))
                if event.get("done") is True:
                    return output.finish(event.get("done_reason"), self._usage(event), request_id)
        raise ProviderError(ErrorKind.INVALID_RESPONSE, provider_request_id=request_id)
