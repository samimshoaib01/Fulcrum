from dataclasses import replace
from decimal import Decimal

import anyio
import pytest

from fulcrum.execution import ModelExecutor, ProviderCircuitBreaker, RetryPolicy
from fulcrum.model_catalog import ModelCatalog, Provider
from fulcrum.prompt_analysis import Capability, HeuristicPromptAnalyzer
from fulcrum.providers.types import ErrorKind, GenerationResult, Message, ProviderError, TokenUsage
from fulcrum.routing import ModelRouter, Preference, RoutingOptions, RoutingRules


pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


_MESSAGES = (Message("user", "What is Python?"),)


def _model(provider, wire_id, output_price, quality):
    return {
        "provider": provider,
        "provider_model": wire_id,
        "context_window_tokens": 4096,
        "max_output_tokens": 1024,
        "input_usd_per_million_tokens": "1",
        "output_usd_per_million_tokens": output_price,
        "estimated_p95_latency_ms": 100,
        "quality": {"factual": {"default": quality}},
    }


@pytest.fixture
def catalog():
    return ModelCatalog.model_validate({"models": {
        "groq:first": _model("groq", "first-wire-model", "2", 0.99),
        "mock:second": _model("mock", "second-wire-model", "1", 0.60),
    }})


def _decision(catalog, cap=None, rules=None):
    analysis = HeuristicPromptAnalyzer().analyze(_MESSAGES[0].content)
    return ModelRouter(catalog, (Provider.GROQ, Provider.MOCK)).route(
        analysis,
        100,
        RoutingOptions(preference=Preference.QUALITY, max_cost_usd=cap, max_output_tokens=100),
        rules=rules,
    )


class FakeProvider:
    capabilities = frozenset()

    def __init__(self, outcome):
        self.outcome = outcome
        self.requests = []

    async def generate(self, request):
        self.requests.append(request)
        if isinstance(self.outcome, ProviderError):
            raise self.outcome
        return self.outcome


def _executor(catalog, first, second):
    return ModelExecutor(
        catalog, {Provider.GROQ: first, Provider.MOCK: second},
        timeout_seconds=10, attempt_timeout_seconds=2, retry_policy=RetryPolicy(max_retries=0),
    )


async def test_executor_dispatches_exact_model_ids_and_tracks_each_attempt(catalog):
    first = FakeProvider(ProviderError(ErrorKind.UNAVAILABLE, usage=TokenUsage(10, 0, 10)))
    second = FakeProvider(GenerationResult("An answer.", "stop", TokenUsage(12, 8, 20), "second-id"))

    result = await _executor(catalog, first, second).generate(_decision(catalog), _MESSAGES)

    assert result.status == "completed"
    assert result.served_model_id == "mock:second"
    assert first.requests[0].model == "first-wire-model"
    assert second.requests[0].model == "second-wire-model"
    assert first.requests[0].messages == second.requests[0].messages == _MESSAGES
    assert first.requests[0].max_output_tokens == 100
    assert 0 < first.requests[0].timeout_seconds <= 2
    assert [attempt.status for attempt in result.attempts] == ["failed", "completed"]
    assert result.attempts[0].error.kind == ErrorKind.UNAVAILABLE
    assert result.attempts[0].usage == TokenUsage(10, 0, 10)
    assert result.attempts[1].provider_request_id == "second-id"
    assert result.estimated_total_cost_usd == Decimal("0.000030")


async def test_failed_call_without_reported_usage_keeps_total_cost_unknown(catalog):
    first = FakeProvider(ProviderError(ErrorKind.TIMEOUT))
    second = FakeProvider(GenerationResult("An answer.", "stop", TokenUsage(12, 8, 20)))

    result = await _executor(catalog, first, second).generate(_decision(catalog), _MESSAGES)

    assert result.attempts[0].usage is None
    assert result.attempts[0].estimated_cost_usd is None
    assert result.attempts[1].estimated_cost_usd == Decimal("0.000020")
    assert result.estimated_total_cost_usd is None


async def test_fallback_respects_the_budget_reserved_for_failed_calls(catalog):
    first = FakeProvider(ProviderError(ErrorKind.TIMEOUT))
    second = FakeProvider(GenerationResult("An answer.", "stop"))

    result = await _executor(catalog, first, second).generate(_decision(catalog, "0.0004"), _MESSAGES)

    assert result.status == "failed"
    assert result.error.kind == ErrorKind.BUDGET_EXHAUSTED
    assert [attempt.status for attempt in result.attempts] == ["failed", "skipped"]
    assert not second.requests


@pytest.mark.parametrize("kind", [ErrorKind.INVALID_REQUEST, ErrorKind.AUTHENTICATION, ErrorKind.CONTENT_FILTERED])
async def test_terminal_provider_errors_stop_fallback(catalog, kind):
    first = FakeProvider(ProviderError(kind))
    second = FakeProvider(GenerationResult("An answer.", "stop"))

    result = await _executor(catalog, first, second).generate(_decision(catalog), _MESSAGES)

    assert result.status == "failed"
    assert result.error.kind == kind
    assert not second.requests


