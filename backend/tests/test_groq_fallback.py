import json
import os

import httpx2
import pytest
from fastapi.testclient import TestClient

from fulcrum.config import Settings
from fulcrum.main import create_app
from fulcrum.model_catalog import Provider, load_model_catalog
from fulcrum.providers.registry import make_providers
from fulcrum.workspaces.migration import migrate

from test_workspace_isolation import PASSWORD, VERIFIED, login, workspace


_GROQ_MODELS = {
    "groq:gpt-oss-20b": "openai/gpt-oss-20b",
    "groq:gpt-oss-120b": "openai/gpt-oss-120b",
    "groq:qwen3.8-27b": "qwen/qwen3.8-27b",
}
_MODELS = {
    Provider.GEMINI: ("gemini:hydrogen", "gemini-4-hydrogen", "generativelanguage.googleapis.com"),
    Provider.GROQ: ("groq:gpt-oss-20b", "openai/gpt-oss-20b", "api.groq.com"),
}
_HEALTHY_GEMINI = ("gemini:3.5-flash-lite", "gemini-3.5-flash-lite", "generativelanguage.googleapis.com")


def test_groq_free_tier_catalog():
    settings = Settings(_env_file=None, model_catalog_path=None, gemini_free_tier=False, groq_free_tier=True)
    catalog = load_model_catalog(settings=settings)
    enabled = catalog.enabled_models()
    assert set(enabled) == {"mock:fast", "mock:reasoning", *_GROQ_MODELS}
    for model_id, provider_id in _GROQ_MODELS.items():
        assert enabled[model_id].provider == Provider.GROQ
        assert enabled[model_id].provider_model == provider_id
        assert enabled[model_id].estimate_token_cost(100, 100) == 0


def _generate_with_preference(client, home, catalog, first_model, *fallback_models):
    rules = [{"id": "prefer-primary", "action": {
        "type": "prefer_model", "model_id": first_model, "boost": 1.0,
    }}]
    rules.extend(
        {"id": f"exclude-{index}", "action": {"type": "exclude_model", "model_id": model_id}}
        for index, model_id in enumerate(catalog.models)
        if model_id not in {first_model, *fallback_models}
    )
    rule_set = client.post(home + "/routing/rule-sets", headers=VERIFIED, json={
        "rules": rules,
    }).raise_for_status().json()
    return client.post(home + "/routing/generate", headers=VERIFIED, json={
        "prompt": "What is the capital of France? Reply with only the city name.",
        "max_output_tokens": 512,
        "max_cost_usd": "0",
        "rule_set_id": rule_set["id"],
    })


@pytest.mark.parametrize("primary_name", [Provider.GEMINI, Provider.GROQ])
@pytest.mark.parametrize("live", [
    pytest.param(False, id="mocked"),
    pytest.param(True, id="live", marks=pytest.mark.skipif(
        os.environ.get("FULCRUM_RUN_LIVE_GROQ_FALLBACK") != "1",
        reason="Set FULCRUM_RUN_LIVE_GROQ_FALLBACK=1 to call the real fallback provider.",
    )),
])
def test_cross_provider_fallback(tmp_path, monkeypatch, primary_name, live):
    settings = Settings(
        _env_file=".env" if live else None,
        database_url=f"sqlite:///{tmp_path / 'fallback.db'}", redis_url=None,
        **({} if live else {"groq_api_key": "test-groq", "gemini_api_key": "test-gemini"}),
        model_catalog_path=None, gemini_free_tier=True, groq_free_tier=True,
        routing_available_providers=["gemini", "groq"], routing_exploration_rate=0,
        generation_max_retries=1, generation_attempt_timeout_seconds=15, generation_timeout_seconds=25,
    )
    for key in (settings.groq_api_key, settings.gemini_api_key):
        if not key or not key.get_secret_value().strip():
            pytest.fail("The live fallback test requires both provider keys.", pytrace=False)

    primary_id, primary_model, primary_host = _MODELS[primary_name]
    fallback_id, fallback_model, fallback_host = _MODELS[Provider.GROQ] if primary_name == Provider.GEMINI else _HEALTHY_GEMINI
    status, kind = (503, "model_unavailable") if primary_name == Provider.GEMINI else (429, "rate_limited")
    requests = []

    def adapters(config, http):
        send = http.send

        async def intercept(request, **kwargs):
            host = request.url.host
            assert host in {primary_host, fallback_host}
            requests.append(host)
            is_gemini = host == _MODELS[Provider.GEMINI][2]
            model = primary_model if host == primary_host else fallback_model
            if is_gemini:
                assert request.url.path == f"/v1beta/models/{model}:generateContent"
            else:
                assert request.url.path == "/openai/v1/chat/completions"
                assert json.loads(request.content)["model"] == model
            if host == primary_host:
                if status == 503:
                    return httpx2.Response(status, request=request, json={"error": {
                        "status": "UNAVAILABLE", "message": "This model is currently experiencing high demand.",
                    }})
                return httpx2.Response(status, request=request, headers={"Retry-After": "30"})
            if live:
                return await send(request, **kwargs)
            if is_gemini:
                return httpx2.Response(200, request=request, json={
                    "candidates": [{"content": {"parts": [{"text": "Paris"}]}, "finishReason": "STOP"}],
                    "usageMetadata": {"promptTokenCount": 20, "candidatesTokenCount": 1, "totalTokenCount": 21},
                })
            return httpx2.Response(200, request=request, json={
                "choices": [{"message": {"content": "Paris"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 20, "completion_tokens": 1, "total_tokens": 21},
            })

        monkeypatch.setattr(http, "send", intercept)
        return make_providers(config, http)

    monkeypatch.setattr("fulcrum.main.make_providers", adapters)
    with TestClient(create_app(settings), base_url="https://testserver") as client:
        migrate(client.app.state.database_engine)
        client.app.state.access_store.create_user("owner", PASSWORD)
        login(client, "owner").raise_for_status()
        home = f"/workspaces/{workspace(client, 'Provider fallback')}"
        result = _generate_with_preference(client, home, client.app.state.model_catalog, primary_id, fallback_id)
        payload = result.json()
        execution = payload["execution"]
        assert result.is_success, execution.get("error")
        assert payload["routing"]["decision"]["selected_model_id"] == primary_id
        assert execution["served_model_id"] == fallback_id
        assert "paris" in execution["result"]["text"].lower()
        assert execution["result"]["usage"]["input_tokens"] > 0
        assert execution["result"]["usage"]["output_tokens"] > 0
        assert requests == [primary_host, fallback_host]

        attempts = execution["attempts"]
        assert [(attempt["model_id"], attempt["status"]) for attempt in attempts] == [
            (primary_id, "failed"), (fallback_id, "completed"),
        ]
        assert attempts[0]["error"]["kind"] == kind
        assert attempts[0]["error"]["upstream_status"] == status
        assert attempts[1]["estimated_cost_usd"] == "0"
        history = client.get(f"{home}/routing/requests/{payload['request_id']}").raise_for_status().json()
        assert history["attempts"] == attempts
