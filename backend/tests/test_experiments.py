from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
from threading import Barrier
from uuid import UUID, uuid4

import pytest
from workspace_client import TestClient

from fulcrum.storage.workspace import LEGACY_WORKSPACE_ID

from fulcrum.config import Settings
from fulcrum.experiments.analysis import Observation, compare_to_control, mark_frontier, summarize
from fulcrum.experiments.types import ExperimentSettings
from fulcrum.main import create_app
from fulcrum.prompt_analysis import ComplexityLevel, TaskType
from fulcrum.storage.database import make_engine
from fulcrum.storage.experiments import ExperimentStore
from fulcrum.storage.routing_history import RoutingHistoryStore


PROMPT = "What is the capital of France?"
FIXED = "mock:reasoning"
CONFIG = {
    "name": "Fixed model vs Cost",
    "grading_sample_percent": 100,
    "arms": [
        {"id": "control", "label": "Fixed baseline", "allocation": 50, "fixed_model_id": FIXED},
        {"id": "cost", "label": "Cost", "allocation": 50, "preference": "cost"},
    ],
}


@pytest.fixture
def settings(tmp_path):
    return Settings(
        _env_file=None, database_url=f"sqlite:///{tmp_path / 'experiments.db'}",
        ollama_model="", routing_available_providers={"mock"}, routing_exploration_rate=1,
    )


def _subjects(store, experiment_id):
    pair = {}
    for _ in range(100):
        subject = uuid4()
        assigned = store.assign(UUID(experiment_id), subject)
        assert assigned is not None
        pair[assigned.arm.id] = str(subject)
        if len(pair) == 2:
            return pair
    pytest.fail("Randomized assignment did not allocate to both arms")


def _generate(client, experiment_id, subject_id, **extra):
    return client.post("/routing/generate", json={
        "prompt": PROMPT, "experiment_id": experiment_id,
        "experiment_subject_id": subject_id, **extra,
    }).raise_for_status().json()


def _create(client, config=CONFIG):
    return client.post("/experiments", json=config).raise_for_status().json()


def _report(client, experiment_id, **filters):
    return client.get(f"/experiments/{experiment_id}/results", params=filters).raise_for_status().json()


def _grade(client, experiment_id, request_id, passed):
    return client.put(f"/experiments/{experiment_id}/requests/{request_id}/grade", json={"passed": passed})


def test_assignment_execution_grades_and_results_survive_restart(settings):
    with TestClient(create_app(settings)) as client:
        experiment = _create(client)
        eid = experiment["id"]
        assert client.get("/experiments").json() == [experiment]
        assert FIXED in client.get("/experiments/models").json()
        assert all(row["assigned_requests"] == 0 for row in _report(client, eid)["arms"])
        subjects = _subjects(client.app.state.workspace_services(LEGACY_WORKSPACE_ID).experiment_store, eid)
        control = _generate(client, eid, subjects["control"])
        variant = _generate(client, eid, subjects["cost"], preference="quality")
        assert control["execution"]["served_model_id"] == FIXED
        assert control["routing"]["decision"]["fallback_model_ids"] == []
        assert variant["routing"]["decision"]["preference"] == "cost"
        assert variant["routing"]["decision"]["exploration"] is None
        history = client.get(f"/routing/requests/{variant['request_id']}").raise_for_status().json()
        assert history["routing"]["experiment"] == variant["experiment"]
        assert subjects["cost"] not in str(history)
        assert _grade(client, eid, control["request_id"], False).status_code == 200
        assert _grade(client, eid, variant["request_id"], True).status_code == 200
        client.put(f"/routing/requests/{variant['request_id']}/feedback", json={"rating": "negative"}).raise_for_status()

    with TestClient(create_app(settings)) as client:
        repeated = _generate(client, eid, subjects["cost"])
        assert repeated["experiment"]["arm_id"] == variant["experiment"]["arm_id"] == "cost"
        report = _report(client, eid, task="factual", complexity="easy")
        control_stats, variant_stats = report["arms"]
        assert report["frontier_arm_ids"] == ["cost"]
        assert control_stats["dominated_by"] == ["cost"]
        assert variant_stats["quality"] == 1
        assert variant_stats["assigned_requests"] == 2
        assert variant_stats["assigned_subjects"] == 1
        assert variant_stats["graded_requests"] == 1
        assert variant_stats["sampled_requests"] == 2
        assert variant_stats["negative_feedback"] == 1
        assert variant_stats["quality_delta_vs_control_pp"] == 100
        assert variant_stats["p95_latency_ms"] is not None
        assert variant_stats["quality_interval_95"] is None
        assert _report(client, eid, task="coding")["frontier_arm_ids"] == []

        _grade(client, eid, variant["request_id"], False).raise_for_status()
        assert _report(client, eid)["arms"][1]["quality"] == 0
        _grade(client, eid, variant["request_id"], None).raise_for_status()
        assert _report(client, eid)["arms"][1]["quality"] is None
        stopped = client.put(f"/experiments/{eid}/stop").raise_for_status().json()
        assert stopped["stopped_at"]
        assert client.put(f"/experiments/{eid}/stop").json() == stopped
        assert _generate(client, eid, subjects["cost"])["experiment"] is None
        assert _report(client, eid)["arms"][1]["assigned_requests"] == 2


