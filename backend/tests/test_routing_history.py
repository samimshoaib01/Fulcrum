from concurrent.futures import ThreadPoolExecutor
from random import Random
from uuid import uuid4

import pytest
from workspace_client import TestClient
from sqlalchemy.exc import OperationalError

from fulcrum.config import Settings
from fulcrum.main import create_app
from fulcrum.model_catalog import Provider
from fulcrum.prompt_analysis import ComplexityLevel, TaskType
from fulcrum.providers.types import ErrorKind, GenerationResult, ProviderError, TokenUsage
from fulcrum.routing.learning import ThompsonExploration
from fulcrum.storage.database import make_engine
from fulcrum.storage.routing_history import Rating, RoutingHistoryStore


_PROMPT = "What is the capital of France?"
_BUCKET = ("mock:a", "version-a", ComplexityLevel.EASY)


@pytest.fixture
def settings(tmp_path):
    path = tmp_path / "models.toml"
    models = []
    for label, quality in (("a", 0.80), ("b", 0.78)):
        models.append(f'''
[models."mock:{label}"]
provider = "mock"
provider_model = "version-{label}"
context_window_tokens = 4096
max_output_tokens = 1024
input_usd_per_million_tokens = "0"
output_usd_per_million_tokens = "0"
estimated_p95_latency_ms = 10
quality.factual = {{ default = {quality} }}
''')
    path.write_text("".join(models))
    return Settings(
        _env_file=None, model_catalog_path=path, database_url=f"sqlite:///{tmp_path / 'history.db'}",
        routing_available_providers={"mock"}, ollama_model="", routing_exploration_rate=0,
    )


def _scores(body):
    return {
        model["model_id"]: model["scores"]["easy"]
        for model in body["decision"]["candidates"] if "easy" in model["scores"]
    }


def test_generation_records_exploration_and_preview_keeps_the_baseline(settings, monkeypatch):
    class ControlledDraws(Random):
        def betavariate(self, alpha, beta):
            return 0.65 if alpha >= 15.8 else 0.95

    monkeypatch.setattr("fulcrum.main.ThompsonExploration", lambda rate: ThompsonExploration(rate, rng=ControlledDraws()))
    settings = settings.model_copy(update={"routing_exploration_rate": 1})
    with TestClient(create_app(settings)) as client:
        preview = client.post("/routing/preview", json={"prompt": _PROMPT}).json()["decision"]
        assert preview["selected_model_id"] == "mock:a"
        assert preview["exploration"] is None

        generation = client.post("/routing/generate", json={"prompt": _PROMPT}).json()
        decision = generation["routing"]["decision"]
        trace = decision["exploration"]
        assert trace["reason"] == "sampled"
        assert trace["rate"] == 1
        assert trace["baseline_model_id"] == "mock:a"
        assert trace["chosen_model_id"] == decision["selected_model_id"] == "mock:b"
        assert generation["execution"]["served_model_id"] == "mock:b"
        saved = client.get(f"/routing/requests/{generation['request_id']}").json()
        assert saved["routing"]["decision"]["exploration"] == trace


def test_history_and_feedback_persist_and_edits_replace_prior_votes(settings):
    with TestClient(create_app(settings)) as client:
        response = client.post("/routing/generate", json={"prompt": _PROMPT})
        assert response.status_code == 200, response.text
        generation = response.json()
        request_id = generation["request_id"]
        assert generation["execution"]["served_model_id"] == "mock:a"
        assert generation["history_saved"]
        assert client.put(f"/routing/requests/{request_id}/feedback", json={"rating": "negative"}).status_code == 200

    with TestClient(create_app(settings)) as client:
        saved = client.get(f"/routing/requests/{request_id}")
        assert saved.status_code == 200, saved.text
        history = saved.json()
        assert history["feedback"] == "negative"
        assert history["served_model_id"] == "mock:a"
        assert history["served_provider_model"] == "version-a"
        assert history["routing"]["decision"]["exploration"]["reason"] == "disabled"
        assert history["attempts"][0]["estimated_cost_usd"] == "0"
        assert _PROMPT not in saved.text
        assert generation["execution"]["result"]["text"] not in saved.text

        preview = client.post("/routing/preview", json={"prompt": _PROMPT}).json()
        assert preview["decision"]["selected_model_id"] == "mock:b"
        assert _scores(preview)["mock:a"]["quality_belief"]["feedback"] == {"positive": 0, "negative": 1}

        for _ in range(2):
            assert client.put(f"/routing/requests/{request_id}/feedback", json={"rating": "positive"}).status_code == 200
        revised = client.post("/routing/preview", json={"prompt": _PROMPT}).json()
        assert revised["decision"]["selected_model_id"] == "mock:a"
        assert _scores(revised)["mock:a"]["quality_belief"]["feedback"] == {"positive": 1, "negative": 0}

        client.put(f"/routing/requests/{request_id}/feedback", json={"rating": None}).raise_for_status()
        cleared = client.post("/routing/preview", json={"prompt": _PROMPT}).json()
        assert _scores(cleared)["mock:a"]["quality_belief"]["feedback"] == {"positive": 0, "negative": 0}
        assert _scores(cleared)["mock:a"]["quality"] == 0.80


