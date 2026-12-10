from datetime import datetime, timedelta, timezone
from enum import StrEnum
from hashlib import scrypt, sha256
from hmac import compare_digest
from secrets import token_bytes, token_urlsafe
from threading import BoundedSemaphore
from uuid import uuid4

from pydantic import BaseModel
from sqlalchemy import CheckConstraint, Column, DateTime, ForeignKey, Index, MetaData, String, Table, Text, insert, select
from sqlalchemy.engine import Engine


class Role(StrEnum):
    OWNER = "owner"
    ADMIN = "admin"
    MEMBER = "member"
    VIEWER = "viewer"


class MembershipRole(StrEnum):
    ADMIN = "admin"
    MEMBER = "member"
    VIEWER = "viewer"


class Workspace(BaseModel):
    id: str
    name: str
    role: Role
    demo: bool = False


metadata = MetaData()
users = Table(
    "fulcrum_users", metadata,
    Column("id", String(36), primary_key=True),
    Column("username", String(64), nullable=False, unique=True),
    Column("password_hash", Text, nullable=False),
)
workspaces = Table(
    "fulcrum_workspaces", metadata,
    Column("id", String(36), primary_key=True),
    Column("name", String(100), nullable=False),
)
memberships = Table(
    "fulcrum_workspace_memberships", metadata,
    Column("workspace_id", ForeignKey(workspaces.c.id), primary_key=True),
    Column("user_id", ForeignKey(users.c.id), primary_key=True),
    Column("role", String(12), nullable=False),
    CheckConstraint("role IN ('owner', 'admin', 'member', 'viewer')"),
)
sessions = Table(
    "fulcrum_sessions", metadata,
    Column("digest", String(64), primary_key=True),
    Column("user_id", ForeignKey(users.c.id), nullable=False),
    Column("expires_at", DateTime(timezone=True), nullable=False),
)
demo_workspaces = Table(
    "fulcrum_demo_workspaces", metadata,
    Column("workspace_id", ForeignKey(workspaces.c.id), primary_key=True),
    Column("owner_id", ForeignKey(users.c.id), unique=True, nullable=False),
    Column("sample_member_id", ForeignKey(users.c.id), unique=True, nullable=False),
    Column("expires_at", DateTime(timezone=True), nullable=False),
)
Index("ix_demo_workspaces_expiry", demo_workspaces.c.expires_at)
Index("ix_workspace_memberships_user", memberships.c.user_id)
Index("ix_sessions_expiry", sessions.c.expires_at)
SESSION_AGE = timedelta(hours=12)
PASSWORD_DISABLED = "!"


class LoginBusy(Exception):
    pass


def _derive(password: str, salt: bytes) -> str:
    return scrypt(password.encode(), salt=salt, n=2**17, r=8, p=1, maxmem=160 * 1024**2).hex()


def _token_digest(token: str) -> str:
    return sha256(token.encode()).hexdigest()


