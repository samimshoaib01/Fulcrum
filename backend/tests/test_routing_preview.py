import pytest
from workspace_client import TestClient

from fulcrum.config import Settings
from fulcrum.main import create_app
from fulcrum.model_catalog import load_model_catalog
from fulcrum.prompt_analysis import ComplexityLevel, TaskType
from fulcrum.storage.database import make_engine
from fulcrum.storage.model_performance import MeasuredPerformanceStore, PerformanceMetric
from fulcrum.storage.routing_history import RoutingHistoryStore


@pytest.fixture
def settings(tmp_path):
    return Settings(
        _env_file=None,
        database_url=f"sqlite:///{tmp_path / 'routing.db'}",
        routing_available_providers={"mock"},
        ollama_model="",
    )


def test_preview_analyzes_the_prompt_and_returns_ranking_and_rejections(settings):
    with TestClient(create_app(settings)) as client:
        response = client.post("/routing/preview", json={
            "prompt": "What is the capital of France?",
            "preference": "quality",
            "input_tokens": 32,
        })

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["analysis"]["task_type"] == "factual"
    assert body["input_tokens_source"] == "provided"
    assert not body["measurements_available"]
    decision = body["decision"]
    assert decision["input_tokens"] == 32
    assert decision["selected_model_id"] == "mock:fast"
    assert decision["fallback_model_ids"] == ["mock:reasoning"]
    candidates = {item["model_id"]: item for item in decision["candidates"]}
    assert candidates["mock:fast"]["scores"]["easy"]["expected_quality"]["source"] == "estimate"
    assert candidates["mock:reasoning"]["status"] == "fallback"
    assert {r["code"] for r in candidates["openai:terra"]["reasons"]} >= {"disabled", "provider_unavailable"}


def test_no_eligible_models_is_an_explainable_preview_result(settings):
    with TestClient(create_app(settings)) as client:
        response = client.post("/routing/preview", json={
            "prompt": "Describe this screenshot.",
            "attachments": ["image"],
            "input_tokens": 300,
        })

    assert response.status_code == 200, response.text
    decision = response.json()["decision"]
    assert decision["status"] == "no_eligible_models"
    assert decision["selected_model_id"] is None
    assert decision["fallback_model_ids"] == []
    assert all(item["status"] == "rejected" for item in decision["candidates"])
    assert decision["required_capabilities"] == ["vision"]
    mock = next(item for item in decision["candidates"] if item["model_id"] == "mock:fast")
    assert mock["reasons"][0]["code"] == "missing_capabilities"


def test_preview_requests_clarification_when_details_are_missing(settings):
    with TestClient(create_app(settings)) as client:
        body = client.post("/routing/preview", json={"prompt": "Fix my code."}).json()

    assert body["analysis"]["needs_clarification"]
    assert body["decision"]["status"] == "needs_clarification"
    assert body["decision"]["reasons"][0]["code"] == "missing_prompt_details"
    assert body["decision"]["candidates"] == []


def test_preview_can_rank_using_sqlite_measurements(settings):
    engine = make_engine(settings.database_url)
    try:
        store = MeasuredPerformanceStore(engine, load_model_catalog(settings=settings))
        store.initialize()
        store.record(
            "mock:reasoning", TaskType.FACTUAL, ComplexityLevel.EASY,
            PerformanceMetric.QUALITY, value=0.99, sample_count=10,
        )
    finally:
        engine.dispose()

    with TestClient(create_app(settings)) as client:
        response = client.post("/routing/preview", json={
            "prompt": "What is the capital of France?",
            "preference": "quality",
        })

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["measurements_available"]
    assert body["input_tokens_source"] == "estimate"
    assert body["decision"]["selected_model_id"] == "mock:reasoning"
    model = next(item for item in body["decision"]["candidates"] if item["status"] == "selected")
    assert model["scores"]["easy"]["expected_quality"] == {
        "value": 0.99, "source": "measured", "sample_count": 10,
    }


def test_preview_uses_catalog_estimates_when_measurements_are_unavailable(settings, monkeypatch):
    from sqlalchemy.exc import OperationalError

    def unavailable(*args):
        raise OperationalError("select", {}, RuntimeError("database unavailable"))

    monkeypatch.setattr(MeasuredPerformanceStore, "lookup", unavailable)
    with TestClient(create_app(settings)) as client:
        response = client.post("/routing/preview", json={"prompt": "What is the capital of France?"})

    assert response.status_code == 200, response.text
    assert not response.json()["measurements_available"]
    assert response.json()["decision"]["status"] == "selected"


