from datetime import datetime, timedelta, timezone
from secrets import token_urlsafe
from uuid import uuid4

from sqlalchemy import insert, select
from sqlalchemy.engine import Connection, Engine

from fulcrum.storage.workspace import set_workspace_scope, workspace_metadata

from .keys import keys
from .store import (
    PASSWORD_DISABLED, Role, Workspace, _token_digest, demo_workspaces, memberships, sessions, users, workspaces,
)


DEMO_AGE = timedelta(hours=2)
_CLEANUP_GRACE = timedelta(hours=1)


class DemoStore:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine

    def start(self) -> tuple[Workspace, str]:
        now = datetime.now(timezone.utc)
        expires_at = now + DEMO_AGE
        owner, member, workspace_id = (str(uuid4()) for _ in range(3))
        workspace = Workspace(id=workspace_id, name="Live demo", role=Role.OWNER, demo=True)
        token = token_urlsafe(32)
        with self._engine.begin() as connection:
            if connection.dialect.name == "sqlite":
                connection.exec_driver_sql("BEGIN IMMEDIATE")
            self._purge_expired(connection, now - _CLEANUP_GRACE)
            connection.execute(insert(users), [
                {"id": owner, "username": f"demo-owner-{workspace_id}", "password_hash": PASSWORD_DISABLED},
                {"id": member, "username": f"demo-member-{workspace_id}", "password_hash": PASSWORD_DISABLED},
            ])
            connection.execute(insert(workspaces).values(id=workspace_id, name=workspace.name))
            connection.execute(insert(demo_workspaces).values(
                workspace_id=workspace_id, owner_id=owner, sample_member_id=member, expires_at=expires_at,
            ))
            connection.execute(insert(memberships), [
                {"workspace_id": workspace_id, "user_id": owner, "role": Role.OWNER},
                {"workspace_id": workspace_id, "user_id": member, "role": Role.VIEWER},
            ])
            connection.execute(insert(sessions).values(
                digest=_token_digest(token), user_id=owner, expires_at=expires_at,
            ))
        return workspace, token

    def expired(self, workspace_id: str) -> bool | None:
        """Return None for a regular workspace, or whether the demo lease has expired."""
        now = datetime.now(timezone.utc)
        with self._engine.connect() as connection:
            return connection.scalar(select(demo_workspaces.c.expires_at <= now).where(
                demo_workspaces.c.workspace_id == workspace_id,
            ))

    def owns_demo(self, user_id: str) -> bool:
        with self._engine.connect() as connection:
            return connection.scalar(select(demo_workspaces.c.owner_id).where(
                demo_workspaces.c.owner_id == user_id,
            )) is not None

    @staticmethod
    def _purge_expired(connection: Connection, cutoff: datetime) -> None:
        leases = select(demo_workspaces).where(demo_workspaces.c.expires_at < cutoff).order_by(
            demo_workspaces.c.expires_at,
        ).limit(10).with_for_update(skip_locked=True)
        for lease in connection.execute(leases).all():
            workspace_id = lease.workspace_id
            demo_users = (lease.owner_id, lease.sample_member_id)
            set_workspace_scope(connection, workspace_id)
            for table in [keys, *reversed(workspace_metadata.sorted_tables)]:
                connection.execute(table.delete().where(table.c.workspace_id == workspace_id))
            connection.execute(memberships.delete().where(memberships.c.workspace_id == workspace_id))
            connection.execute(sessions.delete().where(sessions.c.user_id.in_(demo_users)))
            connection.execute(demo_workspaces.delete().where(demo_workspaces.c.workspace_id == workspace_id))
            connection.execute(workspaces.delete().where(workspaces.c.id == workspace_id))
            connection.execute(users.delete().where(users.c.id.in_(demo_users)))