def test_experiment_keeps_billing_and_saved_rules(settings):
    with TestClient(create_app(settings)) as client:
        eid = _create(client)["id"]
        subject = _subjects(client.app.state.workspace_services(LEGACY_WORKSPACE_ID).experiment_store, eid)["control"]
        rule_set = client.post("/routing/rule-sets", json={"rules": [{
            "id": "user-override", "action": {"type": "force_model", "model_id": "mock:fast"},
        }]}).raise_for_status().json()
        profile = client.post("/billing/profiles", json={"daily_budget_usd": "0"}).raise_for_status().json()
        result = _generate(client, eid, subject, rule_set_id=rule_set["id"], billing_profile_id=profile["id"])
        assert result["experiment"]["arm_id"] == "control"
        assert result["execution"]["served_model_id"] == "mock:fast"
        usage = client.get(f"/billing/profiles/{profile['id']}/usage").raise_for_status().json()
        assert usage["daily"]["attempts"] == 1


def test_sampled_failures_count_and_unserved_answers_cannot_be_graded(settings):
    with TestClient(create_app(settings)) as client:
        eid = _create(client)["id"]
        subject = _subjects(client.app.state.workspace_services(LEGACY_WORKSPACE_ID).experiment_store, eid)["control"]
        result = _generate(client, eid, subject, required_capabilities=["vision"])
        assert result["execution"]["status"] == "no_eligible_models"
        assert _grade(client, eid, result["request_id"], True).status_code == 409
        stats = _report(client, eid)["arms"][0]
        assert stats["quality"] == 0 and stats["failure_rate"] == 1
        assert stats["priced_requests"] == 1
        assert Decimal(stats["cost_per_1000_usd"]) == 0


def test_validation_and_grade_scope(settings):
    with TestClient(create_app(settings)) as client:
        assert client.post("/experiments", json={**CONFIG, "arms": [
            {**CONFIG["arms"][0], "allocation": 15}, CONFIG["arms"][1],
        ]}).status_code == 422
        assert client.post("/experiments", json={**CONFIG, "arms": [
            {**CONFIG["arms"][0], "fixed_model_id": "mock:unknown"}, CONFIG["arms"][1],
        ]}).status_code == 422
        assert client.get(f"/experiments/{uuid4()}/results").status_code == 404
        eid = _create(client)["id"]
        assert client.post("/routing/generate", json={"prompt": PROMPT, "experiment_id": eid}).status_code == 422
        ordinary = client.post("/routing/generate", json={"prompt": PROMPT}).json()
        assert _grade(client, eid, ordinary["request_id"], True).status_code == 404
        assert _grade(client, eid, ordinary["request_id"], "true").status_code == 422


def test_unsampled_requests_are_counted_but_only_sampled_answers_can_be_graded(settings, monkeypatch):
    with TestClient(create_app(settings)) as client:
        eid = _create(client, {**CONFIG, "grading_sample_percent": 1})["id"]
        subject = uuid4()
        assignment = client.app.state.workspace_services(LEGACY_WORKSPACE_ID).experiment_store.assign(UUID(eid), subject)
        candidate = next(UUID(int=index) for index in range(100) if not assignment.exposure(UUID(int=index)).grading_sampled)
        monkeypatch.setattr("fulcrum.storage.routing_history.uuid4", lambda: candidate)
        result = _generate(client, eid, str(subject))
        assert not result["experiment"]["grading_sampled"]
        assert _grade(client, eid, result["request_id"], True).status_code == 409
        stats = next(row for row in _report(client, eid)["arms"] if row["assigned_requests"])
        assert stats["completed_requests"] == 1
        assert stats["sampled_requests"] == 0
        assert stats["quality"] is None