async def test_forced_model_failure_never_falls_back(catalog):
    rules = RoutingRules.model_validate({
        "rules": [{"id": "force-first", "action": {"type": "force_model", "model_id": "groq:first"}}],
    })
    first = FakeProvider(ProviderError(ErrorKind.RATE_LIMITED))
    second = FakeProvider(GenerationResult("An answer.", "stop"))

    result = await _executor(catalog, first, second).generate(_decision(catalog, rules=rules), _MESSAGES)

    assert result.status == "failed"
    assert result.error.kind == ErrorKind.RATE_LIMITED
    assert not second.requests


async def test_expired_generation_deadline_stops_the_next_attempt(catalog, monkeypatch):
    first = FakeProvider(ProviderError(ErrorKind.UNAVAILABLE))
    second = FakeProvider(GenerationResult("An answer.", "stop"))
    readings = iter((0, 0, 0, 10.1, 10.1))
    monkeypatch.setattr("fulcrum.execution.generate.monotonic", lambda: next(readings))

    result = await _executor(catalog, first, second).generate(_decision(catalog), _MESSAGES)

    assert result.error.kind == ErrorKind.TIMEOUT
    assert first.requests[0].timeout_seconds == 2
    assert not second.requests


async def test_executor_skips_a_provider_without_a_required_capability(catalog):
    first = FakeProvider(GenerationResult("Unused.", "stop"))
    second = FakeProvider(GenerationResult("An answer.", "stop"))
    second.capabilities = frozenset({Capability.VISION})
    decision = replace(_decision(catalog), required_capabilities=(Capability.VISION,))

    result = await _executor(catalog, first, second).generate(decision, _MESSAGES)

    assert not first.requests
    assert result.attempts[0].error.kind == ErrorKind.UNSUPPORTED_CAPABILITY
    assert result.served_model_id == "mock:second"


class SequenceProvider(FakeProvider):
    def __init__(self, *outcomes):
        super().__init__(iter(outcomes))

    async def generate(self, request):
        self.requests.append(request)
        outcome = next(self.outcome)
        if isinstance(outcome, ProviderError):
            raise outcome
        return outcome


def _resilient_executor(catalog, first, second, *, retries=1, breaker=None, timeout=10):
    return ModelExecutor(
        catalog, {Provider.GROQ: first, Provider.MOCK: second},
        timeout_seconds=timeout, attempt_timeout_seconds=2,
        retry_policy=RetryPolicy(retries, 0, 0), circuit_breaker=breaker,
    )


async def test_retry_uses_exponential_backoff_and_preserves_attempt_usage(catalog, monkeypatch):
    first = SequenceProvider(
        ProviderError(ErrorKind.UNAVAILABLE, usage=TokenUsage(10, 0, 10)),
        ProviderError(ErrorKind.RATE_LIMITED, retry_after_seconds=0.7, usage=TokenUsage(0, 0, 0)),
        GenerationResult("An answer.", "stop", TokenUsage(12, 8, 20)),
    )
    second = SequenceProvider()
    waits = []

    async def sleep(delay):
        waits.append(delay)

    monkeypatch.setattr("fulcrum.execution.generate.uniform", lambda _, upper: upper)
    monkeypatch.setattr("fulcrum.execution.generate.anyio.sleep", sleep)
    executor = ModelExecutor(
        catalog, {Provider.GROQ: first, Provider.MOCK: second},
        timeout_seconds=10, attempt_timeout_seconds=2, retry_policy=RetryPolicy(2, 0.2, 0.3),
    )
    result = await executor.generate(_decision(catalog), _MESSAGES)

    assert result.served_model_id == "groq:first"
    assert [attempt.attempt_number for attempt in result.attempts] == [1, 2, 3]
    assert waits == pytest.approx([0.2, 0.7])
    assert [attempt.backoff_seconds for attempt in result.attempts] == pytest.approx([0, 0.2, 0.7])
    assert result.estimated_total_cost_usd == Decimal("0.000038")
    assert not second.requests


async def test_budget_can_skip_retry_and_still_allow_a_cheaper_fallback(catalog):
    first = SequenceProvider(ProviderError(ErrorKind.TIMEOUT))
    second = SequenceProvider(GenerationResult("An answer.", "stop"))
    executor = _resilient_executor(catalog, first, second)

    result = await executor.generate(_decision(catalog, "0.0005"), _MESSAGES)

    assert result.status == "completed"
    assert [attempt.model_id for attempt in result.attempts] == ["groq:first", "mock:second"]
    assert len(first.requests) == 1
    assert len(second.requests) == 1


