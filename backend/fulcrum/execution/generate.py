from __future__ import annotations

import logging
from contextlib import nullcontext
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from random import uniform
from time import monotonic
from typing import TYPE_CHECKING, Literal

import anyio
from opentelemetry.trace import StatusCode

from fulcrum.model_catalog import ModelCatalog, ModelSpec, Provider
from fulcrum.observability import Observability
from fulcrum.prompt_analysis import Capability
from fulcrum.providers.types import (
    ErrorKind,
    GenerationError,
    GenerationRequest,
    GenerationResult,
    LLMProvider,
    Message,
    ProviderError,
    SamplingOptions,
    TextSink,
    TokenUsage,
    estimate_text_tokens,
)
from fulcrum.routing import RoutingDecision

from .budget import AttemptBudget, BudgetLimit, BudgetUnavailable
from .health import PROVIDER_FAILURES, AttemptPermit, ProviderCircuitBreaker, ProviderHealth, ProviderHealthUnavailable
from .shared_health import RedisProviderCircuitBreaker
from .limits import AttemptTokenQuota, ProviderCapacityExceeded, RateLimitExceeded, RateLimiterUnavailable

if TYPE_CHECKING:
    from .provider_limits import ProviderLimits


logger = logging.getLogger(__name__)

StreamSink = Callable[[str, str], Awaitable[None]]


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
    attempt_number: int = 1
    backoff_seconds: float = 0.0
    budget_limits: tuple[BudgetLimit, ...] = ()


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


def _actual_tokens(usage: TokenUsage | None) -> int | None:
    if usage is None:
        return None
    if usage.total_tokens is not None:
        return usage.total_tokens
    if usage.input_tokens is not None and usage.output_tokens is not None:
        return usage.input_tokens + usage.output_tokens
    return None


async def _settle_tokens(
    quota: AttemptTokenQuota | None, reservation: str | None, estimate: int, usage: TokenUsage | None,
) -> None:
    if quota is not None and reservation is not None:
        actual = _actual_tokens(usage)
        await quota.settle(reservation, estimate, estimate if actual is None else actual)


def _total_cost(attempts: list[GenerationAttempt]) -> Decimal | None:
    amounts = [attempt.estimated_cost_usd for attempt in attempts if attempt.status != "skipped"]
    if not amounts or any(amount is None for amount in amounts):
        return None
    return sum((amount for amount in amounts if amount is not None), Decimal(0))


@dataclass(frozen=True)
class RetryPolicy:
    max_retries: int = 1
    initial_backoff_seconds: float = 0.25
    max_backoff_seconds: float = 2.0

    def delay(self, attempt_number: int, error: GenerationError) -> float:
        cap = min(self.max_backoff_seconds, self.initial_backoff_seconds * 2 ** (attempt_number - 1))
        return max(uniform(cap / 2, cap), error.retry_after_seconds or 0)


def _failed(attempts: list[GenerationAttempt], error: GenerationError | None) -> ExecutionResult:
    return ExecutionResult(
        "failed", attempts=tuple(attempts), error=error, estimated_total_cost_usd=_total_cost(attempts),
    )


