from datetime import datetime, timezone
from enum import StrEnum
from math import ceil
from statistics import median
from threading import Lock
from typing import Any, Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, field_validator
from sqlalchemy import JSON, CheckConstraint, Column, DateTime, Index, Integer, String, Table, inspect, select, tuple_, UniqueConstraint
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Engine
from sqlalchemy.schema import CreateIndex, CreateTable

from fulcrum.experiments.types import Assignment
from fulcrum.model_catalog import MeasuredValue, ModelMeasurements
from fulcrum.prompt_analysis import ComplexityLevel, TaskType
from fulcrum.routing.learning import FeedbackCounts, LearningSnapshot

from .experiment_tables import exposures

from .workspace import LEGACY_WORKSPACE_ID, WorkspaceStore, workspace_column, workspace_metadata


class Rating(StrEnum):
    POSITIVE = "positive"
    NEGATIVE = "negative"


class FeedbackUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rating: Rating | None


RequestStatus = Literal["pending", "completed", "failed", "no_eligible_models", "needs_clarification"]


class RequestSummary(BaseModel):
    id: UUID
    created_at: datetime
    status: str
    task: TaskType
    complexity: ComplexityLevel
    served_model_id: str | None
    feedback: Rating | None

    @field_validator("created_at")
    @classmethod
    def utc_timestamp(cls, value: datetime) -> datetime:
        return value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


class RequestHistory(RequestSummary):
    routing: dict[str, Any]
    served_provider_model: str | None
    attempts: list[dict[str, Any]]
    error: dict[str, Any] | None


class RequestPage(BaseModel):
    items: list[RequestSummary]
    next_cursor: UUID | None = None


class UnknownHistoryCursor(LookupError):
    pass


class FeedbackUnavailable(ValueError):
    """The request did not produce a rateable answer."""


