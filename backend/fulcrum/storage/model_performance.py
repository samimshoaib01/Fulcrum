from collections.abc import Callable
from enum import StrEnum
from math import isfinite

from sqlalchemy import (
    CheckConstraint,
    Column,
    Float,
    Index,
    Integer,
    String,
    Table,
    inspect,
    select,
)
from sqlalchemy.engine import Engine

from fulcrum.model_catalog import MeasuredValue, ModelCatalog, ModelMeasurements
from fulcrum.model_catalog.catalog import MIN_LATENCY_SAMPLES
from fulcrum.prompt_analysis import ComplexityLevel, TaskType

from .routing_history import RoutingHistoryStore

from .workspace import LEGACY_WORKSPACE_ID, WorkspaceStore, workspace_column, workspace_metadata


class PerformanceMetric(StrEnum):
    P95_LATENCY_MS = "p95_latency_ms"
    QUALITY = "quality"


_measurements = Table(
    "model_performance_measurements",
    workspace_metadata,
    workspace_column(),
    Column("id", Integer, primary_key=True),
    Column("model_id", String, nullable=False),
    Column("provider_model", String, nullable=False),
    Column("task", String, nullable=False),
    Column("complexity", String, nullable=False),
    Column("metric", String, nullable=False),
    Column("value", Float, nullable=False),
    Column("sample_count", Integer, nullable=False),
    CheckConstraint("sample_count > 0"),
    CheckConstraint(
        "(metric = 'p95_latency_ms' AND value > 0) OR "
        "(metric = 'quality' AND value >= 0 AND value <= 1)"
    ),
)
Index(
    "ix_model_performance_lookup",
    _measurements.c.workspace_id,
    _measurements.c.model_id,
    _measurements.c.provider_model,
    _measurements.c.task,
    _measurements.c.complexity,
    _measurements.c.metric,
    _measurements.c.id,
)


class MeasuredPerformanceStore(WorkspaceStore):
    """Store reported benchmark or telemetry summaries separately from the catalog."""

    def __init__(self, engine: Engine, catalog: ModelCatalog, workspace_id: str = LEGACY_WORKSPACE_ID) -> None:
        super().__init__(engine, workspace_id)
        self._catalog = catalog

    def initialize(self) -> None:
        # Call during setup, before using the store.
        _measurements.create(self._engine, checkfirst=True)

    def is_initialized(self) -> bool:
        return inspect(self._engine).has_table(_measurements.name)

    def lookup(
        self, history: RoutingHistoryStore,
    ) -> Callable[[str, TaskType, ComplexityLevel], ModelMeasurements] | None:
        with self._transaction() as connection:
            have_reports = inspect(connection).has_table(_measurements.name) and connection.scalar(
                select(_measurements.c.id).where(self._scope(_measurements)).limit(1),
            ) is not None
        have_history = history.has_history()
        if not have_history:
            return self.latest if have_reports else None

        def read(model_id: str, task: TaskType, level: ComplexityLevel) -> ModelMeasurements:
            reported = self.latest(model_id, task, level) if have_reports else ModelMeasurements()
            observed = history.recent_performance(model_id, self._catalog.get(model_id).provider_model, task, level)
            latency = reported.p95_latency_ms
            if latency is None or latency.sample_count < MIN_LATENCY_SAMPLES:
                latency = observed.p95_latency_ms or latency
            return ModelMeasurements(latency, reported.quality, observed.median_output_tokens)

        return read

    def record(
        self,
        model_id: str,
        task: TaskType,
        complexity: ComplexityLevel,
        metric: PerformanceMetric,
        *,
        value: float,
        sample_count: int,
    ) -> None:
        model = self._catalog.get(model_id)
        if type(sample_count) is not int or sample_count <= 0:
            raise ValueError("sample_count must be a positive integer")
        if isinstance(value, bool) or not isfinite(value):
            raise ValueError("Measurement must be a finite number")
        if metric == PerformanceMetric.QUALITY and not 0 <= value <= 1:
            raise ValueError("Quality must be between 0 and 1")
        if metric == PerformanceMetric.P95_LATENCY_MS and value <= 0:
            raise ValueError("Latency must be positive")

        with self._transaction() as connection:
            connection.execute(_measurements.insert(), {
                "workspace_id": self._workspace_id,
                "model_id": model_id,
                "provider_model": model.provider_model,
                "task": task.value,
                "complexity": complexity.value,
                "metric": metric.value,
                "value": value,
                "sample_count": sample_count,
            })

    def latest(
        self, model_id: str, task: TaskType, complexity: ComplexityLevel
    ) -> ModelMeasurements:
        model = self._catalog.get(model_id)
        columns = _measurements.c
        lookup = select(columns.value, columns.sample_count).where(
            self._scope(_measurements), columns.model_id == model_id,
            columns.provider_model == model.provider_model,
            columns.task == task.value,
            columns.complexity == complexity.value,
        ).order_by(columns.id.desc()).limit(1)

        readings = {}
        with self._transaction() as connection:
            for metric in PerformanceMetric:
                row = connection.execute(lookup.where(columns.metric == metric.value)).first()
                readings[metric] = MeasuredValue(*row) if row is not None else None

        return ModelMeasurements(
            p95_latency_ms=readings[PerformanceMetric.P95_LATENCY_MS],
            quality=readings[PerformanceMetric.QUALITY],
        )
