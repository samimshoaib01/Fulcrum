from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from sqlalchemy.exc import SQLAlchemyError

from .reports import BenchmarkReport, BenchmarkRun, SavedBenchmark


api = APIRouter(prefix="/benchmarks", tags=["benchmarks"])


@api.get("")
def list_runs(request: Request) -> list[BenchmarkRun]:
    try:
        return request.app.state.benchmark_store.list()
    except SQLAlchemyError as error:
        raise HTTPException(503, "Benchmark history is unavailable.") from error


@api.post("", status_code=201)
def save_report(body: BenchmarkReport, request: Request) -> SavedBenchmark:
    try:
        return request.app.state.benchmark_store.save(body)
    except SQLAlchemyError as error:
        raise HTTPException(503, "Benchmark history is unavailable.") from error


@api.get("/{run_id}")
def get_run(run_id: UUID, request: Request) -> SavedBenchmark:
    try:
        result = request.app.state.benchmark_store.get(run_id)
    except SQLAlchemyError as error:
        raise HTTPException(503, "Benchmark history is unavailable.") from error
    if result is None:
        raise HTTPException(404, "Benchmark run was not found.")
    return result
