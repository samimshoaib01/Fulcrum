from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.exc import SQLAlchemyError
from fulcrum.workspaces.api import charge_demo_benchmark, require_admin

from .reports import BenchmarkReport, BenchmarkRun, SavedBenchmark


api = APIRouter(prefix="/benchmarks", tags=["benchmarks"])


@api.get("")
def list_runs(request: Request) -> list[BenchmarkRun]:
    try:
        return request.state.workspace.benchmark_store.list()
    except SQLAlchemyError as error:
        raise HTTPException(503, "Benchmark history is unavailable.") from error


@api.post("", status_code=201, dependencies=[Depends(require_admin), Depends(charge_demo_benchmark)])
def save_report(body: BenchmarkReport, request: Request) -> SavedBenchmark:
    if getattr(request.state, "demo", False) and len(body.model_dump_json().encode()) > 512 * 1024:
        raise HTTPException(413, "Live demo benchmark reports must be 512 KiB or smaller.")
    try:
        return request.state.workspace.benchmark_store.save(body)
    except SQLAlchemyError as error:
        raise HTTPException(503, "Benchmark history is unavailable.") from error


@api.get("/{run_id}")
def get_run(run_id: UUID, request: Request) -> SavedBenchmark:
    try:
        result = request.state.workspace.benchmark_store.get(run_id)
    except SQLAlchemyError as error:
        raise HTTPException(503, "Benchmark history is unavailable.") from error
    if result is None:
        raise HTTPException(404, "Benchmark run was not found.")
    return result
