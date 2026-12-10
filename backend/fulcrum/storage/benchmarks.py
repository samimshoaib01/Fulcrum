from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy import JSON, Column, DateTime, Integer, MetaData, String, Table, inspect, select
from sqlalchemy.engine import Engine, Row
from sqlalchemy.schema import CreateTable

from fulcrum.evaluation.reports import BenchmarkReport, BenchmarkRun, SavedBenchmark


_runs = Table(
    "benchmark_runs", MetaData(),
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


class BenchmarkStore:
    def __init__(self, engine: Engine):
        self._engine = engine

    def save(self, report: BenchmarkReport) -> SavedBenchmark:
        run = BenchmarkRun(
            id=uuid4(), created_at=datetime.now(timezone.utc), benchmark=report.benchmark,
            execution=report.execution, case_count=report.case_count,
        )
        with self._engine.begin() as connection:
            connection.execute(CreateTable(_runs, if_not_exists=True))
            connection.execute(_runs.insert().values(
                id=str(run.id), created_at=run.created_at, benchmark=run.benchmark, execution=run.execution,
                case_count=run.case_count, report=report.model_dump(mode="json"),
            ))
        return SavedBenchmark(**run.model_dump(), report=report)

    def list(self) -> list[BenchmarkRun]:
        columns = _runs.c
        with self._engine.connect() as connection:
            if not inspect(connection).has_table(_runs.name):
                return []
            query = select(columns.id, columns.created_at, columns.benchmark, columns.execution, columns.case_count)
            return [_summary(row) for row in connection.execute(query.order_by(columns.created_at.desc(), columns.id.desc()))]

    def get(self, run_id: UUID) -> SavedBenchmark | None:
        with self._engine.connect() as connection:
            if not inspect(connection).has_table(_runs.name):
                return None
            row = connection.execute(select(_runs).where(_runs.c.id == str(run_id))).first()
        return SavedBenchmark(**_summary(row).model_dump(), report=row.report) if row is not None else None
