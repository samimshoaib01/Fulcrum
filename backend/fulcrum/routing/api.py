import logging
from dataclasses import dataclass, replace
from decimal import Decimal
from functools import cache
from time import monotonic, perf_counter
from typing import Annotated, Literal, Self
from uuid import UUID

from anyio import CancelScope, get_cancelled_exc_class
from fastapi import Depends, APIRouter, HTTPException, Query, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.encoders import jsonable_encoder
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field, StringConstraints, ValidationError, model_validator
from sqlalchemy.exc import SQLAlchemyError

from fulcrum.workspaces.api import (
    charge_dashboard_request, charge_generation_request, require_admin, require_generation, require_member,
    require_models_read,
)
from fulcrum.billing.api import RequestBudget, require_profile
from fulcrum.execution import ExecutionResult, ModelExecutor, ProviderHealth
from fulcrum.execution.generate import StreamSink
from fulcrum.execution.health import ProviderHealthUnavailable
from fulcrum.experiments.api import assign_subject
from fulcrum.experiments.types import Assignment, Exposure
from fulcrum.prompt_analysis import AttachmentKind, ComplexityLevel, PromptAnalysis, PromptAnalyzer, TaskType
from fulcrum.providers.types import ErrorKind, Message, ProviderError, SamplingOptions, estimate_text_tokens
from fulcrum.storage.model_performance import MeasuredPerformanceStore
from fulcrum.storage.routing_history import (
    FeedbackUnavailable, FeedbackUpdate, RequestHistory, RequestPage, RequestStatus, RoutingHistoryStore,
    UnknownHistoryCursor,
)
from fulcrum.storage.routing_rules import RoutingRuleStore, UnknownRuleModel

from .history_export import export_history
from .learning import ThompsonExploration
from .router import ModelRouter
from .rules import RoutingRule, RoutingRules, SavedRuleSet
from .types import Preference, RoutingDecision, RoutingOptions


api = APIRouter(prefix="/routing", tags=["routing"])
generation_api = APIRouter(prefix="/routing", tags=["routing"])
diagnostics_api = APIRouter(prefix="/routing", tags=["routing"])
logger = logging.getLogger(__name__)


class RoutingPreviewRequest(RoutingOptions):
    prompt: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    input_tokens: Annotated[int, Field(strict=True, ge=0)] | None = None
    attachments: tuple[AttachmentKind, ...] = ()
    rule_set_id: UUID | None = None

    @model_validator(mode="after")
    def check_attachment_tokens(self) -> Self:
        if self.attachments and self.input_tokens is None:
            raise ValueError("Provide input_tokens for requests that include attachments")
        return self


class RoutingPreview(BaseModel):
    analysis: PromptAnalysis
    decision: RoutingDecision
    input_tokens_source: Literal["estimate", "provided"]
    measurements_available: bool
    rule_set_id: UUID | None = None


class DraftRulePreview(RoutingPreviewRequest):
    rules: tuple[RoutingRule, ...]


class RuleComparison(BaseModel):
    baseline: RoutingPreview
    draft: RoutingPreview


class GenerationResponse(BaseModel):
    request_id: UUID
    history_saved: bool
    routing: RoutingPreview
    execution: ExecutionResult
    billing_profile_id: UUID | None = None
    experiment: Exposure | None = None


class GenerationBody(RoutingPreviewRequest):
    billing_profile_id: UUID | None = None
    experiment_id: UUID | None = None
    experiment_subject_id: UUID | None = None

    @model_validator(mode="after")
    def check_experiment_fields(self) -> Self:
        if (self.experiment_id is None) != (self.experiment_subject_id is None):
            raise ValueError("Provide both experiment_id and experiment_subject_id")
        return self


def _get_rules(store: RoutingRuleStore, rule_set_id: UUID) -> SavedRuleSet:
    try:
        saved = store.get(rule_set_id)
    except (SQLAlchemyError, ValidationError) as error:
        raise HTTPException(status_code=503, detail="Saved routing rules are unavailable.") from error
    if saved is None:
        raise HTTPException(status_code=404, detail="Routing rule set was not found.")
    return saved


