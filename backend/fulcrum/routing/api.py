from typing import Annotated, Literal, Self
from uuid import UUID

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, Field, StringConstraints, ValidationError, model_validator
from sqlalchemy.exc import SQLAlchemyError

from fulcrum.prompt_analysis import AttachmentKind, PromptAnalysis, PromptAnalyzer
from fulcrum.storage.model_performance import MeasuredPerformanceStore
from fulcrum.storage.routing_rules import RoutingRuleStore, UnknownRuleModel

from .router import ModelRouter
from .rules import RoutingRules, SavedRuleSet
from .types import RoutingDecision, RoutingOptions


api = APIRouter(prefix="/routing", tags=["routing"])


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


@api.post("/preview")
def preview(body: RoutingPreviewRequest, request: Request) -> RoutingPreview:
    analyzer: PromptAnalyzer = request.app.state.prompt_analyzer
    model_router: ModelRouter = request.app.state.model_router
    store: MeasuredPerformanceStore = request.app.state.performance_store
    rules = (
        _get_rules(request.app.state.routing_rule_store, body.rule_set_id)
        if body.rule_set_id is not None else None
    )
    analysis = analyzer.analyze(body.prompt, attachments=body.attachments)
    input_tokens = body.input_tokens
    if input_tokens is None:
        # A cheap approximation for previews. Callers can supply token counts for the full input.
        input_tokens = (len(body.prompt.encode("utf-8")) + 3) // 4

    try:
        available = not analysis.needs_clarification and store.is_initialized()
        decision = model_router.route(
            analysis, input_tokens, body, measurements=store.latest if available else None, rules=rules,
        )
    except SQLAlchemyError:
        available = False
        decision = model_router.route(analysis, input_tokens, body, rules=rules)

    return RoutingPreview(
        analysis=analysis,
        decision=decision,
        input_tokens_source="estimate" if body.input_tokens is None else "provided",
        measurements_available=available,
        rule_set_id=body.rule_set_id,
    )
