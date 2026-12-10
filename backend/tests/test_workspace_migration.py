import json
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import inspect, select
from sqlalchemy.exc import IntegrityError

from fulcrum.config import Settings
from fulcrum.main import create_app
from fulcrum.storage.database import make_engine
from fulcrum.storage.workspace import LEGACY_WORKSPACE_ID, workspace_metadata
from fulcrum.workspaces.migration import migrate
from fulcrum.workspaces.store import AccessStore

from test_experiments import CONFIG
from test_workspace_isolation import PASSWORD, REPORT, login, workspace


def legacy_db(engine, *, orphaned=False):
    """A pre-workspace snapshot with IDs and relationships that must survive the upgrade."""
    rules, profile, request, experiment, attempt, benchmark = [str(uuid4()) for _ in range(6)]
    timestamp = "2026-05-18 09:00:00.000000"
    with engine.begin() as connection:
        sql = connection.exec_driver_sql
        sql("CREATE TABLE routing_rule_sets (id VARCHAR(36) PRIMARY KEY, rules JSON NOT NULL)")
        sql("INSERT INTO routing_rule_sets VALUES (?, ?)", (rules, "[]"))
        sql("CREATE TABLE billing_profiles (id VARCHAR(36) PRIMARY KEY, settings JSON NOT NULL)")
        sql("INSERT INTO billing_profiles VALUES (?, ?)", (profile, '{"daily_budget_usd":"2"}'))
        sql("""CREATE TABLE billing_attempts (
            id VARCHAR(36) PRIMARY KEY, profile_id VARCHAR(36) REFERENCES billing_profiles(id), request_id VARCHAR(36),
            started_at DATETIME, model_id VARCHAR, provider VARCHAR, reserved_usd VARCHAR, spent_usd VARCHAR,
            status VARCHAR, input_tokens INTEGER, output_tokens INTEGER, required_capabilities JSON
        )""")
        sql("INSERT INTO billing_attempts VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (attempt, profile, request, timestamp, "mock:fast", "mock", "0", "0", "completed", 12, 10, "[]"))
        sql("""CREATE TABLE routing_request_history (
            id VARCHAR(36) PRIMARY KEY, created_at DATETIME, status VARCHAR, task VARCHAR, complexity VARCHAR,
            routing JSON, served_model_id VARCHAR, served_provider_model VARCHAR, attempts JSON, error JSON, feedback VARCHAR
        )""")
        sql("CREATE INDEX ix_routing_history_order ON routing_request_history (created_at, id)")
        sql("INSERT INTO routing_request_history VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (request, timestamp, "completed", "factual", "easy", "{}", "mock:fast", "mock-fast", "[]", None, "positive"))
        sql("""CREATE TABLE routing_feedback_state (
            model_id VARCHAR, provider_model VARCHAR, task VARCHAR, complexity VARCHAR, positive INTEGER, negative INTEGER,
            PRIMARY KEY (model_id, provider_model, task, complexity)
        )""")
        sql("INSERT INTO routing_feedback_state VALUES ('mock:fast', 'mock-fast', 'factual', 'easy', 1, 0)")
        sql("""CREATE TABLE routing_experiments (
            id VARCHAR(36) PRIMARY KEY, settings JSON, strategy_version VARCHAR, salt VARCHAR, created_at DATETIME, stopped_at DATETIME
        )""")
        sql("INSERT INTO routing_experiments VALUES (?, ?, ?, ?, ?, ?)",
            (experiment, json.dumps(CONFIG), "median-ratio-v1", "a" * 32, timestamp, None))
        sql("""CREATE TABLE routing_experiment_assignments (
            experiment_id VARCHAR(36) REFERENCES routing_experiments(id), subject_key VARCHAR, arm_id VARCHAR,
            PRIMARY KEY (experiment_id, subject_key)
        )""")
        sql("INSERT INTO routing_experiment_assignments VALUES (?, 'subject', 'control')", (experiment,))
        sql("""CREATE TABLE routing_experiment_requests (
            request_id VARCHAR(36) PRIMARY KEY, experiment_id VARCHAR(36) REFERENCES routing_experiments(id),
            subject_key VARCHAR, arm_id VARCHAR, grading_sampled BOOLEAN, grade BOOLEAN, elapsed_ms INTEGER
        )""")
        sql("INSERT INTO routing_experiment_requests VALUES (?, ?, 'subject', 'control', 1, 1, 17)",
            (str(uuid4()) if orphaned else request, experiment))
        sql("""CREATE TABLE model_performance_measurements (
            id INTEGER PRIMARY KEY, model_id VARCHAR, provider_model VARCHAR, task VARCHAR,
            complexity VARCHAR, metric VARCHAR, value FLOAT, sample_count INTEGER
        )""")
        sql("INSERT INTO model_performance_measurements VALUES (9, 'mock:fast', 'mock-fast', 'factual', 'easy', 'quality', .9, 28)")
        sql("""CREATE TABLE benchmark_runs (
            id VARCHAR(36) PRIMARY KEY, created_at DATETIME, benchmark VARCHAR, execution VARCHAR, case_count INTEGER, report JSON
        )""")
        sql("INSERT INTO benchmark_runs VALUES (?, ?, 'routerbench', 'replay', 1, ?)",
            (benchmark, timestamp, json.dumps(REPORT)))
    return rules, profile, request, experiment, benchmark


@pytest.fixture
def settings(tmp_path):
    return Settings(_env_file=None, database_url=f"sqlite:///{tmp_path / 'legacy.db'}")


def test_existing_database_is_upgraded_without_losing_data_or_exposing_it(settings):
    engine = make_engine(settings.database_url)
    try:
        rules, profile, request, experiment, benchmark = legacy_db(engine)
        migrate(engine)
        migrate(engine)
        with engine.connect() as connection:
            for table in workspace_metadata.sorted_tables:
                assert connection.scalars(select(table.c.workspace_id)).all() == [LEGACY_WORKSPACE_ID]
        store = AccessStore(engine)
        store.create_user("operator", PASSWORD)
        store.create_user("other", PASSWORD)
    finally:
        engine.dispose()

    path = f"/workspaces/{LEGACY_WORKSPACE_ID}"
    with TestClient(create_app(settings), base_url="https://testserver") as client:
        login(client, "other").raise_for_status()
        assert client.get(f"{path}/routing/requests/{request}").status_code == 404
        other = workspace(client, "New workspace")
        assert client.get(f"/workspaces/{other}/billing/profiles").json() == []

        login(client, "operator").raise_for_status()
        assert client.get(f"{path}/routing/requests/{request}").status_code == 404
        client.app.state.access_store.claim_workspace("operator", LEGACY_WORKSPACE_ID)
        with pytest.raises(ValueError, match="already has members"):
            client.app.state.access_store.claim_workspace("other", LEGACY_WORKSPACE_ID)
        assert client.get(f"{path}/routing/requests/{request}").json()["feedback"] == "positive"
        assert client.get(f"{path}/routing/rule-sets/{rules}").json()["rules"] == []
        assert client.get(f"{path}/billing/profiles/{profile}/usage").json()["profile"]["daily_budget_usd"] == "2"
        arm = client.get(f"{path}/experiments/{experiment}/results").raise_for_status().json()["arms"][0]
        assert arm["assigned_requests"] == 1 and arm["graded_requests"] == 1
        assert client.get(f"{path}/benchmarks/{benchmark}").json()["case_count"] == 1
        model = next(row for row in client.get(f"{path}/models").json()["models"] if row["id"] == "mock:fast")
        assert model["feedback"]["positive"] == 1
        assert model["performance"]["quality"]["value"] == .9


def test_failed_upgrade_rolls_back_original_tables(settings):
    engine = make_engine(settings.database_url)
    try:
        legacy_db(engine, orphaned=True)
        with pytest.raises(IntegrityError):
            migrate(engine)
        schema = inspect(engine)
        assert "fulcrum_schema_revisions" not in schema.get_table_names()
        assert "workspace_id" not in {column["name"] for column in schema.get_columns("routing_experiment_requests")}
        with engine.connect() as connection:
            assert connection.exec_driver_sql("SELECT COUNT(*) FROM routing_experiment_requests").scalar_one() == 1
    finally:
        engine.dispose()
