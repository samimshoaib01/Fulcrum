from dataclasses import dataclass
from decimal import Decimal
from enum import StrEnum
from importlib.resources import files
from pathlib import Path
import tomllib
from typing import Annotated, Literal, Self

from pydantic import (
    BaseModel, ConfigDict, Field, SerializerFunctionWrapHandler, StringConstraints, model_serializer, model_validator,
)

from fulcrum.config import Settings
from fulcrum.prompt_analysis import Capability, ComplexityLevel, TaskType


class Provider(StrEnum):
    OPENAI = "openai"
    ANTHROPIC = "anthropic"
    GEMINI = "gemini"
    GROQ = "groq"
    OPENROUTER = "openrouter"
    DEEPSEEK = "deepseek"
    TOGETHER = "together"
    OLLAMA = "ollama"
    MOCK = "mock"


Score = Annotated[float, Field(strict=True, ge=0, le=1)]
PositiveInt = Annotated[int, Field(strict=True, gt=0)]
Price = Annotated[Decimal, Field(ge=0, allow_inf_nan=False)]
ModelName = Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^\S+$")]


class EvaluatedQualityEstimate(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    value: Score
    evaluation: ModelName
    sample_count: PositiveInt


class TaskQuality(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    default: Score | EvaluatedQualityEstimate | None = None
    easy: Score | EvaluatedQualityEstimate | None = None
    medium: Score | EvaluatedQualityEstimate | None = None
    hard: Score | EvaluatedQualityEstimate | None = None

    def for_level(self, complexity: ComplexityLevel) -> float | EvaluatedQualityEstimate | None:
        override = getattr(self, complexity.value)
        return self.default if override is None else override


class ModelSpec(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    provider: Provider
    provider_model: ModelName
    enabled: Annotated[bool, Field(strict=True)] = True
    capabilities: frozenset[Capability] = frozenset()
    context_window_tokens: PositiveInt
    max_output_tokens: PositiveInt
    input_usd_per_million_tokens: Price
    output_usd_per_million_tokens: Price
    estimated_p95_latency_ms: PositiveInt
    quality: dict[TaskType, TaskQuality] = Field(default_factory=dict)

    @model_validator(mode="after")
    def check_catalog_limits(self) -> Self:
        if self.max_output_tokens > self.context_window_tokens:
            raise ValueError("max_output_tokens exceeds context_window_tokens")
        if self.provider == Provider.OPENROUTER and (
            not self.provider_model.endswith(":free")
            or self.input_usd_per_million_tokens != 0
            or self.output_usd_per_million_tokens != 0
        ):
            raise ValueError("OpenRouter entries must use a :free model ID and zero text token rates")
        return self

    def quality_estimate(
        self, task: TaskType, complexity: ComplexityLevel,
    ) -> float | EvaluatedQualityEstimate | None:
        scores = self.quality.get(task)
        return scores.for_level(complexity) if scores is not None else None

    def estimated_quality(self, task: TaskType, complexity: ComplexityLevel) -> float | None:
        estimate = self.quality_estimate(task, complexity)
        return estimate.value if isinstance(estimate, EvaluatedQualityEstimate) else estimate

    def fits(self, input_tokens: int, output_tokens: int) -> bool:
        if input_tokens < 0 or output_tokens <= 0:
            raise ValueError("input_tokens must be nonnegative and output_tokens must be positive")
        return (
            output_tokens <= self.max_output_tokens
            and input_tokens + output_tokens <= self.context_window_tokens
        )

    def estimate_token_cost(self, input_tokens: int, output_tokens: int) -> Decimal:
        """Estimate USD using the configured input and output token rates."""
        if input_tokens < 0 or output_tokens < 0:
            raise ValueError("Token counts must be nonnegative")
        return (
            self.input_usd_per_million_tokens * input_tokens
            + self.output_usd_per_million_tokens * output_tokens
        ) / Decimal(1_000_000)


@dataclass(frozen=True)
class MeasuredValue:
    value: float
    sample_count: int


@dataclass(frozen=True)
class ModelMeasurements:
    p95_latency_ms: MeasuredValue | None = None
    quality: MeasuredValue | None = None
    median_output_tokens: MeasuredValue | None = None


@dataclass(frozen=True)
class PerformanceValue:
    value: float | None
    source: Literal["estimate", "measured", "unknown"]
    sample_count: int = 0
    evaluation: str | None = None

    @model_serializer(mode="wrap")
    def serialize(self, handler: SerializerFunctionWrapHandler):
        result = handler(self)
        if self.evaluation is None:
            result.pop("evaluation", None)
        return result


@dataclass(frozen=True)
class ModelPerformance:
    p95_latency_ms: PerformanceValue
    quality: PerformanceValue


MIN_LATENCY_SAMPLES = 20
MIN_OUTPUT_TOKEN_SAMPLES = 20


def _performance_value(
    estimate: float | EvaluatedQualityEstimate | None,
    measured: MeasuredValue | None,
    minimum_samples: int,
) -> PerformanceValue:
    if measured is not None and measured.sample_count >= minimum_samples:
        return PerformanceValue(measured.value, "measured", measured.sample_count)
    if isinstance(estimate, EvaluatedQualityEstimate):
        return PerformanceValue(estimate.value, "estimate", estimate.sample_count, estimate.evaluation)
    return PerformanceValue(estimate, "estimate" if estimate is not None else "unknown")


class ModelCatalog(BaseModel):
    model_config = ConfigDict(extra="forbid")

    models: Annotated[dict[str, ModelSpec], Field(min_length=1)]

    @model_validator(mode="after")
    def check_model_ids(self) -> Self:
        for model_id, model in self.models.items():
            prefix, _, name = model_id.partition(":")
            if prefix != model.provider.value or not name or any(char.isspace() for char in name):
                raise ValueError(f"models.{model_id} must use an ID of the form {model.provider.value}:name")
        return self

    def get(self, model_id: str) -> ModelSpec:
        return self.models[model_id]

    def enabled_models(self) -> dict[str, ModelSpec]:
        return {model_id: model for model_id, model in self.models.items() if model.enabled}

    def performance_for(
        self,
        model_id: str,
        task: TaskType,
        complexity: ComplexityLevel,
        *,
        measurements: ModelMeasurements | None = None,
        min_latency_samples: int = MIN_LATENCY_SAMPLES,
        min_quality_samples: int = 5,
    ) -> ModelPerformance:
        if min_latency_samples <= 0 or min_quality_samples <= 0:
            raise ValueError("Minimum sample counts must be positive")
        model = self.get(model_id)
        observed = measurements if measurements is not None else ModelMeasurements()
        return ModelPerformance(
            p95_latency_ms=_performance_value(
                model.estimated_p95_latency_ms, observed.p95_latency_ms, min_latency_samples
            ),
            quality=_performance_value(
                model.quality_estimate(task, complexity), observed.quality, min_quality_samples
            ),
        )


class CatalogError(ValueError):
    """An unreadable or invalid model catalog."""


def load_model_catalog(
    path: str | Path | None = None, *, settings: Settings | None = None
) -> ModelCatalog:
    """Load an explicit file, the configured override, or the bundled catalog."""
    override = Path(path) if path is not None else None
    free_tier_providers: set[Provider] = set()
    if override is None:
        config = settings if settings is not None else Settings()
        override = config.model_catalog_path
        if override is None:
            free_tier_providers = {
                provider for provider, enabled in (
                    (Provider.GEMINI, config.gemini_free_tier),
                    (Provider.GROQ, config.groq_free_tier),
                    (Provider.OPENROUTER, config.openrouter_free_tier),
                ) if enabled
            }
    source = override if override is not None else files(__package__).joinpath("models.toml")
    try:
        with source.open("rb") as stream:
            catalog = ModelCatalog.model_validate(tomllib.load(stream, parse_float=Decimal))
    except (OSError, ValueError) as error:
        raise CatalogError(f"Invalid model catalog {source}: {error}") from error

    for model_id, model in catalog.models.items():
        if model.provider in free_tier_providers:
            catalog.models[model_id] = model.model_copy(update={
                "enabled": True,
                "input_usd_per_million_tokens": Decimal(0),
                "output_usd_per_million_tokens": Decimal(0),
            })
    return catalog
