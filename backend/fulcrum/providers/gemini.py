from urllib.parse import quote

import httpx2

from .http import HttpProvider, as_items, as_object, count, text_result, token_usage
from .types import ErrorKind, GenerationRequest, GenerationResult, ProviderError


class GeminiProvider(HttpProvider):
    def __init__(self, client: httpx2.AsyncClient, api_key: str) -> None:
        super().__init__(client, {"x-goog-api-key": api_key})

    async def generate(self, request: GenerationRequest) -> GenerationResult:
        model = quote(request.model.removeprefix("models/"), safe="")
        payload = {
            "contents": [
                {"role": "model" if message.role == "assistant" else "user",
                 "parts": [{"text": message.content}]}
                for message in request.messages if message.role != "system"
            ],
            "generationConfig": {"maxOutputTokens": request.max_output_tokens},
        }
        system = [{"text": message.content} for message in request.messages if message.role == "system"]
        if system:
            payload["systemInstruction"] = {"parts": system}
        body, request_id = await self._post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
            payload, request.timeout_seconds,
        )

        raw = as_object(body.get("usageMetadata"))
        prompt = count(raw.get("promptTokenCount"))
        tool_prompt = count(raw.get("toolUsePromptTokenCount"))
        completion = count(raw.get("candidatesTokenCount"))
        thoughts = count(raw.get("thoughtsTokenCount"))
        usage = token_usage(
            input_tokens=None if prompt is None else prompt + (tool_prompt or 0),
            output_tokens=None if completion is None else completion + (thoughts or 0),
            total_tokens=raw.get("totalTokenCount"),
            cached_input_tokens=raw.get("cachedContentTokenCount"),
            reasoning_tokens=thoughts,
        )
        feedback = as_object(body.get("promptFeedback"))
        if feedback.get("blockReason") not in (None, "", "BLOCK_REASON_UNSPECIFIED"):
            raise ProviderError(ErrorKind.CONTENT_FILTERED, usage=usage, provider_request_id=request_id)

        candidates = as_items(body.get("candidates"))
        candidate = as_object(candidates[0]) if candidates else {}
        parts = [as_object(part) for part in as_items(as_object(candidate.get("content")).get("parts"))]
        text = "".join(part["text"] for part in parts
                       if not part.get("thought") and isinstance(part.get("text"), str))
        return text_result(text, candidate.get("finishReason"), usage, request_id)
