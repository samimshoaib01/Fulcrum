from contextlib import contextmanager

from sqlalchemy import Column, MetaData, String, text
from sqlalchemy.engine import Connection, Engine


LEGACY_WORKSPACE_ID = "00000000-0000-0000-0000-000000000001"
workspace_metadata = MetaData()


def workspace_column(*, primary_key: bool = False) -> Column:
    return Column("workspace_id", String(36), nullable=False, primary_key=primary_key)


def set_workspace_scope(connection: Connection, workspace_id: str) -> None:
    if connection.dialect.name == "postgresql":
        connection.execute(
            text("SELECT set_config('fulcrum.workspace_id', :workspace_id, true)"),
            {"workspace_id": workspace_id},
        )


class WorkspaceStore:
    def __init__(self, engine: Engine, workspace_id: str) -> None:
        self._engine = engine
        self._workspace_id = workspace_id

    def _scope(self, table):
        return table.c.workspace_id == self._workspace_id

    @contextmanager
    def _transaction(self):
        with self._engine.begin() as connection:
            set_workspace_scope(connection, self._workspace_id)
            yield connection
