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
from test_workspace_keys import _auth, _issue


_MODELS = [
    ("gemini:hydrogen", "gemini-4-hydrogen"),
    ("gemini:3.8-flash", "gemini-3.8-flash"),
    ("gemini:3.6-flash", "gemini-3.6-flash"),
    ("gemini:3.5-flash-lite", "gemini-3.5-flash-lite"),
    ("gemini:flash-lite", "gemini-3.1-flash-lite"),
    ("gemini:gemma-4-26b", "gemma-4-26b-a4b-it"),
]


@pytest.mark.parametrize("model_id, provider_model", _MODELS)
@pytest.mark.parametrize("live", [
    pytest.param(False, id="mocked"),
    pytest.param(True, id="live", marks=pytest.mark.skipif(
        os.environ.get("FULCRUM_RUN_LIVE_GEMINI_TEST") != "1",
        reason="Set FULCRUM_RUN_LIVE_GEMINI_TEST=1 to use the Gemini API.",
    )),
])
def test_gemini_generation(tmp_path, monkeypatch, model_id, provider_model, live):
    overrides = {
        "database_url": f"sqlite:///{tmp_path / 'gemini.db'}",
        "model_catalog_path": None,
        "gemini_free_tier": True,
        "routing_available_providers": ["gemini"],
        "generation_max_retries": 0,
        "generation_timeout_seconds": 40,
        "generation_attempt_timeout_seconds": 35,
    }
    if live:
        settings = Settings(**overrides)
        if not settings.gemini_api_key or not settings.gemini_api_key.get_secret_value().strip():
            pytest.fail("Set FULCRUM_GEMINI_API_KEY in the environment or backend/.env.", pytrace=False)
        with httpx2.Client(timeout=15) as http:
            response = http.get(
                f"https://generativelanguage.googleapis.com/v1beta/models/{provider_model}",
                headers={"x-goog-api-key": settings.gemini_api_key.get_secret_value()},
            )
        assert response.is_success, f"Google models.get for {provider_model}: HTTP {response.status_code}"
        assert response.json()["name"] == f"models/{provider_model}"
        assert "generateContent" in response.json()["supportedGenerationMethods"]
    else:
        settings = Settings(_env_file=None, gemini_api_key="example", **overrides)

        def reply(request):
            assert request.url.host == "generativelanguage.googleapis.com"
            assert request.url.path == f"/v1beta/models/{provider_model}:generateContent"
            assert request.headers["x-goog-api-key"] == "example"
            body = json.loads(request.content)
            assert body["contents"][0]["role"] == "user"
            assert body["generationConfig"]["maxOutputTokens"] == 2048
            assert body["systemInstruction"]["parts"] == [{"text": "Answer concisely."}]
            return httpx2.Response(200, json={
                "candidates": [{"content": {"parts": [{"text": "Paris"}]}, "finishReason": "STOP"}],
                "usageMetadata": {"promptTokenCount": 20, "candidatesTokenCount": 1, "totalTokenCount": 21},
            })

        mock_client = httpx2.AsyncClient(transport=httpx2.MockTransport(reply))
        monkeypatch.setattr("fulcrum.main.make_providers", lambda config, _: make_providers(config, mock_client))

    catalog = load_model_catalog(settings=settings)
    model = catalog.enabled_models()[model_id]
    assert model.provider == Provider.GEMINI
    assert model.provider_model == provider_model
    assert model.estimate_token_cost(100, 100) == 0

    with TestClient(create_app(settings), base_url="https://testserver") as client:
        migrate(client.app.state.database_engine)
        client.app.state.access_store.create_user("owner", PASSWORD)
        login(client, "owner").raise_for_status()
        home = f"/workspaces/{workspace(client, 'Gemini smoke test')}"
        auth = _auth(_issue(client, home, ["generate"])["secret"])
        response = client.post(home + "/v1/chat/completions", headers=auth, json={
            "model": model_id,
            "messages": [
                {"role": "system", "content": "Answer concisely."},
                {"role": "user", "content": "What is the capital of France? Reply with only the city name."},
            ],
            "max_completion_tokens": 2048,
        })
        assert response.is_success, response.json()
        result = response.json()
        assert result["model"] == model_id
        assert "paris" in result["choices"][0]["message"]["content"].lower()
        assert result["usage"]["prompt_tokens"] > 0
        assert result["usage"]["completion_tokens"] > 0


def _route_preferring_hydrogen(client, home):
    rules = client.post(home + "/routing/rule-sets", headers=VERIFIED, json={
        "rules": [{"id": "prefer-hydrogen", "action": {
            "type": "prefer_model", "model_id": "gemini:hydrogen", "boost": 1.0,
        }}],
    }).raise_for_status().json()
    return client.post(home + "/routing/generate", headers=VERIFIED, json={
        "prompt": "What is the capital of France? Reply with only the city name.",
        "max_output_tokens": 2048,
        "rule_set_id": rules["id"],
    })


@pytest.mark.parametrize("model_overload", [True, False], ids=["model-overload", "provider-outage"])
def test_gemini_503_fallback(tmp_path, monkeypatch, model_overload):
    settings = Settings(
        _env_file=None, database_url=f"sqlite:///{tmp_path / 'fallback.db'}",
        gemini_api_key="example", gemini_free_tier=True, routing_available_providers=["gemini"],
        generation_max_retries=1, provider_circuit_failure_threshold=1, routing_exploration_rate=0,
    )
    contacted = []

    def reply(request):
        model = request.url.path.split("/")[-1].removesuffix(":generateContent")
        contacted.append(model)
        if model == "gemini-4-hydrogen":
            message = "This model is currently experiencing high demand." if model_overload else "Service unavailable."
            return httpx2.Response(503, json={"error": {"code": 503, "status": "UNAVAILABLE", "message": message}})
        return httpx2.Response(200, json={
            "candidates": [{"content": {"parts": [{"text": "Paris"}]}, "finishReason": "STOP"}],
            "usageMetadata": {"promptTokenCount": 20, "candidatesTokenCount": 1, "totalTokenCount": 21},
        })

    mock_client = httpx2.AsyncClient(transport=httpx2.MockTransport(reply))
    monkeypatch.setattr("fulcrum.main.make_providers", lambda config, _: make_providers(config, mock_client))
    with TestClient(create_app(settings), base_url="https://testserver") as client:
        migrate(client.app.state.database_engine)
        client.app.state.access_store.create_user("owner", PASSWORD)
        login(client, "owner").raise_for_status()
        home = f"/workspaces/{workspace(client, 'Gemini fallback')}"
        response = _route_preferring_hydrogen(client, home)
        payload = response.json()
        assert payload["routing"]["decision"]["selected_model_id"] == "gemini:hydrogen"
        execution = payload["execution"]
        attempts = execution["attempts"]
        assert attempts[0]["error"]["upstream_status"] == 503
        if model_overload:
            assert response.is_success
            assert execution["status"] == "completed"
            assert execution["served_model_id"] != "gemini:hydrogen"
            assert attempts[0]["error"]["kind"] == "model_unavailable"
            assert attempts[1]["status"] == "completed"
            assert len(contacted) == 2
        else:
            assert execution["status"] == "failed"
            assert attempts[0]["error"]["kind"] == "unavailable"
            assert all(attempt["status"] == "skipped" for attempt in attempts[1:])
            assert contacted == ["gemini-4-hydrogen"]
