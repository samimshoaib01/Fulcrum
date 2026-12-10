from datetime import datetime, timezone
from uuid import uuid4

import pytest
from workspace_client import TestClient

from fulcrum.storage.workspace import LEGACY_WORKSPACE_ID

from fulcrum.config import Settings
from fulcrum.main import create_app
from fulcrum.prompt_analysis import ComplexityLevel, TaskType
from fulcrum.storage.routing_history import RoutingHistoryStore


@pytest.fixture
def app(tmp_path):
    return create_app(Settings(
        _env_file=None, database_url=f"sqlite:///{tmp_path / 'requests.db'}",
        ollama_model="", routing_available_providers={"mock"},
    ))


def test_history_returns_an_empty_page_before_the_first_request(app):
    with TestClient(app) as client:
        assert client.get("/routing/requests").json() == {"items": [], "next_cursor": None}
        assert client.get("/routing/requests", params={"before": str(uuid4())}).status_code == 404
        assert client.get("/routing/requests", params={"limit": 0}).status_code == 422


def test_history_pages_are_stable_for_identical_timestamps(app, monkeypatch):
    class SameTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2025, 1, 1, tzinfo=timezone.utc)

    monkeypatch.setattr("fulcrum.storage.routing_history.datetime", SameTime)
    with TestClient(app) as client:
        store: RoutingHistoryStore = app.state.workspace_services(LEGACY_WORKSPACE_ID).routing_history_store
        ids = [str(store.begin(TaskType.CODING, ComplexityLevel.MEDIUM, {})) for _ in range(5)]
        ordered = sorted(ids, reverse=True)
        first = client.get("/routing/requests?limit=2").raise_for_status().json()
        assert [item["id"] for item in first["items"]] == ordered[:2]
        assert first["next_cursor"] == ordered[1]
        assert first["items"][0]["created_at"] == "2025-01-01T00:00:00Z"
        second = client.get("/routing/requests", params={"limit": 2, "before": first["next_cursor"]}).raise_for_status().json()
        assert [item["id"] for item in second["items"]] == ordered[2:4]
        last = client.get("/routing/requests", params={"limit": 2, "before": second["next_cursor"]}).raise_for_status().json()
        assert [item["id"] for item in last["items"]] == ordered[4:]
        assert last["next_cursor"] is None


def test_history_combines_filters_and_exposes_only_the_summary(app):
    with TestClient(app) as client:
        store: RoutingHistoryStore = app.state.workspace_services(LEGACY_WORKSPACE_ID).routing_history_store
        completed = store.begin(TaskType.FACTUAL, ComplexityLevel.EASY, {"private_test_marker": "omitted"})
        store.finish(completed, "completed", [{"usage": {"output_tokens": 4}}], None, "mock:fast", "mock-fast")
        pending = store.begin(TaskType.FACTUAL, ComplexityLevel.EASY, {})
        store.begin(TaskType.CODING, ComplexityLevel.HARD, {})
        filters = {"task": "factual", "complexity": "easy", "status": "completed", "served_model_id": "mock:fast"}
        matched = client.get("/routing/requests", params=filters).raise_for_status().json()["items"]
        assert [row["id"] for row in matched] == [str(completed)]
        assert set(matched[0]) == {"id", "created_at", "task", "complexity", "status", "served_model_id", "feedback"}
        pending_list = client.get("/routing/requests", params={"task": "factual", "status": "pending"}).json()
        assert [row["id"] for row in pending_list["items"]] == [str(pending)]
        assert client.get(f"/routing/requests/{completed}").json()["routing"]["private_test_marker"] == "omitted"


def test_playground_comparison_analyzes_once_and_uses_generation_eligibility(app):
    class CountingAnalyzer:
        calls = 0

        def analyze(self, *args, **kwargs):
            self.calls += 1
            return original.analyze(*args, **kwargs)

    with TestClient(app) as client:
        original = app.state.prompt_analyzer
        analyzer = CountingAnalyzer()
        app.state.prompt_analyzer = analyzer
        response = client.post("/routing/compare", json={
            "prompt": "What is the capital of France?",
            "required_capabilities": ["structured_output"],
        })
        plans = response.raise_for_status().json()
        assert analyzer.calls == 1
        assert {plan["decision"]["preference"] for plan in plans} == {"balanced", "cost", "speed", "quality"}
        assert all(plan["analysis"] == plans[0]["analysis"] for plan in plans)
        assert all(plan["decision"]["exploration"] is None for plan in plans)
        assert all(plan["decision"]["status"] == "no_eligible_models" for plan in plans)
        assert client.get("/routing/requests").json()["items"] == []
