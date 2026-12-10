import json
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime

import httpx2
import pytest

from fulcrum.config import Settings
from fulcrum.model_catalog import Provider
from fulcrum.providers.registry import make_providers
from fulcrum.providers.types import ErrorKind, GenerationRequest, Message, ProviderError, TokenUsage


pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


_REQUEST = GenerationRequest(
    "provider-model",
    (Message("system", "Use short sentences."), Message("assistant", "Hello."), Message("user", "What is Python?")),
    64,
    2.5,
)
_CHAT = {
    "choices": [{"message": {"content": "An answer."}, "finish_reason": "stop"}],
    "usage": {
        "prompt_tokens": 15, "completion_tokens": 4, "total_tokens": 19,
        "prompt_tokens_details": {"cached_tokens": 2}, "completion_tokens_details": {"reasoning_tokens": 1},
    },
}
_RESPONSES = {
    "status": "completed",
    "output": [
        {"type": "reasoning", "summary": []},
        {"type": "message", "content": [{"type": "output_text", "text": "An answer."}]},
    ],
    "usage": {
        "input_tokens": 20, "output_tokens": 12, "total_tokens": 32,
        "input_tokens_details": {"cached_tokens": 8, "cache_write_tokens": 3},
        "output_tokens_details": {"reasoning_tokens": 5},
    },
}
_ANTHROPIC = {
    "content": [{"type": "thinking", "thinking": "hidden"}, {"type": "text", "text": "An answer."}],
    "stop_reason": "end_turn",
    "usage": {
        "input_tokens": 10, "output_tokens": 7, "cache_read_input_tokens": 5,
        "cache_creation_input_tokens": 3, "output_tokens_details": {"thinking_tokens": 2},
    },
}
_GEMINI = {
    "candidates": [{
        "finishReason": "STOP",
        "content": {"parts": [{"text": "hidden", "thought": True}, {"text": "An answer."}]},
    }],
    "usageMetadata": {
        "promptTokenCount": 20, "candidatesTokenCount": 5, "thoughtsTokenCount": 6,
        "totalTokenCount": 31, "cachedContentTokenCount": 4,
    },
}
_OLLAMA = {
    "done": True, "done_reason": "stop", "message": {"content": "An answer."},
    "prompt_eval_count": 12, "eval_count": 4, "prompt_eval_cached_count": 2,
}


def _settings(*providers):
    values = {f"{provider.value}_api_key": f"example-{provider.value}" for provider in providers if provider != Provider.MOCK}
    return Settings(
        _env_file=None,
        routing_available_providers=frozenset(providers),
        ollama_endpoint="http://127.0.0.1:11434",
        **values,
    )