async def test_retry_after_longer_than_deadline_falls_back_without_sleep(catalog, monkeypatch):
    first = SequenceProvider(ProviderError(ErrorKind.RATE_LIMITED, retry_after_seconds=60))
    second = SequenceProvider(GenerationResult("An answer.", "stop"))

    async def unexpected_sleep(_):
        pytest.fail("A delay beyond the deadline must not be scheduled")

    monkeypatch.setattr("fulcrum.execution.generate.anyio.sleep", unexpected_sleep)
    result = await _resilient_executor(catalog, first, second).generate(_decision(catalog), _MESSAGES)

    assert result.served_model_id == "mock:second"
    assert len(first.requests) == 1
    assert result.attempts[0].error.retry_after_seconds == 60


async def test_awaited_generation_is_cancelled_when_global_deadline_expires(catalog):
    class HangingProvider:
        capabilities = frozenset()
        cancelled = False

        async def generate(self, _):
            try:
                await anyio.sleep_forever()
            finally:
                self.cancelled = True

    first = HangingProvider()
    second = SequenceProvider()
    started = anyio.current_time()
    result = await _resilient_executor(catalog, first, second, timeout=0.03).generate(
        _decision(catalog), _MESSAGES,
    )

    assert result.error.kind == ErrorKind.TIMEOUT
    assert first.cancelled
    assert not second.requests
    assert anyio.current_time() - started < 0.5


async def test_exhausted_provider_is_skipped_for_other_models_on_the_same_request(catalog):
    models = {model_id: model.model_dump() for model_id, model in catalog.models.items()}
    models["groq:another"] = _model("groq", "same-provider", "2", 0.90)
    catalog = ModelCatalog.model_validate({"models": models})
    first = SequenceProvider(ProviderError(ErrorKind.UNAVAILABLE), ProviderError(ErrorKind.UNAVAILABLE))
    second = SequenceProvider(GenerationResult("An answer.", "stop"))

    result = await _resilient_executor(catalog, first, second).generate(_decision(catalog), _MESSAGES)

    assert result.served_model_id == "mock:second"
    assert [request.model for request in first.requests] == ["first-wire-model", "first-wire-model"]
    assert result.attempts[2].model_id == "groq:another"
    assert result.attempts[2].error.kind == ErrorKind.PROVIDER_FAILED_IN_REQUEST


async def test_open_circuit_falls_back_until_a_half_open_probe_succeeds(catalog):
    now = 0.0
    breaker = ProviderCircuitBreaker(
        (Provider.GROQ, Provider.MOCK), failure_threshold=2, cooldown_seconds=5, clock=lambda: now,
    )
    answer = GenerationResult("An answer.", "stop")
    first = SequenceProvider(ProviderError(ErrorKind.UNAVAILABLE), ProviderError(ErrorKind.UNAVAILABLE), answer)
    second = SequenceProvider(answer, answer)
    executor = _resilient_executor(catalog, first, second, breaker=breaker)
    decision = _decision(catalog)

    assert (await executor.generate(decision, _MESSAGES)).served_model_id == "mock:second"
    blocked = await executor.generate(decision, _MESSAGES)
    assert blocked.served_model_id == "mock:second"
    assert blocked.attempts[0].error.kind == ErrorKind.CIRCUIT_OPEN
    assert blocked.attempts[0].error.retry_after_seconds == 5
    assert len(first.requests) == 2

    now = 5
    recovered = await executor.generate(decision, _MESSAGES)
    assert recovered.served_model_id == "groq:first"
    assert len(first.requests) == 3
    groq = next(health for health in executor.provider_health() if health.provider == Provider.GROQ)
    assert groq.circuit == "closed"


async def test_forced_model_may_retry_itself_but_never_uses_alternate_provider(catalog):
    rules = RoutingRules.model_validate({
        "rules": [{"id": "force-first", "action": {"type": "force_model", "model_id": "groq:first"}}],
    })
    first = SequenceProvider(ProviderError(ErrorKind.UNAVAILABLE), ProviderError(ErrorKind.UNAVAILABLE))
    second = SequenceProvider()

    result = await _resilient_executor(catalog, first, second).generate(
        _decision(catalog, rules=rules), _MESSAGES,
    )

    assert result.status == "failed"
    assert [attempt.model_id for attempt in result.attempts] == ["groq:first", "groq:first"]
    assert not second.requests


async def test_exponential_backoff_uses_a_bounded_jitter_range(monkeypatch):
    ranges = []

    def upper_bound(lower, upper):
        ranges.append((lower, upper))
        return upper

    monkeypatch.setattr("fulcrum.execution.generate.uniform", upper_bound)
    policy = RetryPolicy(max_retries=5, initial_backoff_seconds=0.25, max_backoff_seconds=0.75)
    error = ProviderError(ErrorKind.UNAVAILABLE).details

    assert [policy.delay(number, error) for number in range(1, 5)] == [0.25, 0.5, 0.75, 0.75]
    assert ranges == [(0.125, 0.25), (0.25, 0.5), (0.375, 0.75), (0.375, 0.75)]
