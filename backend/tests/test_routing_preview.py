import pytest
from fastapi.testclient import TestClient

from fulcrum.config import Settings
from fulcrum.main import create_app
from fulcrum.model_catalog import load_model_catalog
from fulcrum.prompt_analysis import ComplexityLevel, TaskType
from fulcrum.storage.database import make_engine
from fulcrum.storage.model_performance import MeasuredPerformanceStore, PerformanceMetric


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


def test_preview_uses_catalog_estimates_when_database_is_unavailable(settings, tmp_path):
    settings = settings.model_copy(update={"database_url": f"sqlite:///{tmp_path / 'missing' / 'routing.db'}"})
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


def test_preview_uses_configured_scoring_reference_points(settings):
    configured = settings.model_copy(update={"routing_latency_reference_ms": 1000})
    with TestClient(create_app(configured)) as client:
        response = client.post("/routing/preview", json={
            "prompt": "What is the capital of France?",
            "max_cost_usd": "0.001",
            "min_quality": 0.6,
        })
        schema = client.get("/openapi.json")

    assert response.status_code == 200, response.text
    decision = response.json()["decision"]
    assert decision["policy"]["latency_reference_ms"] == 1000
    assert decision["max_cost_usd"] == "0.001"
    assert decision["min_quality"] == 0.6
    selected = next(item for item in decision["candidates"] if item["status"] == "selected")
    assert selected["scores"]["easy"]["speed"] == pytest.approx(0.99)
    assert "post" in schema.json()["paths"]["/routing/preview"]