@pytest.mark.parametrize(("provider", "url", "payload", "usage"), [
    (Provider.OPENAI, "https://api.openai.com/v1/responses", _RESPONSES, TokenUsage(20, 12, 32, 8, 3, 5)),
    (Provider.ANTHROPIC, "https://api.anthropic.com/v1/messages", _ANTHROPIC, TokenUsage(18, 7, 25, 5, 3, 2)),
    (Provider.GEMINI, "https://generativelanguage.googleapis.com/v1beta/models/provider-model:generateContent",
     _GEMINI, TokenUsage(20, 11, 31, 4, None, 6)),
    (Provider.GROQ, "https://api.groq.com/openai/v1/chat/completions", _CHAT, TokenUsage(15, 4, 19, 2, None, 1)),
    (Provider.DEEPSEEK, "https://api.deepseek.com/chat/completions", _CHAT, TokenUsage(15, 4, 19, 2, None, 1)),
    (Provider.TOGETHER, "https://api.together.ai/v1/chat/completions", _CHAT, TokenUsage(15, 4, 19, 2, None, 1)),
    (Provider.OLLAMA, "http://127.0.0.1:11434/api/chat", _OLLAMA, TokenUsage(12, 4, 16, 2)),
])
async def test_provider_wire_format_and_normalized_usage(provider, url, payload, usage):
    def handle(request):
        assert str(request.url) == url
        assert request.extensions["timeout"]["read"] == 2.5
        wire = json.loads(request.content)
        key = f"example-{provider.value}"

        if provider == Provider.GEMINI:
            assert request.headers["x-goog-api-key"] == key
            assert wire["generationConfig"]["maxOutputTokens"] == 64
            assert wire["contents"][0]["role"] == "model"
            assert wire["systemInstruction"]["parts"] == [{"text": "Use short sentences."}]
        elif provider == Provider.ANTHROPIC:
            assert request.headers["authorization"] == f"Bearer {key}"
            assert request.headers["anthropic-version"] == "2026-10-21"
            assert wire["system"] == [{"type": "text", "text": "Use short sentences."}]
            assert wire["max_tokens"] == 64
            assert wire["messages"][0]["role"] == "assistant"
        else:
            assert request.headers["authorization"] == f"Bearer {key}"
            assert wire["model"] == _REQUEST.model
            assert wire["stream"] is False
            if provider == Provider.OPENAI:
                assert wire["input"][0]["role"] == "system"
                assert wire["max_output_tokens"] == 64
            elif provider == Provider.OLLAMA:
                assert wire["options"]["num_predict"] == 64
                assert wire["messages"][0]["role"] == "system"
            else:
                limit_field = "max_completion_tokens" if provider == Provider.GROQ else "max_tokens"
                assert wire[limit_field] == 64
                assert wire["messages"][0]["role"] == "system"

        return httpx2.Response(200, json=payload, headers={"x-request-id": "request-42"})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as client:
        result = await make_providers(_settings(provider), client)[provider].generate(_REQUEST)

    assert result.text == "An answer."
    assert result.usage == usage
    assert result.finish_reason == "stop"
    assert result.provider_request_id == "request-42"


async def test_registry_uses_explicit_availability_and_configured_keys(monkeypatch):
    for provider in Provider:
        monkeypatch.delenv(f"FULCRUM_{provider.value.upper()}_API_KEY", raising=False)
    monkeypatch.setenv("FULCRUM_GROQ_API_KEY", "example-groq")
    monkeypatch.setenv("FULCRUM_OPENAI_API_KEY", "example-openai")
    monkeypatch.setenv("FULCRUM_ROUTING_AVAILABLE_PROVIDERS", '["mock","ollama","groq","anthropic"]')

    async with httpx2.AsyncClient() as client:
        assert set(make_providers(Settings(_env_file=None), client)) == {Provider.MOCK, Provider.OLLAMA, Provider.GROQ}
        assert set(make_providers(_settings(*Provider), client)) == set(Provider)


@pytest.mark.parametrize(("status", "kind", "retryable"), [
    (400, ErrorKind.INVALID_REQUEST, False),
    (401, ErrorKind.AUTHENTICATION, False),
    (403, ErrorKind.AUTHENTICATION, False),
    (404, ErrorKind.MODEL_UNAVAILABLE, True),
    (408, ErrorKind.TIMEOUT, True),
    (429, ErrorKind.RATE_LIMITED, True),
    (500, ErrorKind.UNAVAILABLE, True),
    (504, ErrorKind.TIMEOUT, True),
])
async def test_http_errors_have_stable_kinds_and_hide_upstream_details(status, kind, retryable):
    def fail(_):
        return httpx2.Response(status, json={"error": "private upstream response"},
                               headers={"request-id": "upstream-42"})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(fail)) as client:
        adapter = make_providers(_settings(Provider.ANTHROPIC), client)[Provider.ANTHROPIC]
        with pytest.raises(ProviderError) as caught:
            await adapter.generate(_REQUEST)

    error = caught.value
    assert error.details.kind == kind
    assert error.details.upstream_status == status
    assert error.details.retryable is retryable
    assert error.provider_request_id == "upstream-42"
    assert "private upstream" not in str(error)
    assert error.usage is None


@pytest.mark.parametrize(("exception", "kind"), [
    (httpx2.ReadTimeout, ErrorKind.TIMEOUT),
    (httpx2.ConnectError, ErrorKind.UNAVAILABLE),
])
async def test_transport_errors_map_to_shared_errors(exception, kind):
    def fail(request):
        raise exception("internal details", request=request)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(fail)) as client:
        with pytest.raises(ProviderError) as caught:
            await make_providers(_settings(Provider.OLLAMA), client)[Provider.OLLAMA].generate(_REQUEST)

    assert caught.value.details.kind == kind
    assert caught.value.details.retryable


