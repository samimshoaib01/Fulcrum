import os

import pytest
from workspace_client import TestClient

from fulcrum.config import Settings
from fulcrum.main import create_app
from fulcrum.model_catalog import Provider
from fulcrum.providers.types import ErrorKind, ProviderError


@pytest.fixture
def settings(tmp_path):
    return Settings(
        _env_file=None, database_url=f"sqlite:///{tmp_path / 'generation.db'}",
        ollama_model="", routing_available_providers={"mock"},
    )


def test_mock_generation_returns_the_route_and_usage(settings):
    with TestClient(create_app(settings)) as client:
        response = client.post("/routing/generate", json={
            "prompt": "What is the capital of France?",
            "input_tokens": 10,
            "max_output_tokens": 2,
        })
        schema = client.get("/openapi.json").json()

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["routing"]["decision"]["selected_model_id"] == "mock:fast"
    execution = body["execution"]
    assert execution["status"] == "completed"
    assert execution["served_model_id"] == "mock:fast"
    assert execution["result"]["finish_reason"] == "length"
    assert execution["result"]["usage"]["output_tokens"] == 2
    assert execution["attempts"][0]["estimated_cost_usd"] == "0"
    assert "/workspaces/{workspace_id}/routing/generate" in schema["paths"]


def test_generation_filters_catalog_capability_when_adapter_does_not_support_it(settings):
    with TestClient(create_app(settings)) as client:
        response = client.post("/routing/generate", json={
            "prompt": "What is the capital of France?",
            "required_capabilities": ["structured_output"],
        })

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["execution"]["status"] == "no_eligible_models"
    assert body["execution"]["attempts"] == []
    candidates = {model["model_id"]: model for model in body["routing"]["decision"]["candidates"]}
    assert "adapter_missing_capabilities" in {
        reason["code"] for reason in candidates["mock:reasoning"]["reasons"]
    }


def test_generate_respects_a_saved_force_rule(settings):
    with TestClient(create_app(settings)) as client:
        rule_set = client.post("/routing/rule-sets", json={
            "rules": [{"id": "requested-model", "action": {"type": "force_model", "model_id": "mock:reasoning"}}],
        }).json()
        response = client.post("/routing/generate", json={
            "prompt": "What is the capital of France?",
            "rule_set_id": rule_set["id"],
        })

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["routing"]["decision"]["fallback_model_ids"] == []
    assert body["execution"]["served_model_id"] == "mock:reasoning"
    assert len(body["execution"]["attempts"]) == 1


@pytest.mark.parametrize(("kind", "status"), [(ErrorKind.TIMEOUT, 504), (ErrorKind.AUTHENTICATION, 502)])
def test_generation_errors_use_the_same_response_shape(settings, monkeypatch, kind, status):
    class FaultyMock:
        capabilities = frozenset()

        async def generate(self, _):
            raise ProviderError(kind, upstream_status=401 if kind == ErrorKind.AUTHENTICATION else None)

    monkeypatch.setattr("fulcrum.main.make_providers", lambda *_: {Provider.MOCK: FaultyMock()})
    with TestClient(create_app(settings)) as client:
        response = client.post("/routing/generate", json={"prompt": "What is the capital of France?"})

    assert response.status_code == status, response.text
    body = response.json()
    assert body["routing"]["decision"]["status"] == "selected"
    assert body["execution"]["status"] == "failed"
    assert body["execution"]["error"]["kind"] == kind
    assert body["execution"]["attempts"][0]["usage"] is None


def test_live_ollama_generation_returns_real_text_and_usage(settings, tmp_path):
    if os.environ.get("FULCRUM_RUN_LIVE_OLLAMA_TEST") != "1":
        pytest.skip("Set FULCRUM_RUN_LIVE_OLLAMA_TEST=1 to use a real Ollama server.")
    live = Settings()
    assert live.ollama_model
    catalog = tmp_path / "ollama.toml"
    catalog.write_text(f'''
[models."ollama:live-test"]
provider = "ollama"
provider_model = {live.ollama_model!r}
context_window_tokens = 4096
max_output_tokens = 128
input_usd_per_million_tokens = "0"
output_usd_per_million_tokens = "0"
estimated_p95_latency_ms = 4000
quality.factual = {{ default = 0.65 }}
''')
    configured = settings.model_copy(update={
        "model_catalog_path": catalog,
        "routing_available_providers": frozenset({"ollama"}),
        "ollama_endpoint": live.ollama_endpoint,
        "ollama_api_key": live.ollama_api_key,
        "generation_attempt_timeout_seconds": 25.0,
    })
    with TestClient(create_app(configured)) as client:
        response = client.post("/routing/generate", json={
            "prompt": "What is the capital of France?",
            "max_output_tokens": 64,
        })

    assert response.status_code == 200, response.text
    execution = response.json()["execution"]
    assert execution["status"] == "completed"
    assert execution["served_model_id"] == "ollama:live-test"
    assert "paris" in execution["result"]["text"].lower()
    usage = execution["result"]["usage"]
    assert usage["input_tokens"] > 0
    assert usage["output_tokens"] > 0
    assert usage["total_tokens"] == usage["input_tokens"] + usage["output_tokens"]


def test_generation_excludes_hosted_model_without_a_key(settings, tmp_path):
    catalog = tmp_path / "groq.toml"
    catalog.write_text('''
[models."groq:example"]
provider = "groq"
provider_model = "model-id"
context_window_tokens = 4096
max_output_tokens = 1024
input_usd_per_million_tokens = "0.17"
output_usd_per_million_tokens = "0.36"
estimated_p95_latency_ms = 800
''')
    configured = settings.model_copy(update={
        "model_catalog_path": catalog,
        "routing_available_providers": frozenset({"groq"}),
        "groq_api_key": None,
    })
    with TestClient(create_app(configured)) as client:
        response = client.post("/routing/generate", json={"prompt": "What is the capital of France?"})

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["execution"]["status"] == "no_eligible_models"
    assert body["execution"]["attempts"] == []
    assert body["routing"]["decision"]["candidates"][0]["reasons"][0]["code"] == "provider_unavailable"


def test_provider_health_endpoint_tracks_failures_and_open_circuit(settings, monkeypatch):
    class OfflineMock:
        capabilities = frozenset()
        calls = 0

        async def generate(self, _):
            self.calls += 1
            raise ProviderError(ErrorKind.UNAVAILABLE)

    adapter = OfflineMock()
    monkeypatch.setattr("fulcrum.main.make_providers", lambda *_: {Provider.MOCK: adapter})
    configured = settings.model_copy(update={
        "generation_max_retries": 0,
        "provider_circuit_failure_threshold": 1,
    })
    with TestClient(create_app(configured)) as client:
        before = client.get("/routing/provider-health").json()
        assert before[0]["circuit"] == "closed"
        response = client.post("/routing/generate", json={"prompt": "What is the capital of France?"})
        assert response.status_code == 502
        health = client.get("/routing/provider-health").json()
        unavailable = client.post("/routing/generate", json={"prompt": "What is the capital of France?"})

    assert unavailable.status_code == 503
    assert unavailable.json()["execution"]["error"]["kind"] == "circuit_open"
    assert health[0]["circuit"] == "open"
    assert health[0]["consecutive_failures"] == 1
    assert health[0]["failed_attempts"] == 1
    assert health[0]["retry_after_seconds"] > 0
    assert health[0]["last_error"] == "unavailable"
    assert adapter.calls == 1