def test_reports_count_retry_cost_and_hide_points_with_unpriced_attempts(settings):
    engine = make_engine(settings.database_url)
    try:
        experiments = ExperimentStore(engine, frozenset({FIXED}))
        history = RoutingHistoryStore(engine)
        experiment = experiments.create(ExperimentSettings.model_validate(CONFIG))
        subject = UUID(_subjects(experiments, str(experiment.id))["control"])
        assignment = experiments.assign(experiment.id, subject)
        request = history.begin(TaskType.FACTUAL, ComplexityLevel.EASY, {}, assignment=assignment)
        in_flight = experiments.report(experiment.id, None, None).arms[0]
        assert in_flight.pending_requests == 1 and in_flight.cost_per_1000_usd is None
        history.finish(request, "completed", [
            {"status": "failed", "estimated_cost_usd": "0.001"},
            {"status": "completed", "estimated_cost_usd": "0.002"},
        ], None, FIXED, "mock-reasoning", experiment_latency_ms=120)
        experiments.grade(experiment.id, request, True)
        result = experiments.report(experiment.id, None, None).arms[0]
        assert result.cost_per_1000_usd == Decimal("3")
        limited = experiments.report(experiment.id, None, None, 100)
        assert limited.frontier_arm_ids == []
        assert limited.arms[0].frontier == "latency_excluded"
        next_request = history.begin(TaskType.FACTUAL, ComplexityLevel.EASY, {}, assignment=assignment)
        history.finish(next_request, "failed", [{"status": "failed", "estimated_cost_usd": None}],
                       None, None, None, experiment_latency_ms=220)
        result = experiments.report(experiment.id, None, None).arms[0]
        assert result.known_cost_usd == Decimal("0.003")
        assert result.priced_requests == 1
        assert result.cost_per_1000_usd is None
        assert result.frontier == "unavailable"
        assert result.p95_latency_ms == 220
    finally:
        engine.dispose()


def test_two_workers_create_the_same_subject_assignment(settings):
    engines = [make_engine(settings.database_url), make_engine(settings.database_url)]
    try:
        stores = [ExperimentStore(engine, frozenset({FIXED})) for engine in engines]
        experiment = stores[0].create(ExperimentSettings.model_validate(CONFIG))
        stores[1].initialize()
        subject = uuid4()
        ready = Barrier(2)

        def assign(store):
            ready.wait(timeout=5)
            return store.assign(experiment.id, subject)

        with ThreadPoolExecutor(max_workers=2) as pool:
            first, second = pool.map(assign, stores)
        assert first == second
        assert str(subject) not in repr(first)
    finally:
        for engine in engines:
            engine.dispose()


def test_pareto_dominance_ties_control_deltas_and_cost_per_point():
    def arm(name, cost, passed):
        return summarize(name, [
            Observation(f"subject-{index}", "completed", Decimal(cost), True, 10, True, index < passed, None)
            for index in range(10)
        ])

    results = [arm("control", "0.001", 8), arm("tie", "0.001", 8), arm("dominated", "0.002", 8), arm("better", "0.003", 9)]
    assert mark_frontier(results) == ["control", "tie", "better"]
    compare_to_control(results)
    assert results[2].dominated_by == ("control", "tie")
    assert results[3].incremental_cost_per_quality_point_usd == Decimal("0.20")
    assert results[3].cost_delta_vs_control_per_1000_usd == Decimal("2")
    assert results[3].quality_delta_vs_control_pp == pytest.approx(10)
    assert results[3].quality_interval_95[0] < 0.9 < results[3].quality_interval_95[1]
    results[3].p95_latency_ms = 25
    assert mark_frontier(results, 20) == ["control", "tie"]
    assert results[3].frontier == "latency_excluded"
    assert results[3].incremental_cost_per_quality_point_usd is None