@api.post("/rule-sets", status_code=201, dependencies=[Depends(require_admin)])
def create_rule_set(body: RoutingRules, request: Request) -> SavedRuleSet:
    store: RoutingRuleStore = request.state.workspace.routing_rule_store
    try:
        return store.create(body)
    except UnknownRuleModel as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except SQLAlchemyError as error:
        raise HTTPException(status_code=503, detail="Saved routing rules are unavailable.") from error


@api.get("/rule-sets")
def list_rule_sets(request: Request) -> list[SavedRuleSet]:
    store: RoutingRuleStore = request.state.workspace.routing_rule_store
    try:
        return store.list()
    except (SQLAlchemyError, ValidationError) as error:
        raise HTTPException(status_code=503, detail="Saved routing rules are unavailable.") from error


@api.get("/rule-sets/{rule_set_id}")
def get_rule_set(rule_set_id: UUID, request: Request) -> SavedRuleSet:
    return _get_rules(request.state.workspace.routing_rule_store, rule_set_id)


@api.put("/rule-sets/{rule_set_id}", dependencies=[Depends(require_admin)])
def replace_rule_set(rule_set_id: UUID, body: RoutingRules, request: Request) -> SavedRuleSet:
    store: RoutingRuleStore = request.state.workspace.routing_rule_store
    try:
        saved = store.replace(rule_set_id, body)
    except UnknownRuleModel as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except SQLAlchemyError as error:
        raise HTTPException(status_code=503, detail="Saved routing rules are unavailable.") from error
    if saved is None:
        raise HTTPException(status_code=404, detail="Routing rule set was not found.")
    return saved


def _plans(
    body: RoutingPreviewRequest,
    request: Request,
    model_router: ModelRouter,
    preferences: tuple[Preference, ...],
    exploration: ThompsonExploration | None = None,
    assignment: Assignment | None = None,
    *,
    draft_rules: RoutingRules | None = None,
    requested_model_id: str | None = None,
    complete_chat: bool = False,
) -> list[RoutingPreview]:
    analyzer: PromptAnalyzer = request.app.state.prompt_analyzer
    store: MeasuredPerformanceStore = request.state.workspace.performance_store
    history: RoutingHistoryStore = request.state.workspace.routing_history_store
    rules = (
        _get_rules(request.state.workspace.routing_rule_store, body.rule_set_id)
        if body.rule_set_id is not None else None
    )
    analysis = analyzer.analyze(body.prompt, attachments=body.attachments)
    if complete_chat and analysis.needs_clarification:
        analysis = replace(analysis, needs_clarification=False)
    input_tokens = body.input_tokens
    if input_tokens is None:
        # A cheap approximation for previews. Callers can supply token counts for the full input.
        input_tokens = estimate_text_tokens(body.prompt)

    learning = None if assignment is not None else {}
    if learning is not None and not analysis.needs_clarification:
        levels = (analysis.complexity_level, *analysis.plausible_complexity_levels)
        try:
            learning = history.learning_snapshot(analysis.task_type, levels)
        except SQLAlchemyError:
            logger.warning("Routing feedback state is unavailable.")

    rule_variants = (None, draft_rules) if draft_rules is not None else (rules,) * len(preferences)
    options = [(body.model_copy(update={"preference": preference}), variant)
               for preference, variant in zip(preferences, rule_variants, strict=True)]
    try:
        lookup = store.lookup(history) if not analysis.needs_clarification else None
        available = lookup is not None
        if lookup is not None and len(preferences) > 1:
            lookup = cache(lookup)
        decisions = [model_router.route(
            analysis, input_tokens, option, measurements=lookup,
            rules=variant, learning=learning, exploration=exploration,
            fixed_model_id=assignment.arm.fixed_model_id if assignment else None, requested_model_id=requested_model_id,
        ) for option, variant in options]
    except SQLAlchemyError:
        available = False
        decisions = [model_router.route(
            analysis, input_tokens, option, rules=variant, learning=learning, exploration=exploration,
            fixed_model_id=assignment.arm.fixed_model_id if assignment else None, requested_model_id=requested_model_id,
        ) for option, variant in options]

    return [RoutingPreview(
        analysis=analysis,
        decision=decision,
        input_tokens_source="estimate" if body.input_tokens is None else "provided",
        measurements_available=available,
        rule_set_id=body.rule_set_id,
    ) for decision in decisions]


