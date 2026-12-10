import os
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError
from fastapi.testclient import TestClient
from sqlalchemy.schema import CreateSchema, DropSchema

from fulcrum.config import Settings
from fulcrum.main import create_app
from fulcrum.model_catalog import load_model_catalog
from fulcrum.routing.rules import RoutingRules
from fulcrum.storage.routing_rules import RoutingRuleStore, _rule_sets
from fulcrum.storage.workspace import LEGACY_WORKSPACE_ID, WorkspaceStore
from fulcrum.workspaces.demo import DemoStore
from fulcrum.workspaces.keys import KeyScope, KeyStore
from fulcrum.workspaces.migration import migrate
from fulcrum.workspaces.store import AccessStore, demo_workspaces, workspaces


def test_postgres_rls_checks_reads_writes_and_pooled_connection_reuse():
    url = os.environ.get("FULCRUM_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Set FULCRUM_TEST_POSTGRES_URL to run against PostgreSQL.")
    schema = f"fulcrum_test_{uuid4().hex}"
    setup = create_engine(url)
    engine = None
    created = False
    try:
        with setup.begin() as connection:
            bypasses_rls = connection.scalar(text(
                "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"
            ))
            assert bypasses_rls is False, "Use a PostgreSQL test role without SUPERUSER or BYPASSRLS."
            connection.execute(CreateSchema(schema))
        created = True
        engine = create_engine(url, connect_args={"options": f"-csearch_path={schema}"}, pool_size=1, max_overflow=0)
        migrate(engine)
        migrate(engine)
        first, second = LEGACY_WORKSPACE_ID, str(uuid4())
        catalog = load_model_catalog()
        first_rule = RoutingRuleStore(engine, catalog, first).create(RoutingRules(rules=[]))
        second_rule = RoutingRuleStore(engine, catalog, second).create(RoutingRules(rules=[]))
        unfiltered = select(_rule_sets.c.id)

        for workspace_id, rule in ((first, first_rule), (second, second_rule), (first, first_rule)):
            with WorkspaceStore(engine, workspace_id)._transaction() as connection:
                assert connection.scalars(unfiltered).all() == [str(rule.id)]
            with engine.connect() as connection:
                assert connection.scalars(unfiltered).all() == []

        with pytest.raises(DBAPIError), WorkspaceStore(engine, first)._transaction() as connection:
            connection.execute(_rule_sets.insert().values(workspace_id=second, id=str(uuid4()), rules=[]))
    finally:
        if engine is not None:
            engine.dispose()
        if created:
            with setup.begin() as connection:
                connection.execute(DropSchema(schema, cascade=True))
        setup.dispose()

def test_database_password_is_url_encoded_without_appearing_in_settings_repr():
    password = "audit-test:question?plus+at@percent%hash#"
    settings = Settings(_env_file=None, database_url="postgresql+psycopg://fulcrum@localhost/fulcrum",
                        database_password=password)
    assert make_url(settings.database_url).password == password
    assert password not in repr(settings)


def test_postgres_application_generation_and_restart():
    url = os.environ.get("FULCRUM_TEST_POSTGRES_URL")
    if not url:
        pytest.skip("Set FULCRUM_TEST_POSTGRES_URL to run against PostgreSQL.")
    schema = f"fulcrum_api_{uuid4().hex}"
    setup = create_engine(url)
    try:
        with setup.begin() as connection:
            connection.execute(CreateSchema(schema))
        scoped_url = make_url(url).update_query_dict({"options": f"-csearch_path={schema}"})
        engine = create_engine(scoped_url)
        try:
            migrate(engine)
            # Exercise upgrading the previous PostgreSQL schema before provisioning a user.
            with engine.begin() as connection:
                connection.execute(text("ALTER TABLE fulcrum_users ALTER COLUMN password_hash TYPE VARCHAR(160)"))
                demo_workspaces.drop(connection)
                connection.execute(text("DELETE FROM fulcrum_schema_revisions WHERE version IN (3, 4)"))
            migrate(engine)
            store = AccessStore(engine)
            user = store.create_user("postgres-test", "local-test-password-only")
            workspace = store.create_workspace("Postgres test", user)
            second = store.create_workspace("Isolated", user)
            key = KeyStore(engine, workspace.id).create("smoke", frozenset(KeyScope))
            demo = DemoStore(engine)
            first_demo, _ = demo.start()
            test_keys = KeyStore(engine, first_demo.id)
            demo_key = test_keys.create("demo", frozenset(KeyScope))
            with engine.begin() as connection:
                connection.execute(demo_workspaces.update().where(
                    demo_workspaces.c.workspace_id == first_demo.id,
                ).values(expires_at=datetime.now(timezone.utc) - timedelta(hours=3)))
            assert demo.expired(first_demo.id)
            assert demo.start()[0].id != first_demo.id
            assert test_keys.authenticate(demo_key.secret) is None
            with engine.connect() as connection:
                assert first_demo.id not in set(connection.scalars(select(workspaces.c.id)))
            assert KeyStore(engine, workspace.id).authenticate(key.secret) is not None
        finally:
            engine.dispose()
        settings = Settings(_env_file=None, database_url=scoped_url.render_as_string(hide_password=False))
        auth = {"Authorization": f"Bearer {key.secret}"}
        prefix = f"/workspaces/{workspace.id}"
        with TestClient(create_app(settings), base_url="https://testserver") as client:
            response = client.post(prefix + "/routing/generate", headers=auth, json={
                "prompt": "What is the capital of France?",
            }).raise_for_status()
            assert response.json()["execution"]["status"] == "completed"
            assert response.json()["history_saved"]
            request_id = response.json()["request_id"]
            assert client.post(f"/workspaces/{second.id}/routing/preview", headers=auth, json={
                "prompt": "What is the capital of France?",
            }).status_code == 401

        with TestClient(create_app(settings), base_url="https://testserver") as client:
            client.post("/auth/login", headers={"X-Fulcrum-Request": "1"}, json={
                "username": "postgres-test", "password": "local-test-password-only",
            }).raise_for_status()
            assert client.get(prefix + "/routing/requests/" + request_id).raise_for_status().json()["status"] == "completed"
            assert client.get(f"/workspaces/{second.id}/routing/requests/" + request_id).status_code == 404
    finally:
        with setup.begin() as connection:
            connection.execute(DropSchema(schema, if_exists=True, cascade=True))
        setup.dispose()