def test_feedback_is_credited_to_the_model_that_served_the_fallback(settings, monkeypatch):
    class FallbackMock:
        capabilities = frozenset()

        async def generate(self, request):
            if request.model == "version-a":
                raise ProviderError(ErrorKind.MODEL_UNAVAILABLE)
            return GenerationResult("Answer from fallback", "stop", TokenUsage(4, 4, 8))

    monkeypatch.setattr("fulcrum.main.make_providers", lambda *_: {Provider.MOCK: FallbackMock()})
    with TestClient(create_app(settings)) as client:
        result = client.post("/routing/generate", json={"prompt": _PROMPT}).json()
        assert result["routing"]["decision"]["selected_model_id"] == "mock:a"
        assert result["execution"]["served_model_id"] == "mock:b"
        client.put(f"/routing/requests/{result['request_id']}/feedback", json={"rating": "positive"}).raise_for_status()
        scores = _scores(client.post("/routing/preview", json={"prompt": _PROMPT}).json())

    assert scores["mock:a"]["quality_belief"]["feedback"] == {"positive": 0, "negative": 0}
    assert scores["mock:b"]["quality_belief"]["feedback"] == {"positive": 1, "negative": 0}


def test_missing_or_unanswered_requests_cannot_affect_learning(settings):
    missing = uuid4()
    with TestClient(create_app(settings)) as client:
        assert client.get(f"/routing/requests/{missing}").status_code == 404
        assert client.put(f"/routing/requests/{missing}/feedback", json={"rating": "positive"}).status_code == 404
        generation = client.post("/routing/generate", json={"prompt": "Fix my code."}).json()
        assert generation["execution"]["status"] == "needs_clarification"
        path = f"/routing/requests/{generation['request_id']}"
        assert client.get(path).json()["status"] == "needs_clarification"
        assert client.put(f"{path}/feedback", json={"rating": "positive"}).status_code == 409
        assert client.put(f"{path}/feedback", json={"rating": "unknown"}).status_code == 422


def test_unavailable_history_prevents_dispatch(settings, monkeypatch):
    class UnexpectedProvider:
        capabilities = frozenset()

        async def generate(self, _):
            pytest.fail("A request that cannot be saved should never dispatch")

    monkeypatch.setattr("fulcrum.main.make_providers", lambda *_: {Provider.MOCK: UnexpectedProvider()})
    def unavailable(*args, **kwargs):
        raise OperationalError("insert", {}, RuntimeError("database unavailable"))

    monkeypatch.setattr(RoutingHistoryStore, "begin", unavailable)
    with TestClient(create_app(settings)) as client:
        response = client.post("/routing/generate", json={"prompt": _PROMPT})

    assert response.status_code == 503
    assert "did not start" in response.json()["detail"]


def test_history_finalization_failure_preserves_the_answer(settings, monkeypatch):
    def fail(*_):
        raise OperationalError("update", {}, RuntimeError("database unavailable"))

    monkeypatch.setattr(RoutingHistoryStore, "finish", fail)
    with TestClient(create_app(settings)) as client:
        response = client.post("/routing/generate", json={"prompt": _PROMPT})
        assert response.status_code == 200
        generation = response.json()
        assert generation["execution"]["status"] == "completed"
        assert not generation["history_saved"]
        assert client.get(f"/routing/requests/{generation['request_id']}").json()["status"] == "pending"


def test_concurrent_vote_edits_preserve_aggregate_counts(settings):
    engine = make_engine(settings.database_url)
    try:
        store = RoutingHistoryStore(engine)
        requests = [store.begin(TaskType.FACTUAL, ComplexityLevel.EASY, {}) for _ in range(3)]
        for request_id in requests:
            store.finish(request_id, "completed", [], None, "mock:a", "version-a")

        changes = [(request_id, rating) for rating in (Rating.POSITIVE, Rating.NEGATIVE, None) * 5
                   for request_id in requests]
        with ThreadPoolExecutor(max_workers=8) as pool:
            assert all(pool.map(lambda pair: store.set_feedback(*pair), changes))

        ratings = [store.get(request_id).feedback for request_id in requests]
        learned = store.learning_snapshot(TaskType.FACTUAL, (ComplexityLevel.EASY,))[_BUCKET]
        assert learned.positive == ratings.count(Rating.POSITIVE)
        assert learned.negative == ratings.count(Rating.NEGATIVE)
    finally:
        engine.dispose()