class AccessStore:
    def __init__(self, engine: Engine) -> None:
        self._engine = engine
        self._password_checks = BoundedSemaphore(2)

    def create_user(self, username: str, password: str, *, own_workspace: str | None = None) -> str:
        username = username.strip().lower()
        if username.startswith(("demo-owner-", "demo-member-")):
            raise ValueError("This username is reserved for the live demo.")
        if not 1 <= len(username) <= 64 or not 12 <= len(password) <= 256:
            raise ValueError("Use a username of 1 to 64 characters and a password of 12 to 256 characters.")
        salt = token_bytes(16)
        password_hash = f"{salt.hex()}:{_derive(password, salt)}"
        user_id = str(uuid4())
        with self._engine.begin() as connection:
            connection.execute(insert(users).values(id=user_id, username=username, password_hash=password_hash))
            if own_workspace is not None:
                self._claim_workspace(connection, user_id, own_workspace)
        return user_id

    def _claim_workspace(self, connection, user_id: str, workspace_id: str) -> None:
        # Lock the workspace row before checking ownership so two operators cannot claim it.
        found = connection.execute(workspaces.update().where(workspaces.c.id == workspace_id).values(
            name=workspaces.c.name,
        )).rowcount
        if not found:
            raise ValueError("Workspace was not found.")
        if connection.scalar(select(memberships.c.user_id).where(memberships.c.workspace_id == workspace_id).limit(1)):
            raise ValueError("The workspace already has members.")
        connection.execute(insert(memberships).values(workspace_id=workspace_id, user_id=user_id, role=Role.OWNER))

    def claim_workspace(self, username: str, workspace_id: str) -> None:
        with self._engine.begin() as connection:
            user_id = connection.scalar(select(users.c.id).where(users.c.username == username.strip().lower()))
            if user_id is None:
                raise ValueError("User was not found.")
            self._claim_workspace(connection, user_id, workspace_id)

    def start_session(self, username: str, password: str) -> str | None:
        with self._engine.connect() as connection:
            user = connection.execute(select(users).where(users.c.username == username.strip().lower())).first()
        # Demo identities have no password. Retain the same verification work on failed sign-ins.
        if user is not None and user.password_hash == PASSWORD_DISABLED:
            user = None
        salt, expected = user.password_hash.split(":") if user else ("00" * 16, "00" * 64)
        # Bound the memory used to verify passwords even if many sign-in attempts arrive together.
        if not self._password_checks.acquire(blocking=False):
            raise LoginBusy
        try:
            valid = compare_digest(_derive(password, bytes.fromhex(salt)), expected)
        finally:
            self._password_checks.release()
        if user is None or not valid:
            return None
        token = token_urlsafe(32)
        now = datetime.now(timezone.utc)
        with self._engine.begin() as connection:
            connection.execute(sessions.delete().where(sessions.c.expires_at <= now))
            connection.execute(insert(sessions).values(
                digest=_token_digest(token), user_id=user.id, expires_at=now + SESSION_AGE,
            ))
        return token

    def end_session(self, token: str) -> None:
        with self._engine.begin() as connection:
            digest = _token_digest(token)
            now = datetime.now(timezone.utc)
            user = select(sessions.c.user_id).where(sessions.c.digest == digest).scalar_subquery()
            connection.execute(demo_workspaces.update().where(
                demo_workspaces.c.owner_id == user, demo_workspaces.c.expires_at > now,
            ).values(expires_at=now))
            connection.execute(sessions.delete().where(sessions.c.digest == digest))

    def session_user(self, token: str) -> str | None:
        with self._engine.connect() as connection:
            return connection.scalar(select(sessions.c.user_id).where(
                sessions.c.digest == _token_digest(token), sessions.c.expires_at > datetime.now(timezone.utc),
            ))

    def list_workspaces(self, user_id: str) -> list[Workspace]:
        with self._engine.connect() as connection:
            query = select(
                workspaces.c.id, workspaces.c.name, memberships.c.role,
                demo_workspaces.c.workspace_id.is_not(None).label("demo"),
            ).select_from(workspaces.join(memberships).outerjoin(demo_workspaces)).where(
                memberships.c.user_id == user_id,
            ).order_by(workspaces.c.name, workspaces.c.id)
            return [Workspace.model_validate(row) for row in connection.execute(query).mappings()]

    def role(self, user_id: str, workspace_id: str) -> Role | None:
        with self._engine.connect() as connection:
            value = connection.scalar(select(memberships.c.role).where(
                memberships.c.user_id == user_id, memberships.c.workspace_id == workspace_id,
            ))
        return Role(value) if value is not None else None

    def create_workspace(self, name: str, user_id: str) -> Workspace:
        workspace = Workspace(id=str(uuid4()), name=name, role=Role.OWNER)
        with self._engine.begin() as connection:
            connection.execute(insert(workspaces).values(id=workspace.id, name=name))
            connection.execute(insert(memberships).values(
                workspace_id=workspace.id, user_id=user_id, role=Role.OWNER,
            ))
        return workspace

    def set_member(self, workspace_id: str, actor_id: str, username: str, role: MembershipRole | None) -> bool:
        with self._engine.begin() as connection:
            owner = connection.execute(memberships.update().where(
                memberships.c.workspace_id == workspace_id, memberships.c.user_id == actor_id,
                memberships.c.role == Role.OWNER,
            ).values(role=memberships.c.role))
            if not owner.rowcount:
                return False
            sample = connection.scalar(select(demo_workspaces.c.sample_member_id).where(
                demo_workspaces.c.workspace_id == workspace_id,
            ))
            eligible = users.c.id == sample if sample else users.c.password_hash != PASSWORD_DISABLED
            target_id = connection.scalar(select(users.c.id).where(eligible, users.c.username == username.strip().lower()))
            if target_id is None or target_id == actor_id:
                return False
            criteria = (memberships.c.workspace_id == workspace_id, memberships.c.user_id == target_id)
            updated = connection.execute(memberships.delete().where(*criteria, memberships.c.role != Role.OWNER))
            if role is not None:
                connection.execute(insert(memberships).values(workspace_id=workspace_id, user_id=target_id, role=role))
            return role is not None or bool(updated.rowcount)

    def list_members(self, workspace_id: str) -> list[dict]:
        with self._engine.connect() as connection:
            query = select(users.c.username, memberships.c.role).join(memberships).where(
                memberships.c.workspace_id == workspace_id,
            ).order_by(users.c.username)
            return [dict(row) for row in connection.execute(query).mappings()]