@pytest.mark.parametrize("data", [
    {"prompt": "   "},
    {"prompt": "Look at this image", "attachments": ["image"]},
    {"prompt": "What is Python?", "expected_output_tokens": 100, "max_output_tokens": 50},
    {"prompt": "What is Python?", "input_tokens": -1},
    {"prompt": "What is Python?", "max_cost_usd": "-0.01"},
])
def test_preview_validates_request_inputs(settings, data):
    with TestClient(create_app(settings)) as client:
        assert client.post("/routing/preview", json=data).status_code == 422


def test_preview_explains_eligible_pool_normalization(settings):
    with TestClient(create_app(settings)) as client:
        response = client.post("/routing/preview", json={
            "prompt": "What is the capital of France?",
            "max_cost_usd": "0.001",
            "min_quality": 0.6,
        })
        schema = client.get("/openapi.json")

    assert response.status_code == 200, response.text
    decision = response.json()["decision"]
    assert decision["normalization"]["latency_pivots_ms"]["easy"] == 10
    assert decision["normalization"]["cost_pivot_usd"] == "0"
    assert decision["max_cost_usd"] == "0.001"
    assert decision["min_quality"] == 0.6
    selected = next(item for item in decision["candidates"] if item["status"] == "selected")
    assert selected["scores"]["easy"]["speed"] == 0.5
    rejected = next(item for item in decision["candidates"] if item["model_id"] == "mock:reasoning")
    assert rejected["reasons"][0]["code"] == "quality_unknown"
    assert "post" in schema.json()["paths"]["/workspaces/{workspace_id}/routing/preview"]


def test_preview_reads_served_attempt_latency_and_usage_from_existing_history(settings):
    engine = make_engine(settings.database_url)
    try:
        store = RoutingHistoryStore(engine)
        for i in range(21):
            request_id = store.begin(TaskType.FACTUAL, ComplexityLevel.EASY, {})
            store.finish(request_id, "completed", [
                {"model_id": "mock:fast", "status": "failed", "elapsed_ms": 9900, "usage": {"output_tokens": 9999}},
                {"model_id": "mock:reasoning", "status": "completed", "elapsed_ms": 100 + i,
                 "usage": {"output_tokens": 25 + i}},
            ], None, "mock:reasoning", "mock-reasoning" if i < 20 else "older-version")
    finally:
        engine.dispose()

    with TestClient(create_app(settings)) as client:
        response = client.post("/routing/preview", json={"prompt": "What is the capital of France?"}).raise_for_status()
    decision = response.json()["decision"]
    candidates = {item["model_id"]: item for item in decision["candidates"]}
    assert candidates["mock:reasoning"]["scores"]["easy"]["p95_latency_ms"] == {
        "value": 118, "source": "measured", "sample_count": 20,
    }
    assert candidates["mock:reasoning"]["expected_output_tokens"] == 34
    assert candidates["mock:reasoning"]["output_tokens_source"] == "measured"
    assert candidates["mock:fast"]["scores"]["easy"]["p95_latency_ms"]["source"] == "estimate"


_FORCE_CODING = {
    "id": "force-coding",
    "when": {"task_type": "coding"},
    "action": {"type": "force_model", "model_id": "mock:fast"},
}
_CODING_PROMPT = "Debug this Python function and add a regression test."


