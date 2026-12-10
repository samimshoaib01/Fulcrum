import asyncio
import json
from datetime import datetime, timezone

import pytest
from workspace_client import TestClient

from fulcrum.storage.workspace import LEGACY_WORKSPACE_ID

from fulcrum.config import Settings
from fulcrum.main import create_app
from fulcrum.overview.api import _events
from fulcrum.prompt_analysis import ComplexityLevel, TaskType


@pytest.fixture
def app(tmp_path):
    return create_app(Settings(
        _env_file=None, database_url=f"sqlite:///{tmp_path / 'overview.db'}",
        routing_available_providers={"mock"}, ollama_model="",
    ))


def test_empty_traffic_is_zero_filled_and_range_is_validated(app):
    with TestClient(app) as client:
        response = client.get("/overview/traffic", params={"range": "7d"}).raise_for_status().json()
        assert response["bucket_seconds"] == 86400
        assert len(response["buckets"]) == 7
        assert all(bucket["completed"] == 0 and bucket["pending"] == 0 for bucket in response["buckets"])
        assert response["served_models"] == []
        assert client.get("/overview/traffic", params={"range": "bad"}).status_code == 422


def test_traffic_buckets_track_outcomes_and_real_served_models(app, monkeypatch):
    class Clock(datetime):
        value = None

        @classmethod
        def now(cls, tz=None):
            return cls.value

    monkeypatch.setattr("fulcrum.storage.routing_history.datetime", Clock)
    with TestClient(app):
        history = app.state.workspace_services(LEGACY_WORKSPACE_ID).routing_history_store

        def add(time, status, model=None):
            Clock.value = datetime.fromisoformat(f"2026-05-18T{time}+00:00")
            id = history.begin(TaskType.FACTUAL, ComplexityLevel.EASY, {})
            if status != "pending":
                history.finish(id, status, [], None, model, model)

        add("09:04:59.999999", "completed", "old")
        add("09:10:00", "needs_clarification")
        add("09:59:59.999999", "completed", "mock:fast")
        add("10:00:00", "failed")
        add("10:00:01", "completed", "mock:reasoning")
        add("10:02:00", "pending")
        add("10:04:00", "completed", "future")
        now = datetime(2026, 5, 18, 10, 2, 30, tzinfo=timezone.utc)
        traffic = app.state.workspace_services(LEGACY_WORKSPACE_ID).overview_store.traffic("1h", now=now)
        assert len(traffic.buckets) == 12
        assert traffic.buckets[0].starts_at.minute == 5
        assert traffic.buckets[1].unserved == 1
        assert traffic.buckets[-2].completed == 1
        assert traffic.buckets[-1].completed == traffic.buckets[-1].failed == traffic.buckets[-1].pending == 1
        assert [(row.model_id, row.requests) for row in traffic.served_models] == [("mock:fast", 1), ("mock:reasoning", 1)]


def _payload(frame, name):
    assert frame.startswith(f"event: {name}\ndata: ")
    assert frame.endswith("\n\n")
    return json.loads(frame.splitlines()[1].removeprefix("data: "))


def test_sse_reinitializes_and_replaces_pending_requests_with_final_status(app):
    async def simulate():
        state = app.state
        history = state.workspace_services(LEGACY_WORKSPACE_ID).routing_history_store
        generator = _events(
            history, state.workspace_services(LEGACY_WORKSPACE_ID).overview_store, state.model_catalog, state.workspace_services(LEGACY_WORKSPACE_ID).model_executor, state.workspace_services(LEGACY_WORKSPACE_ID).overview_updates, "1h",
        )
        try:
            assert (await anext(generator)).startswith("retry:")
            initial = _payload(await anext(generator), "snapshot")
            assert initial["database_available"]
            assert initial["recent_requests"] == []
            nodes = {node["provider"]: node for node in initial["providers"]}
            assert nodes["mock"]["health"]["successful_attempts"] == 0
            assert nodes["openai"]["health"] is None
            assert nodes["mock"]["enabled_models"] == ["mock:fast", "mock:reasoning"]
            assert len(_payload(await anext(generator), "traffic")["buckets"]) == 12

            request = history.begin(TaskType.FACTUAL, ComplexityLevel.EASY, {"test_marker": "private"})
            state.workspace_services(LEGACY_WORKSPACE_ID).overview_updates.notify()
            pending = _payload(await asyncio.wait_for(anext(generator), 1.5), "snapshot")
            assert [row["status"] for row in pending["recent_requests"]] == ["pending"]
            history.finish(request, "completed", [], None, "mock:fast", "mock-fast")
            state.workspace_services(LEGACY_WORKSPACE_ID).overview_updates.notify()
            finished = _payload(await asyncio.wait_for(anext(generator), 1.5), "snapshot")
            assert len(finished["recent_requests"]) == 1
            item = finished["recent_requests"][0]
            assert item["id"] == str(request)
            assert item["status"] == "completed" and item["served_model_id"] == "mock:fast"
            assert "test_marker" not in str(finished)
        finally:
            await generator.aclose()

        restored = _events(
            history, state.workspace_services(LEGACY_WORKSPACE_ID).overview_store, state.model_catalog, state.workspace_services(LEGACY_WORKSPACE_ID).model_executor, state.workspace_services(LEGACY_WORKSPACE_ID).overview_updates, "1h",
        )
        try:
            await anext(restored)
            assert _payload(await anext(restored), "snapshot")["recent_requests"][0]["status"] == "completed"
        finally:
            await restored.aclose()

    with TestClient(app):
        asyncio.run(simulate())
