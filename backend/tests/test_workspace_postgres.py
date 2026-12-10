import os
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.schema import CreateSchema, DropSchema

from fulcrum.model_catalog import load_model_catalog
from fulcrum.routing.rules import RoutingRules
from fulcrum.storage.routing_rules import RoutingRuleStore, _rule_sets
from fulcrum.storage.workspace import LEGACY_WORKSPACE_ID, WorkspaceStore
from fulcrum.workspaces.migration import migrate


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
