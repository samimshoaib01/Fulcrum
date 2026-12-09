from typing import Annotated, Literal, Self

from fastapi import APIRouter, Request
from pydantic import BaseModel, Field, StringConstraints, model_validator
from sqlalchemy.exc import SQLAlchemyError

from fulcrum.prompt_analysis import AttachmentKind, PromptAnalysis, PromptAnalyzer
from fulcrum.storage.model_performance import MeasuredPerformanceStore

from .router import ModelRouter
from .types import RoutingDecision, RoutingOptions


api = APIRouter(prefix="/routing", tags=["routing"])


class RoutingPreviewRequest(RoutingOptions):
    prompt: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
    input_tokens: Annotated[int, Field(strict=True, ge=0)] | None = None
    attachments: tuple[AttachmentKind, ...] = ()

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


@api.post("/preview")
def preview(body: RoutingPreviewRequest, request: Request) -> RoutingPreview:
    analyzer: PromptAnalyzer = request.app.state.prompt_analyzer
    model_router: ModelRouter = request.app.state.model_router
    store: MeasuredPerformanceStore = request.app.state.performance_store
    analysis = analyzer.analyze(body.prompt, attachments=body.attachments)
    input_tokens = body.input_tokens
    if input_tokens is None:
        # A cheap approximation for previews. Callers can supply token counts for the full input.
        input_tokens = (len(body.prompt.encode("utf-8")) + 3) // 4

    try:
        available = not analysis.needs_clarification and store.is_initialized()
        decision = model_router.route(
            analysis, input_tokens, body, measurements=store.latest if available else None,
        )
    except SQLAlchemyError:
        available = False
        decision = model_router.route(analysis, input_tokens, body)

    return RoutingPreview(
        analysis=analysis,
        decision=decision,
        input_tokens_source="estimate" if body.input_tokens is None else "provided",
        measurements_available=available,
    )
