import csv
import io
from uuid import uuid4

import pytest
from workspace_client import TestClient

from fulcrum.storage.workspace import LEGACY_WORKSPACE_ID

from fulcrum.config import Settings
from fulcrum.main import create_app
from fulcrum.prompt_analysis import ComplexityLevel, TaskType
from fulcrum.storage.model_performance import PerformanceMetric


@pytest.fixture
def settings(tmp_path):
    return Settings(_env_file=None, database_url=f"sqlite:///{tmp_path / 'dashboard.db'}",
                    routing_available_providers={"mock"}, ollama_model="")


def test_models_label_measurements_and_match_capabilities_to_live_adapters(settings):
    with TestClient(create_app(settings)) as client:
        store = client.app.state.workspace_services(LEGACY_WORKSPACE_ID).performance_store
        store.initialize()
        store.record("mock:fast", TaskType.FACTUAL, ComplexityLevel.EASY, PerformanceMetric.P95_LATENCY_MS,
                     value=225, sample_count=21)
        generation = client.post("/routing/generate", json={"prompt": "What is the capital of France?"}).raise_for_status().json()
        client.put(f"/routing/requests/{generation['request_id']}/feedback", json={"rating": "positive"}).raise_for_status()
        response = client.get("/models?task=factual&complexity=easy").raise_for_status().json()
        models = {item["id"]: item for item in response["models"]}
        fast = models["mock:fast"]
        assert fast["available"]
        assert fast["performance"]["p95_latency_ms"] == {"source": "measured", "sample_count": 21, "value": 225.0}
        assert fast["feedback"] == {"positive": 1, "negative": 0}
        assert fast["learned_quality"] > fast["performance"]["quality"]["value"]
        assert not models["mock:reasoning"]["effective_capabilities"]
        assert not models["openai:terra"]["available"]
        assert any(node["provider"] == "mock" and node["health"] is not None for node in response["providers"])
        assert client.get("/models?task=unknown").status_code == 422


def test_rules_list_draft_comparison_and_priority_persist(settings):
    prompt = "What is the capital of France?"
    rules = [
        {"id": "reasoning", "action": {"type": "force_model", "model_id": "mock:reasoning"}},
        {"id": "fast", "action": {"type": "force_model", "model_id": "mock:fast"}},
    ]
    with TestClient(create_app(settings)) as client:
        assert client.get("/routing/rule-sets").json() == []
        preview = client.post("/routing/rule-sets/preview", json={"prompt": prompt, "rules": rules}).raise_for_status().json()
        assert preview["baseline"]["decision"]["selected_model_id"] == "mock:fast"
        assert preview["draft"]["decision"]["selected_model_id"] == "mock:reasoning"
        assert preview["draft"]["decision"]["rule_trace"][0]["status"] == "applied"
        assert client.get("/routing/rule-sets").json() == []
        assert client.get("/routing/requests").json()["items"] == []
        assert client.post("/routing/rule-sets/preview", json={"prompt": prompt, "rules": rules[:1] * 2}).status_code == 422
        saved = client.post("/routing/rule-sets", json={"rules": rules}).raise_for_status().json()
        client.put(f"/routing/rule-sets/{saved['id']}", json={"rules": rules[::-1]}).raise_for_status()

    with TestClient(create_app(settings)) as client:
        reopened, = client.get("/routing/rule-sets").raise_for_status().json()
        assert reopened["id"] == saved["id"]
        assert [item["id"] for item in reopened["rules"]] == ["fast", "reasoning"]
        preview = client.post("/routing/preview", json={"prompt": prompt, "rule_set_id": saved["id"]}).json()
        assert preview["decision"]["selected_model_id"] == "mock:fast"


def test_filtered_history_exports_all_pages_without_raw_request_data(settings):
    with TestClient(create_app(settings)) as client:
        store = client.app.state.workspace_services(LEGACY_WORKSPACE_ID).routing_history_store
        for index in range(104):
            row = store.begin(TaskType.FACTUAL, ComplexityLevel.EASY, {"test_private_marker": "ignore"})
            model = "mock:fast" if index < 103 else "=not-a-formula"
            store.finish(row, "completed", [], None, model, None)
        store.begin(TaskType.CODING, ComplexityLevel.HARD, {})
        filters = {"task": "factual", "status": "completed", "served_model_id": "mock:fast"}
        json_export = client.get("/routing/requests/export", params={**filters, "format": "json"}).raise_for_status()
        csv_export = client.get("/routing/requests/export", params=filters).raise_for_status()
        assert json_export.headers["content-disposition"] == 'attachment; filename="fulcrum-requests.json"'
        rows = json_export.json()
        cells = list(csv.DictReader(io.StringIO(csv_export.text)))
        assert len(rows) == 103
        assert [item["id"] for item in rows] == [item["id"] for item in cells]
        assert len({item["id"] for item in rows}) == 103
        assert "test_private_marker" not in json_export.text
        untrusted = client.get("/routing/requests/export", params={"served_model_id": "=not-a-formula"}).text
        assert next(csv.DictReader(io.StringIO(untrusted)))["served_model_id"] == "'=not-a-formula"


def test_benchmark_summaries_are_validated_persisted_and_preserve_group_metrics(settings):
    metrics = {"cases": 2, "pass_rate": 0.5, "mean_score": 0.7, "cost_coverage": 1,
               "known_cost_usd": "0.00023", "p95_latency_ms": None}
    body = {
        "benchmark": "routerbench", "execution": "replay", "case_count": 2, "seed": 42,
        "case_fingerprint_sha256": "a" * 64,
        "models": {"mock:fast": {"provider": "mock", "provider_model": "mock-fast"}},
        "summaries": [{"arm": "router:balanced", **metrics, "by_group": {"factual": metrics}}],
        "results": [{"ignored": "raw per-case data"}],
    }
    with TestClient(create_app(settings)) as client:
        assert client.get("/benchmarks").json() == []
        assert client.post("/benchmarks", json={**body, "case_count": 3}).status_code == 422
        result = client.post("/benchmarks", json=body).raise_for_status().json()
        assert result["report"]["summaries"][0]["by_group"]["factual"]["known_cost_usd"] == "0.00023"
        assert "results" not in result["report"]
        assert client.get(f"/benchmarks/{uuid4()}").status_code == 404

    with TestClient(create_app(settings)) as client:
        listing, = client.get("/benchmarks").raise_for_status().json()
        assert listing["id"] == result["id"] and "report" not in listing
        assert client.get(f"/benchmarks/{listing['id']}").raise_for_status().json() == result
