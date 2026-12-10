from sqlalchemy import Column, Integer, MetaData, Table, inspect, insert, select, text
from sqlalchemy.engine import Connection, Engine

from fulcrum.storage import benchmarks, billing, experiments, model_performance, routing_rules
from fulcrum.storage.workspace import LEGACY_WORKSPACE_ID, workspace_metadata

from .keys import keys
from .store import demo_workspaces, metadata, workspaces


SCHEMA_REVISION = 4


_revisions = Table(
    "fulcrum_schema_revisions", MetaData(),
    Column("version", Integer, primary_key=True),
)


def _migrate_workspace_tables(connection: Connection) -> None:
    # Importing the stores above registers their schema before sorting foreign-key dependencies.
    tables = workspace_metadata.sorted_tables
    existing = set(inspect(connection).get_table_names())
    staged = [table for table in tables if table.name in existing]
    legacy_columns = {
        table.name: [column["name"] for column in inspect(connection).get_columns(table.name)]
        for table in staged
    }
    quote = connection.dialect.identifier_preparer.quote
    for table in staged:
        connection.execute(text(f"CREATE TEMP TABLE backup_{table.name} AS SELECT * FROM {table.name}"))
    for table in reversed(staged):
        table.drop(connection)
    workspace_metadata.create_all(connection)

    for table in staged:
        original = legacy_columns[table.name]
        columns = ", ".join(quote(column) for column in original)
        target, source = (columns, columns) if "workspace_id" in original else (
            f"workspace_id, {columns}", f":workspace_id, {columns}",
        )
        connection.execute(text(
            f"INSERT INTO {table.name} ({target}) SELECT {source} FROM backup_{table.name}"
        ), {"workspace_id": LEGACY_WORKSPACE_ID})
        connection.execute(text(f"DROP TABLE backup_{table.name}"))

    if connection.dialect.name == "postgresql":
        connection.execute(text(
            "SELECT setval(pg_get_serial_sequence('model_performance_measurements', 'id'), max(id)) "
            "FROM model_performance_measurements HAVING max(id) IS NOT NULL"
        ))
        for table in tables:
            _enable_workspace_policy(connection, table)


def _enable_workspace_policy(connection: Connection, table: Table) -> None:
    connection.execute(text(f"ALTER TABLE {table.name} ENABLE ROW LEVEL SECURITY"))
    connection.execute(text(f"ALTER TABLE {table.name} FORCE ROW LEVEL SECURITY"))
    connection.execute(text(
        f"CREATE POLICY fulcrum_workspace ON {table.name} "
        "USING (workspace_id = current_setting('fulcrum.workspace_id', true)) "
        "WITH CHECK (workspace_id = current_setting('fulcrum.workspace_id', true))"
    ))


def migrate(engine: Engine) -> None:
    """Upgrade the legacy database in one transaction before serving authenticated traffic."""
    with engine.begin() as connection:
        if connection.dialect.name == "sqlite":
            connection.exec_driver_sql("BEGIN IMMEDIATE")
        else:
            connection.execute(text("SELECT pg_advisory_xact_lock(670857435)"))
        _revisions.create(connection, checkfirst=True)
        applied = set(connection.scalars(select(_revisions.c.version)))
        if 1 not in applied:
            metadata.create_all(connection, tables=[table for table in metadata.sorted_tables if table not in (keys, demo_workspaces)])
            connection.execute(insert(workspaces).values(id=LEGACY_WORKSPACE_ID, name="Default workspace"))
            _migrate_workspace_tables(connection)
            connection.execute(insert(_revisions).values(version=1))
        if 2 not in applied:
            keys.create(connection)
            if connection.dialect.name == "postgresql":
                _enable_workspace_policy(connection, keys)
            connection.execute(insert(_revisions).values(version=2))
        if 3 not in applied:
            # PostgreSQL enforced the old varchar limit. SQLite already stores the full hash.
            if connection.dialect.name == "postgresql":
                connection.execute(text("ALTER TABLE fulcrum_users ALTER COLUMN password_hash TYPE TEXT"))
            connection.execute(insert(_revisions).values(version=3))
        if 4 not in applied:
            demo_workspaces.create(connection)
            connection.execute(insert(_revisions).values(version=4))
