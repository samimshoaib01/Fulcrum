import logging
from decimal import Decimal
from typing import Annotated, Literal, Self
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, Field, StringConstraints, ValidationError, model_validator
from sqlalchemy.exc import SQLAlchemyError

from fulcrum.billing.api import RequestBudget, require_profile
from fulcrum.execution import ExecutionResult, ModelExecutor, ProviderHealth
from fulcrum.prompt_analysis import AttachmentKind, PromptAnalysis, PromptAnalyzer
from fulcrum.providers.types import ErrorKind, Message, estimate_text_tokens
from fulcrum.storage.model_performance import MeasuredPerformanceStore
from fulcrum.storage.routing_history import FeedbackUnavailable, FeedbackUpdate, RequestHistory, RoutingHistoryStore
from fulcrum.storage.routing_rules import RoutingRuleStore, UnknownRuleModel

from .learning import ThompsonExploration
from .router import ModelRouter
from .rules import RoutingRules, SavedRuleSet
from .types import RoutingDecision, RoutingOptions


api = APIRouter(prefix="/routing", tags=["routing"])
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


class GenerationResponse(BaseModel):
    request_id: UUID
    history_saved: bool
    routing: RoutingPreview
    execution: ExecutionResult
    billing_profile_id: UUID | None = None


class GenerationBody(RoutingPreviewRequest):
    billing_profile_id: UUID | None = None


def _get_rules(store: RoutingRuleStore, rule_set_id: UUID) -> SavedRuleSet:
    try:
        saved = store.get(rule_set_id)
    except (SQLAlchemyError, ValidationError) as error:
        raise HTTPException(status_code=503, detail="Saved routing rules are unavailable.") from error
    if saved is None:
        raise HTTPException(status_code=404, detail="Routing rule set was not found.")
    return saved


@api.post("/rule-sets", status_code=201)
def create_rule_set(body: RoutingRules, request: Request) -> SavedRuleSet:
    store: RoutingRuleStore = request.app.state.routing_rule_store
    try:
        return store.create(body)
    except UnknownRuleModel as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except SQLAlchemyError as error:
        raise HTTPException(status_code=503, detail="Saved routing rules are unavailable.") from error


@api.get("/rule-sets/{rule_set_id}")
def get_rule_set(rule_set_id: UUID, request: Request) -> SavedRuleSet:
    return _get_rules(request.app.state.routing_rule_store, rule_set_id)


@api.put("/rule-sets/{rule_set_id}")
def replace_rule_set(rule_set_id: UUID, body: RoutingRules, request: Request) -> SavedRuleSet:
    store: RoutingRuleStore = request.app.state.routing_rule_store
    try:
        saved = store.replace(rule_set_id, body)
    except UnknownRuleModel as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except SQLAlchemyError as error:
        raise HTTPException(status_code=503, detail="Saved routing rules are unavailable.") from error
    if saved is None:
        raise HTTPException(status_code=404, detail="Routing rule set was not found.")
    return saved


def _plan(
    body: RoutingPreviewRequest,
    request: Request,
    model_router: ModelRouter,
    exploration: ThompsonExploration | None = None,
) -> RoutingPreview:
    analyzer: PromptAnalyzer = request.app.state.prompt_analyzer
    store: MeasuredPerformanceStore = request.app.state.performance_store
    history: RoutingHistoryStore = request.app.state.routing_history_store
    rules = (
        _get_rules(request.app.state.routing_rule_store, body.rule_set_id)
        if body.rule_set_id is not None else None
    )
    analysis = analyzer.analyze(body.prompt, attachments=body.attachments)
    input_tokens = body.input_tokens
    if input_tokens is None:
        # A cheap approximation for previews. Callers can supply token counts for the full input.
        input_tokens = estimate_text_tokens(body.prompt)

    learning = {}
    if not analysis.needs_clarification:
        levels = (analysis.complexity_level, *analysis.plausible_complexity_levels)
        try:
            learning = history.learning_snapshot(analysis.task_type, levels)
        except SQLAlchemyError:
            logger.warning("Routing feedback state is unavailable.")

    try:
        lookup = store.lookup(history) if not analysis.needs_clarification else None
        available = lookup is not None
        decision = model_router.route(
            analysis, input_tokens, body, measurements=lookup,
            rules=rules, learning=learning, exploration=exploration,
        )
    except SQLAlchemyError:
        available = False
        decision = model_router.route(
            analysis, input_tokens, body, rules=rules, learning=learning, exploration=exploration,
        )

    return RoutingPreview(
        analysis=analysis,
        decision=decision,
        input_tokens_source="estimate" if body.input_tokens is None else "provided",
        measurements_available=available,
        rule_set_id=body.rule_set_id,
    )