@generation_api.post("/preview", dependencies=[Depends(require_generation), Depends(charge_dashboard_request)])
def preview(body: RoutingPreviewRequest, request: Request) -> RoutingPreview:
    state = request.app.state
    router = state.generation_router if request.state.api_key is not None else state.model_router
    with state.telemetry.span("fulcrum.routing.plan") as span:
        plan = _plans(body, request, router, (body.preference,))[0]
        span.set_attributes({"fulcrum.routing.preference": body.preference.value, "fulcrum.routing.outcome": plan.decision.status})
    state.telemetry.routing_decisions.labels("preview", body.preference.value, plan.decision.status).inc()
    return plan


@api.post("/compare", dependencies=[Depends(require_member)])
def compare_routes(body: RoutingPreviewRequest, request: Request) -> list[RoutingPreview]:
    return _plans(body, request, request.app.state.generation_router, tuple(Preference))


@api.post("/rule-sets/preview", dependencies=[Depends(require_member)])
def preview_rule_draft(body: DraftRulePreview, request: Request) -> RuleComparison:
    if body.rule_set_id is not None:
        raise HTTPException(422, "Provide draft rules without a saved rule set ID.")
    try:
        rules = RoutingRules(rules=body.rules)
        request.state.workspace.routing_rule_store.validate_models(rules)
    except (UnknownRuleModel, ValidationError) as error:
        raise HTTPException(422, str(error)) from error
    baseline, draft = _plans(
        body, request, request.app.state.generation_router, (body.preference, body.preference), draft_rules=rules,
    )
    return RuleComparison(baseline=baseline, draft=draft)


@diagnostics_api.get("/provider-health", dependencies=[Depends(require_models_read), Depends(charge_dashboard_request)])
def provider_health(request: Request) -> tuple[ProviderHealth, ...]:
    executor: ModelExecutor = request.state.workspace.model_executor
    try:
        return executor.provider_health()
    except ProviderHealthUnavailable as error:
        raise HTTPException(503, "Shared provider health is temporarily unavailable.") from error


@api.get("/requests/export")
def download_history(
    request: Request, format: Literal["csv", "json"] = "csv", task: TaskType | None = None,
    complexity: ComplexityLevel | None = None, status: RequestStatus | None = None,
    served_model_id: Annotated[str | None, Query(max_length=200)] = None,
) -> StreamingResponse:
    store: RoutingHistoryStore = request.state.workspace.routing_history_store
    filters = {"task": task, "complexity": complexity, "status": status, "served_model_id": served_model_id}
    try:
        first = store.list_requests(limit=100, **filters)
    except SQLAlchemyError as error:
        raise HTTPException(503, "Routing history is unavailable.") from error
    return StreamingResponse(
        export_history(store, first, format, filters),
        media_type="text/csv; charset=utf-8" if format == "csv" else "application/json",
        headers={"Content-Disposition": f'attachment; filename="fulcrum-requests.{format}"', "Cache-Control": "no-store"},
    )


@api.get("/requests/{request_id}")
def request_history(request_id: UUID, request: Request) -> RequestHistory:
    store: RoutingHistoryStore = request.state.workspace.routing_history_store
    try:
        history = store.get(request_id)
    except SQLAlchemyError as error:
        raise HTTPException(status_code=503, detail="Routing history is unavailable.") from error
    if history is None:
        raise HTTPException(status_code=404, detail="Routing request was not found.")
    return history


@api.get("/requests")
def list_requests(
    request: Request, limit: Annotated[int, Query(ge=1, le=100)] = 25,
    before: UUID | None = None, task: TaskType | None = None, complexity: ComplexityLevel | None = None,
    status: RequestStatus | None = None, served_model_id: Annotated[str | None, Query(max_length=200)] = None,
) -> RequestPage:
    store: RoutingHistoryStore = request.state.workspace.routing_history_store
    try:
        return store.list_requests(limit=limit, before=before, task=task, complexity=complexity,
                                   status=status, served_model_id=served_model_id)
    except UnknownHistoryCursor as error:
        raise HTTPException(status_code=404, detail="Request history cursor was not found.") from error
    except SQLAlchemyError as error:
        raise HTTPException(status_code=503, detail="Routing history is unavailable.") from error


