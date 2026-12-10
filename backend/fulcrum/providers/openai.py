import httpx2

from .http import HttpProvider, StreamText, as_items, as_object, chat_messages, count, text_result, token_usage
from .types import ErrorKind, GenerationRequest, GenerationResult, ProviderError, TextSink, TokenUsage


class OpenAIProvider(HttpProvider):
    _url = "https://api.openai.com/v1/responses"

    def __init__(self, client: httpx2.AsyncClient, api_key: str) -> None:
        super().__init__(client, {"Authorization": f"Bearer {api_key}"})

    @staticmethod
    def _payload(request: GenerationRequest, stream: bool) -> dict:
        return {
            "model": request.model, "input": chat_messages(request), "max_output_tokens": request.max_output_tokens,
            "stream": stream, "store": False, **request.sampling.params(),
        }

    async def generate(self, request: GenerationRequest) -> GenerationResult:
        body, request_id = await self._post(self._url, self._payload(request, False), request.timeout_seconds)
        return self._result(body, request_id)

    async def stream(self, request: GenerationRequest, emit: TextSink) -> GenerationResult:
        async with self._events(self._url, self._payload(request, True), request.timeout_seconds) as (events, request_id):
            async for event in events:
                kind = event.get("type")
                if kind == "response.output_text.delta":
                    delta = event.get("delta")
                    if isinstance(delta, str) and delta:
                        await emit(delta)
                elif kind in ("response.completed", "response.incomplete", "response.failed"):
                    return self._result(as_object(event.get("response")), request_id)
                elif kind == "error":
                    raise ProviderError(ErrorKind.UNAVAILABLE, provider_request_id=request_id)
        raise ProviderError(ErrorKind.INVALID_RESPONSE, provider_request_id=request_id)

    @staticmethod
    def _result(body: dict, request_id: str | None) -> GenerationResult:
        raw = as_object(body.get("usage"))
        input_details = as_object(raw.get("input_tokens_details"))
        usage = token_usage(
            input_tokens=raw.get("input_tokens"),
            output_tokens=raw.get("output_tokens"),
            total_tokens=raw.get("total_tokens"),
            cached_input_tokens=input_details.get("cached_tokens"),
            cache_write_input_tokens=input_details.get("cache_write_tokens"),
            reasoning_tokens=as_object(raw.get("output_tokens_details")).get("reasoning_tokens"),
        )
        if body.get("status") == "failed":
            raise ProviderError(ErrorKind.UNAVAILABLE, usage=usage, provider_request_id=request_id)
        if body.get("status") not in ("completed", "incomplete"):
            raise ProviderError(ErrorKind.INVALID_RESPONSE, usage=usage, provider_request_id=request_id)

        text = []
        reason = body.get("status")
        if reason == "incomplete":
            reason = as_object(body.get("incomplete_details")).get("reason")
        for item in as_items(body.get("output")):
            if as_object(item).get("type") != "message":
                continue
            for raw_part in as_items(item.get("content")):
                part = as_object(raw_part)
                if part.get("type") == "refusal":
                    reason = "refusal"
                elif part.get("type") == "output_text" and isinstance(part.get("text"), str):
                    text.append(part["text"])
        return text_result("\n".join(text), reason, usage, request_id)


class ChatCompletionsProvider(HttpProvider):
    """Shared Chat Completions transport for Groq, DeepSeek, and Together AI."""

    def __init__(
        self,
        client: httpx2.AsyncClient,
        *,
        api_key: str,
        base_url: str,
        output_limit_field: str = "max_tokens",
    ) -> None:
        super().__init__(client, {"Authorization": f"Bearer {api_key}"})
        self._url = f"{base_url.rstrip('/')}/chat/completions"
        self._output_limit_field = output_limit_field

    def _payload(self, request: GenerationRequest, stream: bool) -> dict:
        result = {
            "model": request.model, "messages": chat_messages(request),
            self._output_limit_field: request.max_output_tokens, "stream": stream, **request.sampling.params(),
        }
        if stream:
            result["stream_options"] = {"include_usage": True}
        return result

    async def generate(self, request: GenerationRequest) -> GenerationResult:
        body, request_id = await self._post(self._url, self._payload(request, False), request.timeout_seconds)
        choices = as_items(body.get("choices"))
        choice = as_object(choices[0]) if choices else {}
        message = as_object(choice.get("message"))
        reason = "refusal" if message.get("refusal") else choice.get("finish_reason")
        return text_result(message.get("content"), reason, self._usage(body), request_id)

    async def stream(self, request: GenerationRequest, emit: TextSink) -> GenerationResult:
        output = StreamText(emit)
        reason = usage = None
        async with self._events(self._url, self._payload(request, True), request.timeout_seconds) as (events, request_id):
            async for event in events:
                if event.get("error"):
                    raise ProviderError(ErrorKind.UNAVAILABLE, usage=usage, provider_request_id=request_id)
                usage = self._usage(event) or usage
                for value in as_items(event.get("choices")):
                    choice = as_object(value)
                    delta = as_object(choice.get("delta"))
                    if delta.get("refusal"):
                        raise ProviderError(ErrorKind.CONTENT_FILTERED, usage=usage, provider_request_id=request_id)
                    await output.append(delta.get("content"))
                    reason = choice.get("finish_reason") or reason
        if reason is None:
            raise ProviderError(ErrorKind.INVALID_RESPONSE, usage=usage, provider_request_id=request_id)
        return output.finish(reason, usage, request_id)

    @staticmethod
    def _usage(body: dict) -> TokenUsage | None:
        raw = as_object(body.get("usage")) or as_object(as_object(body.get("x_groq")).get("usage"))
        cached = count(as_object(raw.get("prompt_tokens_details")).get("cached_tokens"))
        return token_usage(
            input_tokens=raw.get("prompt_tokens"),
            output_tokens=raw.get("completion_tokens"),
            total_tokens=raw.get("total_tokens"),
            cached_input_tokens=raw.get("prompt_cache_hit_tokens") if cached is None else cached,
            reasoning_tokens=as_object(raw.get("completion_tokens_details")).get("reasoning_tokens"),
        )
