from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from fulcrum.model_catalog import Provider
from fulcrum.model_catalog.catalog import PerformanceValue
from fulcrum.prompt_analysis import Capability, ComplexityLevel

from .learning import ExplorationTrace, QualityBelief
from .rules import RuleTrace


class Preference(StrEnum):
    COST = "cost"
    SPEED = "speed"
    QUALITY = "quality"
    BALANCED = "balanced"


PositiveInt = Annotated[int, Field(strict=True, gt=0)]
QualityFloor = Annotated[float, Field(strict=True, ge=0, le=1)]


class RoutingOptions(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    preference: Preference = Preference.BALANCED
    expected_output_tokens: PositiveInt | None = None
    max_output_tokens: PositiveInt = 512
    max_cost_usd: Annotated[Decimal, Field(ge=0, allow_inf_nan=False)] | None = None
    min_quality: QualityFloor | None = None
    required_capabilities: frozenset[Capability] = frozenset()

    @model_validator(mode="after")
    def check_output_estimate(self) -> Self:
        if self.expected_output_tokens is not None and self.expected_output_tokens > self.max_output_tokens:
            raise ValueError("expected_output_tokens exceeds max_output_tokens")
        return self

    def output_estimate(self) -> int:
        return self.expected_output_tokens or min(self.max_output_tokens, 256)


class RoutingPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    unknown_quality_score: QualityFloor = 0.35
    uncertain_quality_floor: QualityFloor = 0.70


@dataclass(frozen=True)
class Weights:
    cost: float
    speed: float
    quality: float


@dataclass(frozen=True)
class ScoreNormalization:
    cost_pivot_usd: Decimal
    latency_pivots_ms: dict[ComplexityLevel, float]


@dataclass(frozen=True)
class Reason:
    code: str
    message: str
    rule_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class Score:
    affordability: float
    speed: float
    quality: float
    total: float
    p95_latency_ms: PerformanceValue
    expected_quality: PerformanceValue
    preference_boost: float = 0.0
    quality_belief: QualityBelief | None = None


@dataclass(frozen=True)
class CandidateDecision:
    model_id: str
    provider: Provider
    provider_model: str
    expected_cost_usd: Decimal
    reserved_cost_usd: Decimal
    status: Literal["selected", "fallback", "rejected"]
    reasons: tuple[Reason, ...]
    scores: dict[ComplexityLevel, Score]
    rank: int | None = None
    expected_output_tokens: int | None = None
    output_tokens_source: Literal["provided", "measured", "estimate"] = "estimate"


@dataclass(frozen=True)
class RoutingDecision:
    status: Literal["selected", "no_eligible_models", "needs_clarification"]
    selected_model_id: str | None
    fallback_model_ids: tuple[str, ...]
    candidates: tuple[CandidateDecision, ...]
    reasons: tuple[Reason, ...]
    preference: Preference
    weights: Weights
    policy: RoutingPolicy
    required_capabilities: tuple[Capability, ...]
    considered_levels: tuple[ComplexityLevel, ...]
    ranking_level: ComplexityLevel | None
    input_tokens: int
    expected_output_tokens: int
    max_output_tokens: int
    max_cost_usd: Decimal | None
    min_quality: float | None
    effective_max_cost_usd: Decimal | None = None
    rule_trace: tuple[RuleTrace, ...] = ()
    exploration: ExplorationTrace | None = None
    normalization: ScoreNormalization | None = None