@api.put("/requests/{request_id}/feedback", dependencies=[Depends(require_member)])
def update_feedback(request_id: UUID, body: FeedbackUpdate, request: Request) -> FeedbackUpdate:
    store: RoutingHistoryStore = request.state.workspace.routing_history_store
    try:
        updated = store.set_feedback(request_id, body.rating)
    except FeedbackUnavailable as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except SQLAlchemyError as error:
        raise HTTPException(status_code=503, detail="Routing feedback is unavailable.") from error
    if not updated:
        raise HTTPException(status_code=404, detail="Routing request was not found.")
    return body


@dataclass(frozen=True)
class PreparedGeneration:
    body: GenerationBody
    plan: RoutingPreview
    request_id: UUID
    started: float
    assignment: Assignment | None


async def prepare_generation(
    body: GenerationBody, request: Request, *, requested_model_id: str | None = None, complete_chat: bool = False,
) -> PreparedGeneration:
    started = perf_counter()
    billing = request.state.workspace.billing_store
    if body.billing_profile_id is not None:
        await run_in_threadpool(require_profile, billing, body.billing_profile_id)
    assignment = None
    if body.experiment_id is not None and body.experiment_subject_id is not None:
        assignment = await run_in_threadpool(
            assign_subject, request.state.workspace.experiment_store, body.experiment_id, body.experiment_subject_id,
        )
    if assignment is not None and assignment.arm.preference is not None:
        body = body.model_copy(update={"preference": assignment.arm.preference})
    exploration = request.app.state.routing_exploration if assignment is None and requested_model_id is None else None
    telemetry = request.app.state.telemetry
    with telemetry.span("fulcrum.routing.plan") as span:
        plans = await run_in_threadpool(
            _plans, body, request, request.app.state.generation_router, (body.preference,), exploration, assignment,
            requested_model_id=requested_model_id, complete_chat=complete_chat,
        )
        plan = plans[0]
        span.set_attributes({"fulcrum.routing.preference": body.preference.value, "fulcrum.routing.outcome": plan.decision.status})
    telemetry.routing_decisions.labels("generate", body.preference.value, plan.decision.status).inc()
    history: RoutingHistoryStore = request.state.workspace.routing_history_store
    snapshot = plan.model_dump(mode="json")
    if body.billing_profile_id is not None:
        snapshot["billing_profile_id"] = str(body.billing_profile_id)
    try:
        with CancelScope(shield=True):
            request_id = await run_in_threadpool(
                history.begin, plan.analysis.task_type,
                plan.decision.ranking_level or plan.analysis.complexity_level,
                snapshot,
                assignment=assignment,
            )
    except SQLAlchemyError as error:
        raise HTTPException(status_code=503, detail="Routing history is unavailable. Generation did not start.") from error

    prepared = PreparedGeneration(body, plan, request_id, started, assignment)

    async def finalize_timeout() -> None:
        await _finish_generation(prepared, request, ExecutionResult("failed", error=ProviderError(ErrorKind.TIMEOUT).details))

    request.state.finalize_generation_timeout = finalize_timeout
    return prepared