_history = Table(
    "routing_request_history", workspace_metadata,
    workspace_column(),
    Column("id", String(36), primary_key=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("status", String, nullable=False),
    Column("task", String, nullable=False),
    Column("complexity", String, nullable=False),
    Column("routing", JSON, nullable=False),
    Column("served_model_id", String),
    Column("served_provider_model", String),
    Column("attempts", JSON, nullable=False),
    Column("error", JSON),
    Column("feedback", String),
    UniqueConstraint("workspace_id", "id"),
    CheckConstraint("feedback IS NULL OR feedback IN ('positive', 'negative')"),
)
_state = Table(
    "routing_feedback_state", workspace_metadata,
    workspace_column(primary_key=True),
    Column("model_id", String, primary_key=True),
    Column("provider_model", String, primary_key=True),
    Column("task", String, primary_key=True),
    Column("complexity", String, primary_key=True),
    Column("positive", Integer, nullable=False),
    Column("negative", Integer, nullable=False),
    CheckConstraint("positive >= 0 AND negative >= 0"),
)
_state_by_task = Index("ix_routing_feedback_state_task", _state.c.workspace_id, _state.c.task, _state.c.complexity)
_recent_served = Index(
    "ix_routing_history_recent_served", _history.c.workspace_id, _history.c.task, _history.c.complexity, _history.c.served_model_id,
    _history.c.served_provider_model, _history.c.status, _history.c.created_at,
)
_history_order = Index("ix_routing_history_order", _history.c.workspace_id, _history.c.created_at, _history.c.id)


class RoutingHistoryStore(WorkspaceStore):
    def __init__(self, engine: Engine, workspace_id: str | None = None) -> None:
        super().__init__(engine, workspace_id or LEGACY_WORKSPACE_ID)
        self._initialized = workspace_id is not None
        self._initialize_lock = Lock()

    def _initialize(self) -> None:
        with self._initialize_lock:
            if self._initialized:
                return
            with self._transaction() as connection:
                for table in (_history, _state):
                    connection.execute(CreateTable(table, if_not_exists=True))
                connection.execute(CreateIndex(_state_by_task, if_not_exists=True))
                connection.execute(CreateIndex(_recent_served, if_not_exists=True))
                connection.execute(CreateIndex(_history_order, if_not_exists=True))
            self._initialized = True

    def begin(
        self, task: TaskType, complexity: ComplexityLevel, routing: dict[str, Any], *, assignment: Assignment | None = None,
    ) -> UUID:
        self._initialize()
        request_id = uuid4()
        exposure = assignment.exposure(request_id) if assignment is not None else None
        if exposure is not None:
            routing = {**routing, "experiment": exposure.model_dump(mode="json")}
        with self._transaction() as connection:
            connection.execute(_history.insert().values(
                workspace_id=self._workspace_id, id=str(request_id), created_at=datetime.now(timezone.utc),
                status="pending", task=task.value, complexity=complexity.value, routing=routing, attempts=[],
            ))
            if assignment is not None and exposure is not None:
                connection.execute(exposures.insert().values(
                    workspace_id=self._workspace_id, request_id=str(request_id),
                    experiment_id=str(exposure.experiment_id), subject_key=assignment.subject_key,
                    arm_id=exposure.arm_id, grading_sampled=exposure.grading_sampled,
                ))
        return request_id

    def finish(
        self, request_id: UUID, status: str, attempts: list[dict[str, Any]],
        error: dict[str, Any] | None, served_model_id: str | None, served_provider_model: str | None,
        *, experiment_latency_ms: int | None = None,
    ) -> None:
        with self._transaction() as connection:
            entry = connection.execute(_history.update().where(
                self._scope(_history), _history.c.id == str(request_id), _history.c.status == "pending",
            ).values(
                status=status, attempts=attempts, error=error,
                served_model_id=served_model_id, served_provider_model=served_provider_model,
            ).returning(_history.c.task, _history.c.complexity)).first()
            if entry is not None and experiment_latency_ms is not None:
                connection.execute(exposures.update().where(self._scope(exposures), exposures.c.request_id == str(request_id)).values(
                    elapsed_ms=experiment_latency_ms,
                ))
            if entry is not None and served_model_id is not None and served_provider_model is not None:
                insert = sqlite_insert if connection.dialect.name == "sqlite" else postgres_insert
                connection.execute(insert(_state).values(
                    workspace_id=self._workspace_id, model_id=served_model_id, provider_model=served_provider_model,
                    task=entry.task, complexity=entry.complexity, positive=0, negative=0,
                ).on_conflict_do_nothing())

    def get(self, request_id: UUID) -> RequestHistory | None:
        with self._transaction() as connection:
            if not self._initialized and not inspect(connection).has_table(_history.name):
                return None
            entry = connection.execute(select(_history).where(self._scope(_history), _history.c.id == str(request_id))).mappings().first()
        if entry is None:
            return None
        return RequestHistory.model_validate(entry)

    def list_requests(
        self, *, limit: int, before: UUID | None = None, task: TaskType | None = None,
        complexity: ComplexityLevel | None = None, status: RequestStatus | None = None,
        served_model_id: str | None = None,
    ) -> RequestPage:
        columns = _history.c
        with self._transaction() as connection:
            exists = self._initialized or inspect(connection).has_table(_history.name)
            boundary = None
            if before is not None:
                if exists:
                    boundary = connection.execute(select(columns.created_at, columns.id).where(
                        self._scope(_history), columns.id == str(before),
                    )).first()
                if boundary is None:
                    raise UnknownHistoryCursor
            if not exists:
                return RequestPage(items=[])

            query = select(columns.id, columns.created_at, columns.status, columns.task,
                           columns.complexity, columns.served_model_id, columns.feedback)
            filters = {columns.task: task, columns.complexity: complexity,
                       columns.status: status, columns.served_model_id: served_model_id}
            query = query.where(self._scope(_history), *(column == value for column, value in filters.items() if value is not None))
            if boundary is not None:
                query = query.where(tuple_(columns.created_at, columns.id) < tuple_(boundary.created_at, boundary.id))
            rows = connection.execute(query.order_by(columns.created_at.desc(), columns.id.desc()).limit(limit + 1))
            items = [RequestSummary.model_validate(row) for row in rows.mappings()]
        return RequestPage(items=items[:limit], next_cursor=items[limit - 1].id if len(items) > limit else None)

    def has_history(self) -> bool:
        with self._transaction() as connection:
            if not inspect(connection).has_table(_history.name):
                return False
            return connection.scalar(select(_history.c.id).where(self._scope(_history)).limit(1)) is not None

    def recent_performance(
        self, model_id: str, provider_model: str, task: TaskType, level: ComplexityLevel,
    ) -> ModelMeasurements:
        with self._transaction() as connection:
            rows = connection.scalars(select(_history.c.attempts).where(
                self._scope(_history), _history.c.status == "completed", _history.c.served_model_id == model_id,
                _history.c.served_provider_model == provider_model,
                _history.c.task == task.value, _history.c.complexity == level.value,
            ).order_by(_history.c.created_at.desc(), _history.c.id.desc()).limit(100))
            latencies, outputs = [], []
            for attempts in rows:
                served = next(
                    (attempt for attempt in reversed(attempts)
                     if attempt.get("model_id") == model_id and attempt.get("status") == "completed"),
                    None,
                )
                if served is None:
                    continue
                elapsed = served.get("elapsed_ms")
                if type(elapsed) is int and elapsed >= 0:
                    latencies.append(max(1, elapsed))
                output = (served.get("usage") or {}).get("output_tokens")
                if type(output) is int and output >= 0:
                    outputs.append(output)
        latencies.sort()
        return ModelMeasurements(
            p95_latency_ms=MeasuredValue(latencies[ceil(0.95 * len(latencies)) - 1], len(latencies))
            if latencies else None,
            median_output_tokens=MeasuredValue(median(outputs), len(outputs)) if outputs else None,
        )

    def learning_snapshot(
        self, task: TaskType, levels: tuple[ComplexityLevel, ...]
    ) -> LearningSnapshot:
        with self._transaction() as connection:
            if not self._initialized and not inspect(connection).has_table(_state.name):
                return {}
            rows = connection.execute(select(_state).where(
                self._scope(_state), _state.c.task == task.value, _state.c.complexity.in_([level.value for level in levels]),
            ))
            return {
                (row.model_id, row.provider_model, ComplexityLevel(row.complexity)):
                    FeedbackCounts(row.positive, row.negative)
                for row in rows
            }

    def set_feedback(self, request_id: UUID, rating: Rating | None) -> bool:
        # Acquire a write lock before reading the old vote. SQLite serializes writers;
        # PostgreSQL locks this request row until both the vote and counters commit.
        self._initialize()
        with self._transaction() as connection:
            entry = connection.execute(_history.update().where(
                self._scope(_history), _history.c.id == str(request_id)
            ).values(feedback=_history.c.feedback).returning(
                _history.c.status, _history.c.feedback, _history.c.served_model_id,
                _history.c.served_provider_model, _history.c.task, _history.c.complexity,
            )).first()
            if entry is None:
                return False
            if entry.status != "completed" or entry.served_model_id is None:
                raise FeedbackUnavailable("Only requests that produced an answer can receive feedback.")
            old = entry.feedback
            if old == rating:
                return True

            positive = int(rating == Rating.POSITIVE) - int(old == Rating.POSITIVE)
            negative = int(rating == Rating.NEGATIVE) - int(old == Rating.NEGATIVE)
            connection.execute(_state.update().where(
                self._scope(_state), _state.c.model_id == entry.served_model_id,
                _state.c.provider_model == entry.served_provider_model,
                _state.c.task == entry.task,
                _state.c.complexity == entry.complexity,
            ).values(positive=_state.c.positive + positive, negative=_state.c.negative + negative))
            connection.execute(_history.update().where(self._scope(_history), _history.c.id == str(request_id)).values(feedback=rating))
        return True