def test_saved_rule_sets_persist_across_app_lifetimes_and_replace_in_order(settings):
    with TestClient(create_app(settings)) as client:
        response = client.post("/routing/rule-sets", json={"rules": [_FORCE_CODING]})
        assert response.status_code == 201, response.text
        rule_set_id = response.json()["id"]
        other = client.post("/routing/rule-sets", json={"rules": []}).json()["id"]
        assert other != rule_set_id

    with TestClient(create_app(settings)) as client:
        stored = client.get(f"/routing/rule-sets/{rule_set_id}")
        assert stored.status_code == 200
        assert stored.json()["rules"][0]["id"] == "force-coding"

        body = {"prompt": _CODING_PROMPT, "rule_set_id": rule_set_id, "input_tokens": 180}
        response = client.post("/routing/preview", json=body)
        assert response.status_code == 200, response.text
        preview = response.json()
        assert preview["rule_set_id"] == rule_set_id
        assert preview["decision"]["selected_model_id"] == "mock:fast"
        assert preview["decision"]["fallback_model_ids"] == []
        assert preview["decision"]["rule_trace"][0]["rule_id"] == "force-coding"

        replacement = [
            {"id": "force-reasoning", "action": {"type": "force_model", "model_id": "mock:reasoning"}},
            _FORCE_CODING,
        ]
        updated = client.put(f"/routing/rule-sets/{rule_set_id}", json={"rules": replacement})
        assert updated.status_code == 200, updated.text
        assert [rule["id"] for rule in updated.json()["rules"]] == ["force-reasoning", "force-coding"]
        revised = client.post("/routing/preview", json=body).json()["decision"]
        assert revised["selected_model_id"] == "mock:reasoning"
        assert [trace["status"] for trace in revised["rule_trace"]] == ["applied", "skipped"]
        assert client.get(f"/routing/rule-sets/{other}").json()["rules"] == []

        client.put(f"/routing/rule-sets/{rule_set_id}", json={"rules": []}).raise_for_status()
        assert client.post("/routing/preview", json=body).json()["decision"]["rule_trace"] == []


def test_saved_force_with_missing_capabilities_returns_explained_no_match(settings):
    with TestClient(create_app(settings)) as client:
        saved = client.post("/routing/rule-sets", json={"rules": [_FORCE_CODING]}).json()
        response = client.post("/routing/preview", json={
            "prompt": _CODING_PROMPT,
            "rule_set_id": saved["id"],
            "required_capabilities": ["structured_output"],
        })

    assert response.status_code == 200, response.text
    decision = response.json()["decision"]
    assert decision["status"] == "no_eligible_models"
    assert decision["fallback_model_ids"] == []
    assert decision["reasons"][0]["rule_ids"] == ["force-coding"]


@pytest.mark.parametrize("rules", [
    [_FORCE_CODING, _FORCE_CODING],
    [{"id": "force-unknown", "action": {"type": "force_model", "model_id": "mock:unknown"}}],
    [{"id": "invalid-cap", "action": {"type": "max_cost", "max_cost_usd": "-1"}}],
    [{"id": "invalid-condition", "when": {"complexity": "extreme"},
      "action": {"type": "force_model", "model_id": "mock:fast"}}],
    [{"id": "invalid-boost", "action": {"type": "prefer_model", "model_id": "mock:fast", "boost": 2}}],
])
def test_rule_set_rejects_invalid_rules(settings, rules):
    with TestClient(create_app(settings)) as client:
        assert client.post("/routing/rule-sets", json={"rules": rules}).status_code == 422


def test_unknown_rule_set_returns_404_without_routing(settings):
    rule_set_id = "52251401-4083-4cc1-9874-8702a54b6abc"
    with TestClient(create_app(settings)) as client:
        assert client.get(f"/routing/rule-sets/{rule_set_id}").status_code == 404
        assert client.put(f"/routing/rule-sets/{rule_set_id}", json={"rules": []}).status_code == 404
        response = client.post("/routing/preview", json={"prompt": _CODING_PROMPT, "rule_set_id": rule_set_id})

    assert response.status_code == 404
    assert "decision" not in response.json()


def test_rule_database_failure_returns_503_without_ignoring_requested_rules(settings, monkeypatch):
    from sqlalchemy.exc import OperationalError
    from fulcrum.storage.routing_rules import RoutingRuleStore

    def unavailable(*args):
        raise OperationalError("select", {}, RuntimeError("database unavailable"))

    monkeypatch.setattr(RoutingRuleStore, "create", unavailable)
    monkeypatch.setattr(RoutingRuleStore, "get", unavailable)
    with TestClient(create_app(settings)) as client:
        assert client.post("/routing/rule-sets", json={"rules": [_FORCE_CODING]}).status_code == 503
        response = client.post("/routing/preview", json={
            "prompt": _CODING_PROMPT,
            "rule_set_id": "52251401-4083-4cc1-9874-8702a54b6abc",
        })

    assert response.status_code == 503
    assert "decision" not in response.json()