async def run_generation(
    prepared: PreparedGeneration, request: Request, messages: tuple[Message, ...],
    *, sampling: SamplingOptions = SamplingOptions(), on_text: StreamSink | None = None,
) -> GenerationResponse:
    body, plan, request_id, assignment = prepared.body, prepared.plan, prepared.request_id, prepared.assignment
    billing = request.state.workspace.billing_store
    updates = request.state.workspace.overview_updates
    updates.notify()
    executor: ModelExecutor = request.state.workspace.model_executor
    budget = None
    if body.billing_profile_id is not None:
        budget = RequestBudget(billing, body.billing_profile_id, request_id, plan.decision.required_capabilities)
    execution = None
    try:
        execution = await executor.generate(
            plan.decision, messages, budget=budget, token_quota=request.state.quota,
            sampling=sampling, on_text=on_text, deadline=getattr(request.state, "generation_deadline", None),
        )
    except get_cancelled_exc_class():
        deadline = getattr(request.state, "generation_deadline", None)
        kind = ErrorKind.TIMEOUT if deadline is not None and monotonic() >= deadline else ErrorKind.CLIENT_DISCONNECTED
        execution = ExecutionResult("failed", error=ProviderError(kind).details)
        raise
    except Exception:
        execution = ExecutionResult("failed", error=ProviderError(ErrorKind.GENERATION_FAILED).details)
        raise
    finally:
        if execution is not None:
            request.app.state.telemetry.generations.labels(execution.status).inc()
            with CancelScope(shield=True):
                history_saved = await _finish_generation(prepared, request, execution)
                if history_saved:
                    request.state.finalize_generation_timeout = None
    return GenerationResponse(
        request_id=request_id, history_saved=history_saved, routing=plan, execution=execution,
        billing_profile_id=body.billing_profile_id,
        experiment=assignment.exposure(request_id) if assignment is not None else None,
    )


async def _finish_generation(
    prepared: PreparedGeneration, request: Request, execution: ExecutionResult,
) -> bool:
    request_id, plan, started, assignment = (
        prepared.request_id, prepared.plan, prepared.started, prepared.assignment,
    )
    history = request.state.workspace.routing_history_store
    updates = request.state.workspace.overview_updates
    experiment_duration = round((perf_counter() - started) * 1000) if assignment is not None else None
    served = next((item for item in plan.decision.candidates if item.model_id == execution.served_model_id), None)
    history_saved = True
    try:
        await run_in_threadpool(
            history.finish, request_id, execution.status,
            jsonable_encoder(execution.attempts, custom_encoder={Decimal: str}),
            jsonable_encoder(execution.error),
            served.model_id if served is not None else None,
            served.provider_model if served is not None else None,
            **({"experiment_latency_ms": experiment_duration} if assignment is not None else {}),
        )
    except SQLAlchemyError:
        # Return any paid response and leave the original history entry pending.
        history_saved = False
        logger.warning("Could not finalize routing history for request %s", request_id)
    finally:
        updates.notify()
    return history_saved


@generation_api.post("/generate", responses={
    429: {"description": "A request, token, or spending limit was reached"},
    502: {"model": GenerationResponse, "description": "Generation failed"},
    503: {"model": GenerationResponse, "description": "Provider circuit is temporarily open"},
    504: {"model": GenerationResponse, "description": "Generation timed out"},
}, dependencies=[Depends(require_generation), Depends(charge_generation_request)])
async def generate(body: GenerationBody, request: Request, response: Response) -> GenerationResponse:
    prepared = await prepare_generation(body, request)
    result = await run_generation(prepared, request, (Message("user", body.prompt),))
    execution = result.execution
    if execution.status == "failed":
        status_by_error = {
            ErrorKind.CIRCUIT_OPEN: 503, ErrorKind.TIMEOUT: 504,
            ErrorKind.PROFILE_BUDGET_EXHAUSTED: 429, ErrorKind.BILLING_UNAVAILABLE: 503,
            ErrorKind.TOKEN_LIMIT_EXCEEDED: 429, ErrorKind.RATE_LIMITER_UNAVAILABLE: 503,
            ErrorKind.PROVIDER_HEALTH_UNAVAILABLE: 503,
            ErrorKind.PROVIDER_QUOTA_EXCEEDED: 429, ErrorKind.PROVIDER_CAPACITY_EXCEEDED: 503,
            ErrorKind.PROVIDER_LIMITER_UNAVAILABLE: 503,
        }
        kind = execution.error.kind if execution.error is not None else None
        response.status_code = status_by_error.get(kind, 502)
        if response.status_code in (429, 503) and execution.error and execution.error.retry_after_seconds is not None:
            response.headers["Retry-After"] = str(int(execution.error.retry_after_seconds))
    return result
