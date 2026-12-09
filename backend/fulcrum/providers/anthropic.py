import httpx2

from .http import HttpProvider, as_items, as_object, chat_messages, count, text_result, token_usage
from .types import GenerationRequest, GenerationResult


class AnthropicProvider(HttpProvider):
    def __init__(self, client: httpx2.AsyncClient, api_key: str) -> None:
        super().__init__(client, {
            "Authorization": f"Bearer {api_key}",
            "anthropic-version": "2026-10-21",
        })

    async def generate(self, request: GenerationRequest) -> GenerationResult:
        messages = chat_messages(request)
        system = [
            {"type": "text", "text": message["content"]}
            for message in messages if message["role"] == "system"
        ]
        payload = {
            "model": request.model,
            "messages": [message for message in messages if message["role"] != "system"],
            "max_tokens": request.max_output_tokens,
            "stream": False,
        }
        if system:
            payload["system"] = system
        body, request_id = await self._post("https://api.anthropic.com/v1/messages", payload, request.timeout_seconds)

        raw = as_object(body.get("usage"))
        uncached = count(raw.get("input_tokens"))
        cached = count(raw.get("cache_read_input_tokens"))
        cache_write = count(raw.get("cache_creation_input_tokens"))
        usage = token_usage(
            input_tokens=None if uncached is None else uncached + (cached or 0) + (cache_write or 0),
            output_tokens=raw.get("output_tokens"),
            cached_input_tokens=cached,
            cache_write_input_tokens=cache_write,
            reasoning_tokens=as_object(raw.get("output_tokens_details")).get("thinking_tokens"),
        )
        parts = [as_object(part) for part in as_items(body.get("content"))]
        text = "\n".join(part["text"] for part in parts
                         if part.get("type") == "text" and isinstance(part.get("text"), str))
        return text_result(text, body.get("stop_reason"), usage, request_id)