@pytest.mark.parametrize(("body", "finish", "usage"), [
    ({"choices": [{"message": {"content": "Truncated"}, "finish_reason": "length"}]}, "length", None),
    ({"choices": [{"message": {"content": "Done"}}],
      "usage": {"prompt_tokens": 3, "completion_tokens": True}}, "unknown", TokenUsage(3, None, None)),
    ({"choices": [{"message": {"content": "Done"}}],
      "usage": {"prompt_tokens": 0, "completion_tokens": 0, "prompt_cache_hit_tokens": 0}},
     "unknown", TokenUsage(0, 0, 0, 0)),
])
async def test_missing_usage_stays_unknown_and_reported_zero_is_valid(body, finish, usage):
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(lambda _: httpx2.Response(200, json=body))) as client:
        result = await make_providers(_settings(Provider.DEEPSEEK), client)[Provider.DEEPSEEK].generate(_REQUEST)

    assert result.finish_reason == finish
    assert result.usage == usage


@pytest.mark.parametrize("body", [None, ["unexpected"], {"choices": []}])
async def test_unusable_success_responses_return_normalized_errors(body):
    def handle(_):
        return httpx2.Response(200, text="not JSON") if body is None else httpx2.Response(200, json=body)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as client:
        with pytest.raises(ProviderError) as caught:
            await make_providers(_settings(Provider.GROQ), client)[Provider.GROQ].generate(_REQUEST)
    assert caught.value.details.kind == ErrorKind.INVALID_RESPONSE


async def test_content_filter_preserves_usage_and_stops_fallback():
    body = {"promptFeedback": {"blockReason": "SAFETY"}, "usageMetadata": {"promptTokenCount": 6}}
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(lambda _: httpx2.Response(200, json=body))) as client:
        with pytest.raises(ProviderError) as caught:
            await make_providers(_settings(Provider.GEMINI), client)[Provider.GEMINI].generate(_REQUEST)

    assert caught.value.details.kind == ErrorKind.CONTENT_FILTERED
    assert not caught.value.details.retryable
    assert caught.value.usage == TokenUsage(6, None, None)


@pytest.mark.parametrize("header", [
    "5",
    format_datetime(datetime.now(timezone.utc) + timedelta(seconds=120), usegmt=True),
    "not a date",
])
async def test_retry_after_metadata_is_normalized(header):
    def handle(_):
        return httpx2.Response(429, headers={"retry-after": header})

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as client:
        with pytest.raises(ProviderError) as caught:
            await make_providers(_settings(Provider.GROQ), client)[Provider.GROQ].generate(_REQUEST)

    delay = caught.value.details.retry_after_seconds
    if header == "5":
        assert delay == 5
    elif header == "not a date":
        assert delay is None
    else:
        assert 0 < delay <= 120


async def test_gemini_stream_reports_model_overload_before_emitting_text():
    class ErrorStream(httpx2.AsyncByteStream):
        async def __aiter__(self):
            yield b'{"error":{"status":"UNAVAILABLE","message":"This model is currently experiencing high demand."}}'

    def respond(request):
        assert request.url.path.endswith(":streamGenerateContent")
        return httpx2.Response(503, stream=ErrorStream(), headers={"retry-after": "2", "x-request-id": "gemini-503"})

    async def emit(_):
        pytest.fail("The failed attempt emitted text")

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(respond)) as client:
        adapter = make_providers(_settings(Provider.GEMINI), client)[Provider.GEMINI]
        with pytest.raises(ProviderError) as caught:
            await adapter.stream(_REQUEST, emit)

    assert caught.value.details.kind == ErrorKind.MODEL_UNAVAILABLE
    assert caught.value.details.upstream_status == 503
    assert caught.value.details.retry_after_seconds == 2
    assert caught.value.provider_request_id == "gemini-503"
    assert "high demand" not in str(caught.value)
