import json

import httpx2
import pytest

from fulcrum.providers.anthropic import AnthropicProvider
from fulcrum.providers.gemini import GeminiProvider
from fulcrum.providers.ollama import OllamaProvider
from fulcrum.providers.openai import ChatCompletionsProvider, OpenAIProvider
from fulcrum.providers.types import ErrorKind, GenerationRequest, Message, ProviderError, SamplingOptions


REQUEST = GenerationRequest("a-model", (Message("system", "Be brief."), Message("user", "Say hello.")),
                            64, 3, SamplingOptions(temperature=0.4))
OPENAI_EVENTS = [
    {"type": "response.output_text.delta", "delta": "Hello"},
    {"type": "response.output_text.delta", "delta": " there"},
    {"type": "response.incomplete", "response": {
        "status": "incomplete", "incomplete_details": {"reason": "max_output_tokens"},
        "usage": {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15},
        "output": [{"type": "message", "content": [{"type": "output_text", "text": "Hello there"}]}],
    }},
]
CHAT_EVENTS = [
    {"choices": [{"delta": {"content": "Hello"}}]},
    {"choices": [{"delta": {"content": " there"}, "finish_reason": "length"}]},
    {"choices": [], "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}},
    "[DONE]",
]
CLAUDE_EVENTS = [
    {"type": "message_start", "message": {"usage": {"input_tokens": 10, "output_tokens": 0}}},
    {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "Hello"}},
    {"type": "content_block_delta", "delta": {"type": "text_delta", "text": " there"}},
    {"type": "message_delta", "delta": {"stop_reason": "max_tokens"}, "usage": {"output_tokens": 5}},
    {"type": "message_stop"},
]
GEMINI_EVENTS = [
    {"candidates": [{"content": {"parts": [{"text": "Hello"}, {"thought": True, "text": "hidden"}]}}]},
    {"candidates": [{"content": {"parts": [{"text": " there"}]}, "finishReason": "MAX_TOKENS"}],
     "usageMetadata": {"promptTokenCount": 10, "candidatesTokenCount": 5, "totalTokenCount": 15}},
]
OLLAMA_EVENTS = [
    {"message": {"content": "Hello"}, "done": False},
    {"message": {"content": " there"}, "done": False},
    {"done": True, "done_reason": "length", "prompt_eval_count": 10, "eval_count": 5},
]


class IncrementalBody(httpx2.AsyncByteStream):
    def __init__(self, frames, pieces, ndjson=False):
        self.frames = frames
        self.pieces = pieces
        self.ndjson = ndjson
        self.closed = False

    async def __aiter__(self):
        for i, frame in enumerate(self.frames):
            type_of_first = self.frames[0].get("type")
            if i == (2 if type_of_first == "message_start" else 1):
                assert self.pieces == ["Hello"], "First provider delta must be emitted before reading the second."
            payload = frame if isinstance(frame, str) else json.dumps(frame)
            line = payload + "\n" if self.ndjson else "data: " + payload + "\n\n"
            encoded = line.encode()
            yield encoded[:11]
            yield encoded[11:]

    async def aclose(self):
        self.closed = True


@pytest.mark.anyio
@pytest.mark.parametrize(("kind", "frames", "path"), [
    ("openai", OPENAI_EVENTS, "/v1/responses"),
    ("groq", CHAT_EVENTS, "/openai/v1/chat/completions"),
    ("deepseek", CHAT_EVENTS, "/chat/completions"),
    ("together", CHAT_EVENTS, "/v1/chat/completions"),
    ("anthropic", CLAUDE_EVENTS, "/v1/messages"),
    ("gemini", GEMINI_EVENTS, "/v1beta/models/a-model:streamGenerateContent"),
    ("ollama", OLLAMA_EVENTS, "/api/chat"),
])
async def test_provider_streams_forward_incremental_text_and_normalize_usage(kind, frames, path):
    pieces = []

    async def emit(delta):
        pieces.append(delta)

    body = IncrementalBody(frames, pieces, kind == "ollama")

    async def handle(request):
        assert request.url.path == path
        payload = json.loads(request.content)
        if kind == "gemini":
            assert request.url.params["alt"] == "sse"
            assert payload["generationConfig"]["temperature"] == 0.4
        else:
            assert payload["stream"] is True
            assert payload.get("options", payload)["temperature"] == 0.4
        return httpx2.Response(200, headers={"x-request-id": "upstream"}, stream=body)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as client:
        native = {"openai": OpenAIProvider, "anthropic": AnthropicProvider, "gemini": GeminiProvider}
        if kind in native:
            provider = native[kind](client, "test-key")
        elif kind == "ollama":
            provider = OllamaProvider(client, endpoint="https://local.example")
        else:
            provider = ChatCompletionsProvider(
                client, api_key="test-key", base_url="https://chat.example" + path.removesuffix("/chat/completions"),
            )
        result = await provider.stream(REQUEST, emit)
    assert pieces == ["Hello", " there"]
    assert result.text == "Hello there" and result.finish_reason == "length"
    assert result.usage.total_tokens == 15 and result.provider_request_id == "upstream"
    assert body.closed


@pytest.mark.anyio
async def test_truncated_ndjson_stream_is_a_provider_error():
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(lambda request: httpx2.Response(
        200, content=b'{"message":{"content":"partial"},"done":false}\n',
    ))) as client:
        provider = OllamaProvider(client, endpoint="https://local.example")
        pieces = []

        async def emit(delta):
            pieces.append(delta)

        with pytest.raises(ProviderError) as error:
            await provider.stream(REQUEST, emit)
        assert pieces == ["partial"]
        assert error.value.details.kind == ErrorKind.INVALID_RESPONSE
