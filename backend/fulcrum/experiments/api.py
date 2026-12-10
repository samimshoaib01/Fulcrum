from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from sqlalchemy.exc import SQLAlchemyError

from fulcrum.prompt_analysis import ComplexityLevel, TaskType
from fulcrum.storage.experiments import ExperimentMissing, ExperimentStore, GradeUnavailable
from fulcrum.workspaces.api import require_admin

from .types import Assignment, Experiment, ExperimentReport, ExperimentSettings, Grade


api = APIRouter(prefix="/experiments", tags=["experiments"])


def _unavailable(error: Exception) -> HTTPException:
    if isinstance(error, ExperimentMissing):
        return HTTPException(404, "Experiment or experiment request was not found.")
    return HTTPException(503, "Experiment data is unavailable.")


def assign_subject(store: ExperimentStore, experiment_id: UUID, subject_id: UUID) -> Assignment | None:
    try:
        return store.assign(experiment_id, subject_id)
    except (SQLAlchemyError, ExperimentMissing) as error:
        raise _unavailable(error) from error


@api.get("")
def list_experiments(request: Request) -> list[Experiment]:
    try:
        return request.state.workspace.experiment_store.list()
    except SQLAlchemyError as error:
        raise _unavailable(error) from error


@api.get("/models")
def list_models(request: Request) -> list[str]:
    return request.state.workspace.experiment_store.models()


@api.post("", status_code=201, dependencies=[Depends(require_admin)])
def create_experiment(body: ExperimentSettings, request: Request) -> Experiment:
    try:
        return request.state.workspace.experiment_store.create(body)
    except ValueError as error:
        raise HTTPException(422, str(error)) from error
    except SQLAlchemyError as error:
        raise _unavailable(error) from error


@api.put("/{experiment_id}/stop", dependencies=[Depends(require_admin)])
def stop_experiment(experiment_id: UUID, request: Request) -> Experiment:
    try:
        return request.state.workspace.experiment_store.stop(experiment_id)
    except (SQLAlchemyError, ExperimentMissing) as error:
        raise _unavailable(error) from error


@api.get("/{experiment_id}/results")
def experiment_results(
    experiment_id: UUID, request: Request, task: TaskType | None = None,
    complexity: ComplexityLevel | None = None, max_p95_latency_ms: int | None = Query(default=None, ge=1),
) -> ExperimentReport:
    try:
        return request.state.workspace.experiment_store.report(experiment_id, task, complexity, max_p95_latency_ms)
    except (SQLAlchemyError, ExperimentMissing) as error:
        raise _unavailable(error) from error


@api.put("/{experiment_id}/requests/{request_id}/grade", dependencies=[Depends(require_admin)])
def grade_request(experiment_id: UUID, request_id: UUID, body: Grade, request: Request) -> Grade:
    try:
        request.state.workspace.experiment_store.grade(experiment_id, request_id, body.passed)
        return body
    except GradeUnavailable as error:
        raise HTTPException(409, str(error)) from error
    except (SQLAlchemyError, ExperimentMissing) as error:
        raise _unavailable(error) from error
