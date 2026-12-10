import httpx2

from .http import HttpProvider, StreamText, as_items, as_object, chat_messages, count, text_result, token_usage
from .types import ErrorKind, GenerationRequest, GenerationResult, ProviderError, TextSink, TokenUsage


class AnthropicProvider(HttpProvider):
    def __init__(self, client: httpx2.AsyncClient, api_key: str) -> None:
        super().__init__(client, {
            "Authorization": f"Bearer {api_key}",
            "anthropic-version": "2026-10-21",
        })

    _url = "https://api.anthropic.com/v1/messages"

    @staticmethod
    def _payload(request: GenerationRequest, stream: bool) -> dict:
        messages = chat_messages(request)
        system = [
            {"type": "text", "text": message["content"]}
            for message in messages if message["role"] == "system"
        ]
        payload = {
            "model": request.model,
            "messages": [message for message in messages if message["role"] != "system"],
            "max_tokens": request.max_output_tokens,
            "stream": stream,
            **request.sampling.params(),
        }
        if system:
            payload["system"] = system
        return payload

    async def generate(self, request: GenerationRequest) -> GenerationResult:
        body, request_id = await self._post(self._url, self._payload(request, False), request.timeout_seconds)
        parts = [as_object(part) for part in as_items(body.get("content"))]
        text = "\n".join(part["text"] for part in parts
                         if part.get("type") == "text" and isinstance(part.get("text"), str))
        return text_result(text, body.get("stop_reason"), self._usage(as_object(body.get("usage"))), request_id)

    async def stream(self, request: GenerationRequest, emit: TextSink) -> GenerationResult:
        output = StreamText(emit)
        raw: dict = {}
        reason = None
        async with self._events(self._url, self._payload(request, True), request.timeout_seconds) as (events, request_id):
            async for event in events:
                kind = event.get("type")
                if kind == "message_start":
                    raw.update(as_object(as_object(event.get("message")).get("usage")))
                elif kind == "content_block_start":
                    part = as_object(event.get("content_block"))
                    if part.get("type") == "text":
                        await output.append(part.get("text"))
                elif kind == "content_block_delta":
                    delta = as_object(event.get("delta"))
                    if delta.get("type") == "text_delta":
                        await output.append(delta.get("text"))
                elif kind == "message_delta":
                    raw.update(as_object(event.get("usage")))
                    reason = as_object(event.get("delta")).get("stop_reason") or reason
                elif kind == "message_stop":
                    return output.finish(reason, self._usage(raw), request_id)
                elif kind == "error":
                    raise ProviderError(ErrorKind.UNAVAILABLE, usage=self._usage(raw), provider_request_id=request_id)
        raise ProviderError(ErrorKind.INVALID_RESPONSE, usage=self._usage(raw), provider_request_id=request_id)

    @staticmethod
    def _usage(raw: dict) -> TokenUsage | None:
        uncached = count(raw.get("input_tokens"))
        cached = count(raw.get("cache_read_input_tokens"))
        cache_write = count(raw.get("cache_creation_input_tokens"))
        return token_usage(
            input_tokens=None if uncached is None else uncached + (cached or 0) + (cache_write or 0),
            output_tokens=raw.get("output_tokens"),
            cached_input_tokens=cached,
            cache_write_input_tokens=cache_write,
            reasoning_tokens=as_object(raw.get("output_tokens_details")).get("thinking_tokens"),
        )
