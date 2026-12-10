import json
import os

import httpx2
import pytest
from fastapi.testclient import TestClient

from fulcrum.config import Settings
from fulcrum.main import create_app
from fulcrum.model_catalog import CatalogError, Provider, load_model_catalog
from fulcrum.providers.openrouter import OpenRouterProvider
from fulcrum.providers.types import ErrorKind, GenerationRequest, Message, ProviderError
from fulcrum.workspaces.migration import migrate

from test_workspace_isolation import PASSWORD, login, workspace
from test_workspace_keys import _auth, _issue


_MODELS = {
    "openrouter:flint-v1.1": "recursive/flint-v1.1:free",
    "openrouter:lfm-3-1.7b": "liquid/lfm-3-1.7b:free",
    "openrouter:nemotron-lightning": "nvidia/nemotron-3.5-lightning:free",
    "openrouter:nemotron-ultra": "nvidia/nemotron-3-ultra-550b-a55b:free",
}
_REQUEST = GenerationRequest("recursive/flint-v1.1:free", (Message("user", "Capital of France?"),), 512, 5)


@pytest.fixture
def anyio_backend():
    return "asyncio"


def test_openrouter_preset_enables_named_free_models_only():
    settings = Settings(
        _env_file=None, model_catalog_path=None, gemini_free_tier=False, groq_free_tier=False,
        openrouter_free_tier=True,
    )
    catalog = load_model_catalog(settings=settings)
    models = {alias: model for alias, model in catalog.enabled_models().items() if model.provider == Provider.OPENROUTER}
    assert {alias: model.provider_model for alias, model in models.items()} == _MODELS
    assert all(model.estimate_token_cost(100, 100) == 0 for model in models.values())


@pytest.mark.parametrize(("model", "price"), [("recursive/flint-v1.1", "0"), (_REQUEST.model, "1")])
def test_openrouter_rejects_priced_model_config(tmp_path, model, price):
    config = tmp_path / "models.toml"
    config.write_text(f'''[models."openrouter:example"]
provider = "openrouter"
provider_model = "{model}"
context_window_tokens = 4096
max_output_tokens = 512
input_usd_per_million_tokens = "{price}"
output_usd_per_million_tokens = "0"
estimated_p95_latency_ms = 1000
''')
    with pytest.raises(CatalogError, match="must use a :free model ID and zero text token rates"):
        load_model_catalog(config)


@pytest.mark.anyio
@pytest.mark.parametrize("stream", [False, True])
async def test_openrouter_sends_zero_price_limit(stream):
    usage = {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12, "cost": 0}

    def handle(request):
        assert str(request.url) == "https://openrouter.ai/api/v1/chat/completions"
        assert request.headers["Authorization"] == "Bearer example"
        body = json.loads(request.content)
        assert body["model"] == _REQUEST.model
        assert body["provider"]["max_price"] == {"prompt": 0, "completion": 0, "request": 0}
        assert body["stream"] is stream
        if stream:
            event = {"choices": [{"delta": {"content": "Paris"}, "finish_reason": "stop"}], "usage": usage}
            return httpx2.Response(200, text=f"data: {json.dumps(event)}\n\ndata: [DONE]\n\n")
        return httpx2.Response(200, json={
            "choices": [{"message": {"content": "Paris"}, "finish_reason": "stop"}], "usage": usage,
        })

    parts = []

    async def emit(text):
        parts.append(text)

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(handle)) as client:
        adapter = OpenRouterProvider(client, "example")
        result = await adapter.stream(_REQUEST, emit) if stream else await adapter.generate(_REQUEST)
    assert result.text == "Paris"
    assert result.usage.total_tokens == 12
    assert parts == (["Paris"] if stream else [])


@pytest.mark.anyio
async def test_openrouter_blocks_paid_requests_before_network_access():
    def unexpected(_):
        pytest.fail("A paid OpenRouter model reached the network")

    async with httpx2.AsyncClient(transport=httpx2.MockTransport(unexpected)) as http:
        provider = OpenRouterProvider(http, "example")
        request = GenerationRequest("recursive/flint-v1.1", _REQUEST.messages, 512, 5)
        with pytest.raises(ProviderError) as error:
            await provider.generate(request)
    assert error.value.details.kind == ErrorKind.INVALID_REQUEST


@pytest.mark.skipif(
    os.environ.get("FULCRUM_RUN_LIVE_OPENROUTER_TEST") != "1",
    reason="Set FULCRUM_RUN_LIVE_OPENROUTER_TEST=1 to use the OpenRouter API.",
)
@pytest.mark.parametrize("model, provider_model", _MODELS.items())
def test_openrouter_live_generation(tmp_path, model, provider_model):
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'openrouter.db'}", redis_url=None, model_catalog_path=None,
        routing_available_providers=["openrouter"], openrouter_free_tier=True, generation_max_retries=0,
        generation_attempt_timeout_seconds=30, generation_timeout_seconds=35,
    )
    if not settings.openrouter_api_key or not settings.openrouter_api_key.get_secret_value().strip():
        pytest.fail("Set FULCRUM_OPENROUTER_API_KEY in backend/.env.", pytrace=False)
    assert load_model_catalog(settings=settings).enabled_models()[model].provider_model == provider_model
    with TestClient(create_app(settings), base_url="https://testserver") as client:
        migrate(client.app.state.database_engine)
        client.app.state.access_store.create_user("owner", PASSWORD)
        login(client, "owner").raise_for_status()
        home = f"/workspaces/{workspace(client, 'OpenRouter smoke test')}"
        auth = _auth(_issue(client, home, ["generate"])["secret"])
        response = client.post(home + "/v1/chat/completions", headers=auth, json={
            "model": model, "max_completion_tokens": 512,
            "messages": [{"role": "user", "content": "What is the capital of France? Reply with only the city name."}],
        })
        assert response.is_success, response.json()
        result = response.json()
        assert result["model"] == model
        assert "paris" in result["choices"][0]["message"]["content"].lower()
        assert result["usage"]["total_tokens"] > 0
