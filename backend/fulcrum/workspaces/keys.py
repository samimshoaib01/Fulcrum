from datetime import datetime, timezone
from enum import StrEnum
from hashlib import sha256
from hmac import compare_digest
from re import fullmatch
from secrets import token_urlsafe
from uuid import UUID, uuid4

from pydantic import BaseModel
from sqlalchemy import JSON, Column, DateTime, ForeignKey, Index, Integer, String, Table, select
from sqlalchemy.engine import Row

from fulcrum.storage.workspace import WorkspaceStore

from .store import metadata, workspaces


class KeyScope(StrEnum):
    GENERATE = "generate"
    MODELS_READ = "models:read"


class KeySummary(BaseModel):
    id: UUID
    name: str
    scopes: list[KeyScope]
    version: int
    created_at: datetime
    rotated_at: datetime | None
    revoked_at: datetime | None


class IssuedKey(BaseModel):
    key: KeySummary
    secret: str


class KeyConflict(Exception):
    """The key was rotated or revoked since the caller last read it."""


keys = Table(
    "fulcrum_api_keys", metadata,
    Column("id", String(36), primary_key=True),
    Column("workspace_id", ForeignKey(workspaces.c.id), nullable=False),
    Column("name", String(100), nullable=False),
    Column("scopes", JSON, nullable=False),
    Column("digest", String(64)),
    Column("version", Integer, nullable=False),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("rotated_at", DateTime(timezone=True)),
    Column("revoked_at", DateTime(timezone=True)),
)
Index("ix_fulcrum_api_keys_workspace", keys.c.workspace_id, keys.c.created_at)


def _secret(key_id: UUID) -> str:
    return f"flc_{key_id.hex}.{token_urlsafe(32)}"


def _digest(secret: str) -> str:
    return sha256(secret.encode()).hexdigest()


def _summary(row: Row) -> KeySummary:
    values = dict(row._mapping)
    for field in ("created_at", "rotated_at", "revoked_at"):
        value = values[field]
        if value is not None and value.tzinfo is None:
            values[field] = value.replace(tzinfo=timezone.utc)
    return KeySummary.model_validate(values)


class KeyStore(WorkspaceStore):
    def create(self, name: str, scopes: frozenset[KeyScope]) -> IssuedKey:
        key_id = uuid4()
        secret = _secret(key_id)
        with self._transaction() as connection:
            row = connection.execute(keys.insert().values(
                id=str(key_id), workspace_id=self._workspace_id, name=name, scopes=sorted(scopes),
                digest=_digest(secret), version=1, created_at=datetime.now(timezone.utc),
            ).returning(keys)).one()
        return IssuedKey(key=_summary(row), secret=secret)

    def list(self) -> list[KeySummary]:
        with self._transaction() as connection:
            return [_summary(row) for row in connection.execute(
                select(keys).where(self._scope(keys)).order_by(keys.c.created_at.desc(), keys.c.id)
            )]

    def authenticate(self, secret: str) -> KeySummary | None:
        match = fullmatch(r"flc_([a-f0-9]{32})\.[A-Za-z0-9_-]{43}", secret)
        if match is None:
            return None
        key_id = str(UUID(hex=match[1]))
        with self._transaction() as connection:
            row = connection.execute(select(keys).where(
                self._scope(keys), keys.c.id == key_id, keys.c.revoked_at.is_(None),
            )).first()
        expected = row.digest if row is not None else "0" * 64
        valid = compare_digest(_digest(secret), expected)
        return _summary(row) if row is not None and valid else None

    def rotate(self, key_id: UUID, version: int) -> IssuedKey | None:
        secret = _secret(key_id)
        scope = (self._scope(keys), keys.c.id == str(key_id))
        with self._transaction() as connection:
            row = connection.execute(keys.update().where(
                *scope, keys.c.version == version, keys.c.revoked_at.is_(None),
            ).values(
                digest=_digest(secret), version=version + 1, rotated_at=datetime.now(timezone.utc),
            ).returning(keys)).first()
            if row is None:
                if connection.scalar(select(keys.c.id).where(*scope)) is not None:
                    raise KeyConflict
                return None
        return IssuedKey(key=_summary(row), secret=secret)

    def revoke(self, key_id: UUID) -> bool:
        scope = (self._scope(keys), keys.c.id == str(key_id))
        with self._transaction() as connection:
            result = connection.execute(keys.update().where(*scope, keys.c.revoked_at.is_(None)).values(
                digest=None, revoked_at=datetime.now(timezone.utc),
            ))
            return result.rowcount > 0 or connection.scalar(select(keys.c.id).where(*scope)) is not None
