from collections import defaultdict
from datetime import datetime, timezone
from decimal import Decimal
from hmac import digest
from secrets import token_hex
from threading import Lock
from uuid import UUID, uuid4

from sqlalchemy import inspect, select
from sqlalchemy.dialects.postgresql import insert as postgres_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.engine import Connection, Engine, Row
from sqlalchemy.schema import CreateIndex, CreateTable

from fulcrum.experiments.analysis import Observation, compare_to_control, mark_frontier, summarize
from fulcrum.experiments.types import Assignment, Experiment, ExperimentReport, ExperimentSettings, percent_bucket
from fulcrum.prompt_analysis import ComplexityLevel, TaskType

from .experiment_tables import assignments, by_experiment, experiments, exposures
from .routing_history import _history

from .workspace import LEGACY_WORKSPACE_ID, WorkspaceStore


STRATEGY_VERSION = "median-ratio-v1"


class ExperimentMissing(LookupError):
    pass


class GradeUnavailable(ValueError):
    pass


def _utc(value: datetime | None) -> datetime | None:
    return value if value is None or value.tzinfo is not None else value.replace(tzinfo=timezone.utc)


def _experiment(row: Row) -> Experiment:
    return Experiment(
        id=row.id, strategy_version=row.strategy_version, created_at=_utc(row.created_at),
        stopped_at=_utc(row.stopped_at), **row.settings,
    )


def _observation(row: Row) -> Observation:
    costs = [attempt.get("estimated_cost_usd") for attempt in row.attempts if attempt["status"] != "skipped"]
    return Observation(
        row.subject_key, row.status, sum((Decimal(str(cost)) for cost in costs if cost is not None), Decimal(0)),
        all(cost is not None for cost in costs), row.elapsed_ms, row.grading_sampled, row.grade, row.feedback,
    )


class ExperimentStore(WorkspaceStore):
    def __init__(self, engine: Engine, model_ids: frozenset[str], workspace_id: str | None = None) -> None:
        super().__init__(engine, workspace_id or LEGACY_WORKSPACE_ID)
        self._model_ids = model_ids
        self._initialized = workspace_id is not None
        self._initializing = Lock()

    def initialize(self) -> None:
        with self._initializing:
            if self._initialized:
                return
            with self._transaction() as connection:
                for table in (experiments, assignments, exposures):
                    connection.execute(CreateTable(table, if_not_exists=True))
                connection.execute(CreateIndex(by_experiment, if_not_exists=True))
            self._initialized = True

    def models(self) -> list[str]:
        return sorted(self._model_ids)

    def create(self, settings: ExperimentSettings) -> Experiment:
        for arm in settings.arms:
            if arm.fixed_model_id is not None and arm.fixed_model_id not in self._model_ids:
                raise ValueError(f"Fixed model is unavailable: {arm.fixed_model_id}")
        self.initialize()
        with self._transaction() as connection:
            row = connection.execute(experiments.insert().values(
                workspace_id=self._workspace_id, id=str(uuid4()), settings=settings.model_dump(mode="json"), strategy_version=STRATEGY_VERSION,
                salt=token_hex(16), created_at=datetime.now(timezone.utc),
            ).returning(experiments)).one()
        return _experiment(row)

    def list(self) -> list[Experiment]:
        self.initialize()
        with self._transaction() as connection:
            return [_experiment(row) for row in connection.execute(
                select(experiments).where(self._scope(experiments)).order_by(experiments.c.created_at.desc())
            )]

    def _find(self, connection: Connection, experiment_id: UUID) -> Row:
        row = connection.execute(select(experiments).where(self._scope(experiments), experiments.c.id == str(experiment_id))).first()
        if row is None:
            raise ExperimentMissing
        return row

    def stop(self, experiment_id: UUID) -> Experiment:
        self.initialize()
        with self._transaction() as connection:
            connection.execute(experiments.update().where(
                self._scope(experiments), experiments.c.id == str(experiment_id), experiments.c.stopped_at.is_(None),
            ).values(stopped_at=datetime.now(timezone.utc)))
            return _experiment(self._find(connection, experiment_id))

    def assign(self, experiment_id: UUID, subject_id: UUID) -> Assignment | None:
        self.initialize()
        with self._transaction() as connection:
            row = self._find(connection, experiment_id)
            if row.stopped_at is not None or row.strategy_version != STRATEGY_VERSION:
                return None
            experiment = _experiment(row)
            key = bytes.fromhex(row.salt)
            subject_key = digest(key, subject_id.bytes, "sha256").hex()
            arm_id = connection.scalar(select(assignments.c.arm_id).where(
                self._scope(assignments), assignments.c.experiment_id == str(experiment_id), assignments.c.subject_key == subject_key,
            ))
            if arm_id is None:
                bucket = percent_bucket(digest(key, b"assignment" + subject_id.bytes, "sha256"))
                for arm in experiment.arms:
                    if bucket < arm.allocation:
                        arm_id = arm.id
                        break
                    bucket -= arm.allocation
                insert = sqlite_insert if connection.dialect.name == "sqlite" else postgres_insert
                connection.execute(insert(assignments).values(
                    workspace_id=self._workspace_id, experiment_id=str(experiment_id), subject_key=subject_key, arm_id=arm_id,
                ).on_conflict_do_nothing())
            assigned = next(arm for arm in experiment.arms if arm.id == arm_id)
        return Assignment(experiment_id, assigned, subject_key, experiment.grading_sample_percent)

    def report(
        self, experiment_id: UUID, task: TaskType | None, complexity: ComplexityLevel | None,
        max_p95_latency_ms: int | None = None,
    ) -> ExperimentReport:
        self.initialize()
        grouped = defaultdict(list)
        with self._transaction() as connection:
            experiment = _experiment(self._find(connection, experiment_id))
            if inspect(connection).has_table(_history.name):
                query = select(
                    exposures.c.arm_id, exposures.c.subject_key, exposures.c.elapsed_ms,
                    exposures.c.grading_sampled, exposures.c.grade, _history.c.status,
                    _history.c.attempts, _history.c.feedback,
                ).select_from(exposures.join(_history, exposures.c.request_id == _history.c.id)).where(
                    self._scope(exposures), self._scope(_history), exposures.c.experiment_id == str(experiment_id),
                )
                if task is not None:
                    query = query.where(_history.c.task == task.value)
                if complexity is not None:
                    query = query.where(_history.c.complexity == complexity.value)
                for row in connection.execute(query):
                    grouped[row.arm_id].append(_observation(row))
        arms = [summarize(arm.id, grouped[arm.id]) for arm in experiment.arms]
        compare_to_control(arms)
        return ExperimentReport(experiment=experiment, arms=arms,
                                frontier_arm_ids=mark_frontier(arms, max_p95_latency_ms))

    def grade(self, experiment_id: UUID, request_id: UUID, grade: bool | None) -> None:
        self.initialize()
        with self._transaction() as connection:
            criteria = (self._scope(exposures), exposures.c.request_id == str(request_id), exposures.c.experiment_id == str(experiment_id))
            sampled = connection.execute(select(exposures.c.grading_sampled).where(*criteria)).first()
            if sampled is None:
                raise ExperimentMissing
            status = connection.scalar(select(_history.c.status).where(self._scope(_history), _history.c.id == str(request_id)))
            if not sampled.grading_sampled or status != "completed":
                raise GradeUnavailable("A grade requires a sampled request that produced an answer.")
            connection.execute(exposures.update().where(*criteria).values(grade=grade))
