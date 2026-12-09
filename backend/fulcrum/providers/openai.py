import httpx2

from .http import HttpProvider, as_items, as_object, chat_messages, count, text_result, token_usage
from .types import ErrorKind, GenerationRequest, GenerationResult, ProviderError


class OpenAIProvider(HttpProvider):
    def __init__(self, client: httpx2.AsyncClient, api_key: str) -> None:
        super().__init__(client, {"Authorization": f"Bearer {api_key}"})

    async def generate(self, request: GenerationRequest) -> GenerationResult:
        body, request_id = await self._post("https://api.openai.com/v1/responses", {
            "model": request.model,
            "input": chat_messages(request),
            "max_output_tokens": request.max_output_tokens,
            "stream": False,
            "store": False,
        }, request.timeout_seconds)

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

    async def generate(self, request: GenerationRequest) -> GenerationResult:
        body, request_id = await self._post(self._url, {
            "model": request.model,
            "messages": chat_messages(request),
            self._output_limit_field: request.max_output_tokens,
            "stream": False,
        }, request.timeout_seconds)

        raw = as_object(body.get("usage"))
        cached = count(as_object(raw.get("prompt_tokens_details")).get("cached_tokens"))
        usage = token_usage(
            input_tokens=raw.get("prompt_tokens"),
            output_tokens=raw.get("completion_tokens"),
            total_tokens=raw.get("total_tokens"),
            cached_input_tokens=raw.get("prompt_cache_hit_tokens") if cached is None else cached,
            reasoning_tokens=as_object(raw.get("completion_tokens_details")).get("reasoning_tokens"),
        )
        choices = as_items(body.get("choices"))
        choice = as_object(choices[0]) if choices else {}
        message = as_object(choice.get("message"))
        reason = "refusal" if message.get("refusal") else choice.get("finish_reason")
        return text_result(message.get("content"), reason, usage, request_id)
