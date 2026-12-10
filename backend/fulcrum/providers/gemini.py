from urllib.parse import quote

import httpx2

from .http import HttpProvider, StreamText, as_items, as_object, count, text_result, token_usage
from .types import ErrorKind, GenerationRequest, GenerationResult, ProviderError, TextSink, TokenUsage


class GeminiProvider(HttpProvider):
    def __init__(self, client: httpx2.AsyncClient, api_key: str) -> None:
        super().__init__(client, {"x-goog-api-key": api_key})

    async def _error_kind(self, response: httpx2.Response) -> ErrorKind:
        if response.status_code == 503:
            await response.aread()
            try:
                error = as_object(as_object(response.json()).get("error"))
            except ValueError:
                error = {}
            # Google uses 503 for both individual model demand and service-wide failures.
            message = error.get("message")
            if (
                error.get("status") == "UNAVAILABLE"
                and isinstance(message, str)
                and "model is currently experiencing high demand" in message.casefold()
            ):
                return ErrorKind.MODEL_UNAVAILABLE
        return await super()._error_kind(response)

    @staticmethod
    def _payload(request: GenerationRequest) -> dict:
        payload = {
            "contents": [
                {"role": "model" if message.role == "assistant" else "user",
                 "parts": [{"text": message.content}]}
                for message in request.messages if message.role != "system"
            ],
            "generationConfig": {"maxOutputTokens": request.max_output_tokens, **request.sampling.params("topP")},
        }
        system = [{"text": message.content} for message in request.messages if message.role == "system"]
        if system:
            payload["systemInstruction"] = {"parts": system}
        return payload

    @staticmethod
    def _url(request: GenerationRequest, method: str) -> str:
        model = quote(request.model.removeprefix("models/"), safe="")
        return f"https://generativelanguage.googleapis.com/v1beta/models/{model}:{method}"

    async def generate(self, request: GenerationRequest) -> GenerationResult:
        body, request_id = await self._post(
            self._url(request, "generateContent"), self._payload(request), request.timeout_seconds,
        )
        usage = self._usage(body)
        text, reason = self._text(body, usage, request_id)
        return text_result(text, reason, usage, request_id)

    async def stream(self, request: GenerationRequest, emit: TextSink) -> GenerationResult:
        output = StreamText(emit)
        reason = usage = None
        async with self._events(
            self._url(request, "streamGenerateContent?alt=sse"), self._payload(request), request.timeout_seconds,
        ) as (events, request_id):
            async for event in events:
                if event.get("error"):
                    raise ProviderError(ErrorKind.UNAVAILABLE, usage=usage, provider_request_id=request_id)
                usage = self._usage(event) or usage
                text, finish = self._text(event, usage, request_id)
                if isinstance(finish, str) and finish.lower() in ("safety", "recitation", "blocklist", "prohibited_content", "spii"):
                    raise ProviderError(ErrorKind.CONTENT_FILTERED, usage=usage, provider_request_id=request_id)
                await output.append(text)
                reason = finish or reason
        if reason is None:
            raise ProviderError(ErrorKind.INVALID_RESPONSE, usage=usage, provider_request_id=request_id)
        return output.finish(reason, usage, request_id)

    @staticmethod
    def _usage(body: dict) -> TokenUsage | None:
        raw = as_object(body.get("usageMetadata"))
        prompt = count(raw.get("promptTokenCount"))
        tool_prompt = count(raw.get("toolUsePromptTokenCount"))
        completion = count(raw.get("candidatesTokenCount"))
        thoughts = count(raw.get("thoughtsTokenCount"))
        return token_usage(
            input_tokens=None if prompt is None else prompt + (tool_prompt or 0),
            output_tokens=None if completion is None else completion + (thoughts or 0),
            total_tokens=raw.get("totalTokenCount"),
            cached_input_tokens=raw.get("cachedContentTokenCount"),
            reasoning_tokens=thoughts,
        )

    @staticmethod
    def _text(body: dict, usage: TokenUsage | None, request_id: str | None) -> tuple[str, object]:
        feedback = as_object(body.get("promptFeedback"))
        if feedback.get("blockReason") not in (None, "", "BLOCK_REASON_UNSPECIFIED"):
            raise ProviderError(ErrorKind.CONTENT_FILTERED, usage=usage, provider_request_id=request_id)

        candidates = as_items(body.get("candidates"))
        candidate = as_object(candidates[0]) if candidates else {}
        parts = [as_object(part) for part in as_items(as_object(candidate.get("content")).get("parts"))]
        text = "".join(part["text"] for part in parts
                       if not part.get("thought") and isinstance(part.get("text"), str))
        return text, candidate.get("finishReason")
