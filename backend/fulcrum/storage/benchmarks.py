from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy import JSON, Column, DateTime, Integer, String, Table, inspect, select
from sqlalchemy.engine import Engine, Row

from fulcrum.evaluation.reports import BenchmarkReport, BenchmarkRun, SavedBenchmark

from .workspace import LEGACY_WORKSPACE_ID, WorkspaceStore, workspace_column, workspace_metadata


_runs = Table(
    "benchmark_runs", workspace_metadata,
    workspace_column(),
    Column("id", String(36), primary_key=True),
    Column("created_at", DateTime(timezone=True), nullable=False),
    Column("benchmark", String, nullable=False),
    Column("execution", String, nullable=False),
    Column("case_count", Integer, nullable=False),
    Column("report", JSON, nullable=False),
)


def _summary(row: Row) -> BenchmarkRun:
    return BenchmarkRun(
        id=row.id, created_at=row.created_at if row.created_at.tzinfo else row.created_at.replace(tzinfo=timezone.utc),
        benchmark=row.benchmark, execution=row.execution, case_count=row.case_count,
    )


class BenchmarkStore(WorkspaceStore):
    def __init__(self, engine: Engine, workspace_id: str = LEGACY_WORKSPACE_ID):
        super().__init__(engine, workspace_id)

    def save(self, report: BenchmarkReport) -> SavedBenchmark:
        run = BenchmarkRun(
            id=uuid4(), created_at=datetime.now(timezone.utc), benchmark=report.benchmark,
            execution=report.execution, case_count=report.case_count,
        )
        with self._transaction() as connection:
            connection.execute(_runs.insert().values(
                workspace_id=self._workspace_id, id=str(run.id), created_at=run.created_at, benchmark=run.benchmark, execution=run.execution,
                case_count=run.case_count, report=report.model_dump(mode="json"),
            ))
        return SavedBenchmark(**run.model_dump(), report=report)

    def list(self) -> list[BenchmarkRun]:
        columns = _runs.c
        with self._transaction() as connection:
            if not inspect(connection).has_table(_runs.name):
                return []
            query = select(columns.id, columns.created_at, columns.benchmark, columns.execution, columns.case_count)
            rows = connection.execute(query.where(self._scope(_runs)).order_by(columns.created_at.desc(), columns.id.desc()))
            return [_summary(row) for row in rows]

    def get(self, run_id: UUID) -> SavedBenchmark | None:
        with self._transaction() as connection:
            if not inspect(connection).has_table(_runs.name):
                return None
            row = connection.execute(select(_runs).where(self._scope(_runs), _runs.c.id == str(run_id))).first()
        return SavedBenchmark(**_summary(row).model_dump(), report=row.report) if row is not None else None