@api.post("/preview")
def preview(body: RoutingPreviewRequest, request: Request) -> RoutingPreview:
    return _plan(body, request, request.app.state.model_router)


@api.get("/provider-health")
def provider_health(request: Request) -> tuple[ProviderHealth, ...]:
    executor: ModelExecutor = request.app.state.model_executor
    return executor.provider_health()


@api.get("/requests/{request_id}")
def request_history(request_id: UUID, request: Request) -> RequestHistory:
    store: RoutingHistoryStore = request.app.state.routing_history_store
    try:
        history = store.get(request_id)
    except SQLAlchemyError as error:
        raise HTTPException(status_code=503, detail="Routing history is unavailable.") from error
    if history is None:
        raise HTTPException(status_code=404, detail="Routing request was not found.")
    return history


@api.put("/requests/{request_id}/feedback")
def update_feedback(request_id: UUID, body: FeedbackUpdate, request: Request) -> FeedbackUpdate:
    store: RoutingHistoryStore = request.app.state.routing_history_store
    try:
        updated = store.set_feedback(request_id, body.rating)
    except FeedbackUnavailable as error:
        raise HTTPException(status_code=409, detail=str(error)) from error
    except SQLAlchemyError as error:
        raise HTTPException(status_code=503, detail="Routing feedback is unavailable.") from error
    if not updated:
        raise HTTPException(status_code=404, detail="Routing request was not found.")
    return body


@api.post("/generate", responses={
    429: {"model": GenerationResponse, "description": "Daily or monthly budget would be exceeded"},
    502: {"model": GenerationResponse, "description": "Generation failed"},
    503: {"model": GenerationResponse, "description": "Provider circuit is temporarily open"},
    504: {"model": GenerationResponse, "description": "Generation timed out"},
})
async def generate(body: GenerationBody, request: Request, response: Response) -> GenerationResponse:
    billing = request.app.state.billing_store
    if body.billing_profile_id is not None:
        await run_in_threadpool(require_profile, billing, body.billing_profile_id)
    plan = await run_in_threadpool(
        _plan, body, request, request.app.state.generation_router, request.app.state.routing_exploration,
    )
    history: RoutingHistoryStore = request.app.state.routing_history_store
    snapshot = plan.model_dump(mode="json")
    if body.billing_profile_id is not None:
        snapshot["billing_profile_id"] = str(body.billing_profile_id)
    try:
        request_id = await run_in_threadpool(
            history.begin, plan.analysis.task_type,
            plan.decision.ranking_level or plan.analysis.complexity_level,
            snapshot,
        )
    except SQLAlchemyError as error:
        raise HTTPException(status_code=503, detail="Routing history is unavailable. Generation did not start.") from error

    executor: ModelExecutor = request.app.state.model_executor
    budget = None
    if body.billing_profile_id is not None:
        budget = RequestBudget(billing, body.billing_profile_id, request_id, plan.decision.required_capabilities)
    execution = await executor.generate(plan.decision, (Message("user", body.prompt),), budget=budget)
    served = next((item for item in plan.decision.candidates if item.model_id == execution.served_model_id), None)
    history_saved = True
    try:
        await run_in_threadpool(
            history.finish, request_id, execution.status,
            jsonable_encoder(execution.attempts, custom_encoder={Decimal: str}),
            jsonable_encoder(execution.error),
            served.model_id if served is not None else None,
            served.provider_model if served is not None else None,
        )
    except SQLAlchemyError:
        # Return any paid response and leave the original history entry pending.
        history_saved = False
        logger.warning("Could not finalize routing history for request %s", request_id)
    if execution.status == "failed":
        status_by_error = {
            ErrorKind.CIRCUIT_OPEN: 503, ErrorKind.TIMEOUT: 504,
            ErrorKind.PROFILE_BUDGET_EXHAUSTED: 429, ErrorKind.BILLING_UNAVAILABLE: 503,
        }
        kind = execution.error.kind if execution.error is not None else None
        response.status_code = status_by_error.get(kind, 502)
    return GenerationResponse(
        request_id=request_id, history_saved=history_saved, routing=plan, execution=execution,
        billing_profile_id=body.billing_profile_id,
    )