class ModelExecutor:
    def __init__(
        self,
        catalog: ModelCatalog,
        providers: Mapping[Provider, LLMProvider],
        *,
        timeout_seconds: float,
        attempt_timeout_seconds: float,
        retry_policy: RetryPolicy | None = None,
        circuit_breaker: ProviderCircuitBreaker | RedisProviderCircuitBreaker | None = None,
        telemetry: Observability | None = None,
        provider_limits: ProviderLimits | None = None,
    ) -> None:
        self._catalog = catalog
        self._telemetry = telemetry
        self._provider_limits = provider_limits
        self._providers = dict(providers)
        self._timeout = timeout_seconds
        self._attempt_timeout = attempt_timeout_seconds
        self._retry = retry_policy if retry_policy is not None else RetryPolicy()
        self._circuits = (
            circuit_breaker if circuit_breaker is not None else ProviderCircuitBreaker(self._providers.keys())
        )

    def provider_health(self) -> tuple[ProviderHealth, ...]:
        return self._circuits.snapshot()

    async def generate(
        self, decision: RoutingDecision, messages: tuple[Message, ...], *,
        budget: AttemptBudget | None = None, token_quota: AttemptTokenQuota | None = None,
        sampling: SamplingOptions = SamplingOptions(), on_text: StreamSink | None = None,
        deadline: float | None = None,
    ) -> ExecutionResult:
        if decision.status != "selected":
            return ExecutionResult(status=decision.status)
        assert decision.selected_model_id is not None

        deadline = monotonic() + self._timeout if deadline is None else deadline
        remaining_budget = decision.effective_max_cost_usd
        required = frozenset(decision.required_capabilities)
        estimates = {candidate.model_id: candidate.reserved_cost_usd for candidate in decision.candidates}
        billing_inputs = max(decision.input_tokens, sum(estimate_text_tokens(message.content) for message in messages))
        token_estimate = billing_inputs + decision.max_output_tokens
        attempts: list[GenerationAttempt] = []
        failed_providers: set[Provider] = set()
        failure = None
        exposed_text = False

        for model_id in (decision.selected_model_id, *decision.fallback_model_ids):
            model = self._catalog.get(model_id)
            reserved = estimates[model_id]
            provider = self._providers.get(model.provider)
            skip = self._skip_reason(model, provider, required, failed_providers, remaining_budget, reserved)
            if skip is not None:
                attempted = GenerationAttempt(model_id, model.provider, "skipped", 0, error=skip)
                attempts.append(attempted)
                self._record_attempt(attempted)
                if failure is None or skip.kind == ErrorKind.BUDGET_EXHAUSTED:
                    failure = skip
                continue
            assert provider is not None

            backoff = 0.0
            for number in range(1, self._retry.max_retries + 2):
                seconds_left = deadline - monotonic()
                if seconds_left <= 0:
                    return _failed(attempts, ProviderError(ErrorKind.TIMEOUT).details)

                request = GenerationRequest(
                    model.provider_model, messages, decision.max_output_tokens,
                    min(seconds_left, self._attempt_timeout), sampling,
                )
                billing_estimate = model.estimate_token_cost(billing_inputs, request.max_output_tokens) if budget else reserved
                async def emit(text: str) -> None:
                    nonlocal exposed_text
                    if text and on_text is not None:
                        exposed_text = True
                        await on_text(model_id, text)

                attempt_span = (
                    self._telemetry.span("fulcrum.provider.attempt") if self._telemetry is not None else nullcontext()
                )
                with attempt_span as span:
                    attempted, result = await self._attempt(
                        model_id, model, provider, request, number, backoff,
                        budget=budget, estimate=billing_estimate, deadline=deadline,
                        token_quota=token_quota, token_estimate=token_estimate, emit=emit if on_text is not None else None,
                    )
                    if span is not None:
                        span.set_attributes({"fulcrum.provider": model.provider.value, "fulcrum.attempt.outcome": attempted.status})
                        if attempted.error is not None:
                            span.set_attribute("error.type", attempted.error.kind.value)
                        if attempted.status == "failed":
                            span.set_status(StatusCode.ERROR)
                self._record_attempt(attempted)
                attempts.append(attempted)
                if result is not None:
                    return ExecutionResult(
                        "completed", model_id, result, tuple(attempts),
                        estimated_total_cost_usd=_total_cost(attempts),
                    )

                failure = attempted.error
                assert failure is not None
                if exposed_text or failure.kind in {
                    ErrorKind.BILLING_UNAVAILABLE, ErrorKind.TOKEN_LIMIT_EXCEEDED, ErrorKind.RATE_LIMITER_UNAVAILABLE,
                    ErrorKind.PROVIDER_HEALTH_UNAVAILABLE,
                }:
                    return _failed(attempts, failure)
                if attempted.status == "skipped":
                    break
                if remaining_budget is not None:
                    cost = attempted.estimated_cost_usd
                    # A failed attempt may still have been billed.
                    remaining_budget -= max(reserved, cost if cost is not None else reserved)
                if not failure.retryable:
                    return _failed(attempts, failure)
                if failure.kind not in PROVIDER_FAILURES:
                    break

                if (
                    number > self._retry.max_retries
                    or (remaining_budget is not None and reserved > remaining_budget)
                    or await self._open_or_unavailable(model.provider)
                ):
                    failed_providers.add(model.provider)
                    break

                backoff = self._retry.delay(number, failure)
                seconds_left = deadline - monotonic()
                if backoff >= seconds_left:
                    failed_providers.add(model.provider)
                    break
                if backoff:
                    with anyio.move_on_after(seconds_left) as backoff_scope:
                        await anyio.sleep(backoff)
                    if backoff_scope.cancel_called:
                        return _failed(attempts, ProviderError(ErrorKind.TIMEOUT).details)

        return _failed(attempts, failure)

    @staticmethod
    def _skip_reason(
        model: ModelSpec,
        provider: LLMProvider | None,
        required: frozenset[Capability],
        failed_providers: set[Provider],
        remaining_budget: Decimal | None,
        reserved: Decimal,
    ) -> GenerationError | None:
        if remaining_budget is not None and reserved > remaining_budget:
            return ProviderError(ErrorKind.BUDGET_EXHAUSTED).details
        if model.provider in failed_providers:
            return ProviderError(ErrorKind.PROVIDER_FAILED_IN_REQUEST).details
        if provider is None:
            return ProviderError(ErrorKind.MODEL_UNAVAILABLE).details
        if not required <= provider.capabilities:
            return ProviderError(ErrorKind.UNSUPPORTED_CAPABILITY).details
        return None

    async def _attempt(
        self,
        model_id: str,
        model: ModelSpec,
        provider: LLMProvider,
        request: GenerationRequest,
        number: int,
        backoff: float,
        *,
        budget: AttemptBudget | None,
        estimate: Decimal,
        deadline: float,
        token_quota: AttemptTokenQuota | None,
        token_estimate: int,
        emit: TextSink | None,
    ) -> tuple[GenerationAttempt, GenerationResult | None]:
        try:
            permit, retry_after = await self._circuit_call(self._circuits.acquire, model.provider)
        except ProviderHealthUnavailable:
            return GenerationAttempt(
                model_id, model.provider, "skipped", 0,
                error=ProviderError(ErrorKind.PROVIDER_HEALTH_UNAVAILABLE).details,
                attempt_number=number, backoff_seconds=backoff,
            ), None
        if permit is None:
            failure = ProviderError(ErrorKind.CIRCUIT_OPEN, retry_after_seconds=retry_after).details
            return GenerationAttempt(
                model_id, model.provider, "skipped", 0,
                error=failure, attempt_number=number, backoff_seconds=backoff,
            ), None

        reservation_id = None
        token_window = None
        provider_permit = None
        provider_actual = None
        dispatched = False
        try:
            if budget is not None:
                try:
                    with anyio.CancelScope(shield=True):
                        reservation = await budget.reserve(model_id, estimate)
                except BudgetUnavailable:
                    await self._abandon(permit)
                    return GenerationAttempt(
                        model_id, model.provider, "skipped", 0,
                        error=ProviderError(ErrorKind.BILLING_UNAVAILABLE).details,
                        attempt_number=number, backoff_seconds=backoff,
                    ), None
                reservation_id = reservation.id
                if reservation_id is None:
                    await self._abandon(permit)
                    return GenerationAttempt(
                        model_id, model.provider, "skipped", 0,
                        error=ProviderError(ErrorKind.PROFILE_BUDGET_EXHAUSTED).details,
                        attempt_number=number, backoff_seconds=backoff, budget_limits=reservation.blocked_by,
                    ), None
            if token_quota is not None:
                try:
                    with anyio.CancelScope(shield=True):
                        token_window = await token_quota.reserve(token_estimate)
                except (RateLimitExceeded, RateLimiterUnavailable) as error:
                    await self._abandon(permit)
                    if budget is not None and reservation_id is not None:
                        await budget.settle(reservation_id, Decimal(0), None, "skipped")
                    failure = (
                        ProviderError(ErrorKind.TOKEN_LIMIT_EXCEEDED, retry_after_seconds=error.retry_after)
                        if isinstance(error, RateLimitExceeded) else ProviderError(ErrorKind.RATE_LIMITER_UNAVAILABLE)
                    )
                    return GenerationAttempt(
                        model_id, model.provider, "skipped", 0,
                        error=failure.details, attempt_number=number, backoff_seconds=backoff,
                    ), None
            if self._provider_limits is not None:
                try:
                    with anyio.CancelScope(shield=True):
                        provider_permit = await self._provider_limits.acquire(model.provider.value, model_id, token_estimate)
                except (ProviderCapacityExceeded, RateLimitExceeded, RateLimiterUnavailable) as error:
                    await self._abandon(permit)
                    if budget is not None and reservation_id is not None:
                        await budget.settle(reservation_id, Decimal(0), None, "skipped")
                    if token_quota is not None and token_window is not None:
                        await token_quota.settle(token_window, token_estimate, 0)
                    if isinstance(error, ProviderCapacityExceeded):
                        kind = ErrorKind.PROVIDER_CAPACITY_EXCEEDED
                    elif isinstance(error, RateLimitExceeded):
                        kind = ErrorKind.PROVIDER_QUOTA_EXCEEDED
                    else:
                        kind = ErrorKind.PROVIDER_LIMITER_UNAVAILABLE
                    return GenerationAttempt(
                        model_id, model.provider, "skipped", 0,
                        error=ProviderError(kind, retry_after_seconds=getattr(error, "retry_after", None)).details,
                        attempt_number=number, backoff_seconds=backoff,
                    ), None
            started = monotonic()
            seconds_left = deadline - started
            if seconds_left <= 0:
                if budget is not None and reservation_id is not None:
                    await budget.settle(reservation_id, Decimal(0), None, "skipped")
                if token_quota is not None and token_window is not None:
                    await token_quota.settle(token_window, token_estimate, 0)
                await self._abandon(permit)
                return GenerationAttempt(
                    model_id, model.provider, "skipped", 0,
                    error=ProviderError(ErrorKind.TIMEOUT).details,
                    attempt_number=number, backoff_seconds=backoff,
                ), None
            try:
                with anyio.fail_after(min(request.timeout_seconds, seconds_left)):
                    await anyio.lowlevel.checkpoint_if_cancelled()
                    dispatched = True
                    stream = getattr(provider, "stream", None)
                    if emit is not None and stream is not None:
                        result = await stream(request, emit)
                    else:
                        result = await provider.generate(request)
            except TimeoutError as error:
                raise ProviderError(ErrorKind.TIMEOUT) from error
            provider_actual = _actual_tokens(result.usage)
        except ProviderError as error:
            provider_actual = _actual_tokens(error.usage)
            elapsed_ms = round((monotonic() - started) * 1000)
            cost = _estimated_cost(model, error.usage)
            with anyio.CancelScope(shield=True):
                await self._complete(permit, error.details)
                await _settle_tokens(token_quota, token_window, token_estimate, error.usage)
                if budget is not None and reservation_id is not None:
                    amount = Decimal(0) if cost is None and estimate == 0 else cost
                    await budget.settle(reservation_id, amount, error.usage, "failed")
            return GenerationAttempt(
                model_id, model.provider, "failed", elapsed_ms,
                error.usage, cost, error.provider_request_id,
                error.details, number, backoff,
            ), None
        except BaseException:
            await self._abandon(permit)
            if token_quota is not None and token_window is not None:
                await token_quota.settle(token_window, token_estimate, token_estimate if dispatched else 0)
            if budget is not None and reservation_id is not None:
                await budget.settle(
                    reservation_id, estimate if dispatched else Decimal(0), None, "failed" if dispatched else "skipped",
                )
            raise
        finally:
            if provider_permit is not None and self._provider_limits is not None:
                await self._provider_limits.finish(provider_permit, token_estimate, provider_actual, dispatched=dispatched)

        elapsed_ms = round((monotonic() - started) * 1000)
        cost = _estimated_cost(model, result.usage)
        with anyio.CancelScope(shield=True):
            await self._complete(permit, None)
            await _settle_tokens(token_quota, token_window, token_estimate, result.usage)
            if budget is not None and reservation_id is not None:
                amount = Decimal(0) if cost is None and estimate == 0 else cost
                await budget.settle(reservation_id, amount, result.usage, "completed")
        return GenerationAttempt(
            model_id, model.provider, "completed", elapsed_ms,
            result.usage, cost, result.provider_request_id,
            attempt_number=number, backoff_seconds=backoff,
        ), result


    async def _circuit_call(self, operation, *args):
        if isinstance(self._circuits, RedisProviderCircuitBreaker):
            return await anyio.to_thread.run_sync(operation, *args)
        return operation(*args)

    async def _open_or_unavailable(self, provider: Provider) -> bool:
        try:
            health = await self._circuit_call(self._circuits.health, provider)
        except ProviderHealthUnavailable:
            return True
        return health.circuit == "open"

    async def _complete(self, permit: AttemptPermit, error: GenerationError | None) -> None:
        try:
            await self._circuit_call(self._circuits.complete, permit, error)
        except ProviderHealthUnavailable:
            logger.warning("Could not record provider health for %s.", permit.provider)

    async def _abandon(self, permit: AttemptPermit) -> None:
        if not permit.probe:
            return
        with anyio.CancelScope(shield=True):
            try:
                await self._circuit_call(self._circuits.abandon, permit)
            except ProviderHealthUnavailable:
                logger.warning("Could not release the recovery probe for %s.", permit.provider)


    def _record_attempt(self, attempt: GenerationAttempt) -> None:
        if self._telemetry is None:
            return
        telemetry = self._telemetry
        provider, outcome = attempt.provider.value, attempt.status
        telemetry.provider_attempts.labels(provider, outcome, attempt.error.kind.value if attempt.error else "none").inc()
        if outcome != "skipped":
            telemetry.provider_duration.labels(provider, outcome).observe(attempt.elapsed_ms / 1000)
        if attempt.usage is not None:
            for direction, count in (("input", attempt.usage.input_tokens), ("output", attempt.usage.output_tokens)):
                if count is not None:
                    telemetry.provider_tokens.labels(provider, direction).inc(count)
