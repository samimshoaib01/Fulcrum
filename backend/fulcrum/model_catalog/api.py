from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel
from sqlalchemy.exc import SQLAlchemyError

from fulcrum.overview.api import provider_nodes
from fulcrum.overview.types import ProviderNode
from fulcrum.prompt_analysis import ComplexityLevel, TaskType
from fulcrum.routing.learning import FeedbackCounts, quality_belief
from fulcrum.routing.types import RoutingPolicy

from fulcrum.workspaces.api import charge_dashboard_request, require_models_read

from .catalog import ModelPerformance, ModelSpec


api = APIRouter(prefix="/models", tags=["models"])
_UNKNOWN_QUALITY_PRIOR = RoutingPolicy().unknown_quality_score


class CatalogEntry(ModelSpec):
    id: str
    available: bool
    effective_capabilities: list[str]
    performance: ModelPerformance
    feedback: FeedbackCounts
    learned_quality: float | None = None


class CatalogView(BaseModel):
    models: list[CatalogEntry]
    providers: list[ProviderNode]
    measurements_available: bool
    provider_health_available: bool = True


@api.get("", dependencies=[Depends(require_models_read), Depends(charge_dashboard_request)])
def models(request: Request, task: TaskType = TaskType.FACTUAL,
           complexity: ComplexityLevel = ComplexityLevel.EASY) -> CatalogView:
    state = request.app.state
    workspace = request.state.workspace
    catalog = state.model_catalog
    providers, health_available = provider_nodes(catalog, workspace.model_executor)
    adapters = state.provider_capabilities

    def entries(lookup=None, feedback=None):
        result = []
        for key, model in sorted(catalog.models.items()):
            performance = catalog.performance_for(
                key, task, complexity, measurements=lookup(key, task, complexity) if lookup else None,
            )
            counts = (feedback or {}).get((key, model.provider_model, complexity), FeedbackCounts())
            prior = performance.quality.value
            learned = None
            if counts.positive or counts.negative:
                learned = quality_belief(prior if prior is not None else _UNKNOWN_QUALITY_PRIOR, counts).mean
            result.append(CatalogEntry(
                **model.model_dump(), id=key, available=model.enabled and model.provider in adapters,
                effective_capabilities=sorted(model.capabilities & adapters.get(model.provider, frozenset()))
                if model.enabled else [],
                performance=performance, feedback=counts, learned_quality=learned,
            ))
        return result

    try:
        lookup = workspace.performance_store.lookup(workspace.routing_history_store)
        feedback = workspace.routing_history_store.learning_snapshot(task, (complexity,))
        return CatalogView(
            models=entries(lookup, feedback), providers=providers, measurements_available=lookup is not None,
            provider_health_available=health_available,
        )
    except SQLAlchemyError:
        return CatalogView(
            models=entries(), providers=providers, measurements_available=False,
            provider_health_available=health_available,
        )
