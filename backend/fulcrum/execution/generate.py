from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from time import monotonic
from typing import Literal

from fulcrum.model_catalog import ModelCatalog, ModelSpec, Provider
from fulcrum.providers.types import (
    ErrorKind,
    GenerationError,
    GenerationRequest,
    GenerationResult,
    LLMProvider,
    Message,
    ProviderError,
    TokenUsage,
)
from fulcrum.routing import RoutingDecision


@dataclass(frozen=True)
class GenerationAttempt:
    model_id: str
    provider: Provider
    status: Literal["completed", "failed", "skipped"]
    elapsed_ms: int
    usage: TokenUsage | None = None
    estimated_cost_usd: Decimal | None = None
    provider_request_id: str | None = None
    error: GenerationError | None = None


@dataclass(frozen=True)
class ExecutionResult:
    status: Literal["completed", "failed", "no_eligible_models", "needs_clarification"]
    served_model_id: str | None = None
    result: GenerationResult | None = None
    attempts: tuple[GenerationAttempt, ...] = ()
    error: GenerationError | None = None
    estimated_total_cost_usd: Decimal | None = None


def _estimated_cost(model: ModelSpec, usage: TokenUsage | None) -> Decimal | None:
    if usage is None or usage.input_tokens is None or usage.output_tokens is None:
        return None
    return model.estimate_token_cost(usage.input_tokens, usage.output_tokens)


def _total_cost(attempts: list[GenerationAttempt]) -> Decimal | None:
    amounts = [attempt.estimated_cost_usd for attempt in attempts if attempt.status != "skipped"]
    if not amounts or any(amount is None for amount in amounts):
        return None
    return sum((amount for amount in amounts if amount is not None), Decimal(0))


class ModelExecutor:
    def __init__(
        self,
        catalog: ModelCatalog,
        providers: Mapping[Provider, LLMProvider],
        *,
        timeout_seconds: float,
        attempt_timeout_seconds: float,
    ) -> None:
        self._catalog = catalog
        self._providers = dict(providers)
        self._timeout = timeout_seconds
        self._attempt_timeout = attempt_timeout_seconds

    def generate(self, decision: RoutingDecision, messages: tuple[Message, ...]) -> ExecutionResult:
        if decision.status != "selected":
            return ExecutionResult(status=decision.status)
        assert decision.selected_model_id is not None

        deadline = monotonic() + self._timeout
        remaining_budget = decision.effective_max_cost_usd
        required = frozenset(decision.required_capabilities)
        estimates = {candidate.model_id: candidate.reserved_cost_usd for candidate in decision.candidates}
        attempts: list[GenerationAttempt] = []
        failure = None

        for model_id in (decision.selected_model_id, *decision.fallback_model_ids):
            model = self._catalog.get(model_id)
            reserved = estimates[model_id]
            if remaining_budget is not None and reserved > remaining_budget:
                failure = ProviderError(ErrorKind.BUDGET_EXHAUSTED).details
                attempts.append(GenerationAttempt(model_id, model.provider, "skipped", 0, error=failure))
                continue

            started = monotonic()
            seconds_left = deadline - started
            if seconds_left <= 0:
                failure = ProviderError(ErrorKind.TIMEOUT).details
                break

            provider = self._providers.get(model.provider)
            if provider is None:
                failure = ProviderError(ErrorKind.MODEL_UNAVAILABLE).details
                attempts.append(GenerationAttempt(model_id, model.provider, "skipped", 0, error=failure))
                continue
            if not required <= provider.capabilities:
                failure = ProviderError(ErrorKind.UNSUPPORTED_CAPABILITY).details
                attempts.append(GenerationAttempt(model_id, model.provider, "skipped", 0, error=failure))
                continue

            try:
                result = provider.generate(GenerationRequest(
                    model.provider_model, messages, decision.max_output_tokens,
                    min(seconds_left, self._attempt_timeout),
                ))
            except ProviderError as error:
                failure = error.details
                cost = _estimated_cost(model, error.usage)
                attempts.append(GenerationAttempt(
                    model_id, model.provider, "failed", round((monotonic() - started) * 1000),
                    error.usage, cost, error.provider_request_id, failure,
                ))
                if remaining_budget is not None:
                    # A timed-out or otherwise failed call may still be billed.
                    remaining_budget -= max(reserved, cost if cost is not None else reserved)
                if not failure.retryable:
                    break
                continue

            attempts.append(GenerationAttempt(
                model_id, model.provider, "completed", round((monotonic() - started) * 1000),
                result.usage, _estimated_cost(model, result.usage), result.provider_request_id,
            ))
            return ExecutionResult(
                "completed", model_id, result, tuple(attempts),
                estimated_total_cost_usd=_total_cost(attempts),
            )

        return ExecutionResult(
            "failed", attempts=tuple(attempts), error=failure, estimated_total_cost_usd=_total_cost(attempts),
        )
