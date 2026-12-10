import os

import httpx2
import pytest
from fastapi.testclient import TestClient

from fulcrum.config import Settings
from fulcrum.main import create_app
from fulcrum.model_catalog import load_model_catalog
from fulcrum.providers.registry import make_providers
from fulcrum.workspaces.migration import migrate

from test_groq_fallback import _generate_with_preference
from test_workspace_isolation import PASSWORD, login, workspace


_PROVIDERS = {
    "gemini": ("gemini:3.5-flash-lite", "generativelanguage.googleapis.com"),
    "groq": ("groq:gpt-oss-20b", "api.groq.com"),
    "openrouter": ("openrouter:lfm-3-1.7b", "openrouter.ai"),
}
_FAILURES = {
    "gemini": (503, "model_unavailable"),
    "groq": (429, "rate_limited"),
    "openrouter": (503, "unavailable"),
}


@pytest.mark.parametrize(("first", "second", "last"), [
    ("gemini", "groq", "openrouter"),
    ("groq", "openrouter", "gemini"),
    ("openrouter", "gemini", "groq"),
])
@pytest.mark.parametrize("live", [
    pytest.param(False, id="mocked"),
    pytest.param(True, id="live", marks=pytest.mark.skipif(
        os.environ.get("FULCRUM_RUN_LIVE_PROVIDER_FALLBACK") != "1",
        reason="Set FULCRUM_RUN_LIVE_PROVIDER_FALLBACK=1 to call the final provider.",
    )),
])
def test_fallback_tries_three_providers(tmp_path, monkeypatch, first, second, last, live):
    config = Settings(
        _env_file=".env" if live else None,
        database_url=f"sqlite:///{tmp_path / 'three-providers.db'}",
        redis_url=None, model_catalog_path=None,
        gemini_free_tier=True, groq_free_tier=True, openrouter_free_tier=True,
        routing_available_providers=list(_PROVIDERS), routing_exploration_rate=0,
        generation_max_retries=1, generation_timeout_seconds=25, generation_attempt_timeout_seconds=20,
        **({} if live else {f"{provider}_api_key": "example" for provider in _PROVIDERS}),
    )
    if live and any(not getattr(config, f"{provider}_api_key") for provider in _PROVIDERS):
        pytest.fail("Set the Gemini, Groq, and OpenRouter keys in backend/.env.", pytrace=False)
    model_ids = [_PROVIDERS[provider][0] for provider in (first, second, last)]
    catalog = load_model_catalog(settings=config)
    # Keep model IDs and prices real while fixing the fallback ranking for the test.
    catalog.models[model_ids[1]] = catalog.get(model_ids[1]).model_copy(
        update={"estimated_p95_latency_ms": 1},
    )
    catalog.models[model_ids[2]] = catalog.get(model_ids[2]).model_copy(
        update={"estimated_p95_latency_ms": 60_000, "quality": {}},
    )
    monkeypatch.setattr("fulcrum.main.load_model_catalog", lambda **_: catalog)
    contacted = []
    provider_by_host = {host: name for name, (_, host) in _PROVIDERS.items()}

    def adapters(settings, http):
        send = http.send

        async def intercept(request, **kwargs):
            provider = provider_by_host[request.url.host]
            contacted.append(provider)
            if provider != last:
                status, _ = _FAILURES[provider]
                body = {"error": {"status": "UNAVAILABLE", "message": "This model is currently experiencing high demand."}}
                return httpx2.Response(
                    status, request=request, headers={"Retry-After": "30"},
                    json=body if provider == "gemini" else {},
                )
            if live:
                return await send(request, **kwargs)
            if provider == "gemini":
                body = {
                    "candidates": [{"content": {"parts": [{"text": "Paris"}]}, "finishReason": "STOP"}],
                    "usageMetadata": {"promptTokenCount": 20, "candidatesTokenCount": 1, "totalTokenCount": 21},
                }
            else:
                body = {
                    "choices": [{"message": {"content": "Paris"}, "finish_reason": "stop"}],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 1, "total_tokens": 21},
                }
            return httpx2.Response(200, request=request, json=body)

        monkeypatch.setattr(http, "send", intercept)
        return make_providers(settings, http)

    monkeypatch.setattr("fulcrum.main.make_providers", adapters)
    with TestClient(create_app(config), base_url="https://testserver") as client:
        migrate(client.app.state.database_engine)
        client.app.state.access_store.create_user("owner", PASSWORD)
        login(client, "owner").raise_for_status()
        home = f"/workspaces/{workspace(client, 'Three-provider fallback')}"
        response = _generate_with_preference(client, home, catalog, *model_ids)
        payload = response.json()
        execution = payload["execution"]
        assert response.is_success, execution.get("error")
        assert payload["routing"]["decision"]["selected_model_id"] == model_ids[0]
        assert execution["served_model_id"] == model_ids[-1]
        assert "paris" in execution["result"]["text"].lower()
        assert execution["result"]["usage"]["total_tokens"] > 0
        history = client.get(f"{home}/routing/requests/{payload['request_id']}").raise_for_status().json()
        assert history["attempts"] == execution["attempts"]

    assert contacted == [first, second, last]
    assert [(a["error"]["upstream_status"], a["error"]["kind"]) for a in history["attempts"][:-1]] == [
        _FAILURES[first], _FAILURES[second],
    ]
    assert history["attempts"][-1]["estimated_cost_usd"] == "0"
