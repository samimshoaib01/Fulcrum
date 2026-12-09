from dataclasses import replace
from decimal import Decimal

import pytest

from fulcrum.execution import ModelExecutor
from fulcrum.model_catalog import ModelCatalog, Provider
from fulcrum.prompt_analysis import Capability, HeuristicPromptAnalyzer
from fulcrum.providers.types import ErrorKind, GenerationResult, Message, ProviderError, TokenUsage
from fulcrum.routing import ModelRouter, Preference, RoutingOptions, RoutingRules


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

    def generate(self, request):
        self.requests.append(request)
        if isinstance(self.outcome, ProviderError):
            raise self.outcome
        return self.outcome


def _executor(catalog, first, second):
    return ModelExecutor(
        catalog, {Provider.GROQ: first, Provider.MOCK: second},
        timeout_seconds=10, attempt_timeout_seconds=2,
    )


def test_executor_dispatches_exact_model_ids_and_tracks_each_attempt(catalog):
    first = FakeProvider(ProviderError(ErrorKind.UNAVAILABLE, usage=TokenUsage(10, 0, 10)))
    second = FakeProvider(GenerationResult("An answer.", "stop", TokenUsage(12, 8, 20), "second-id"))

    result = _executor(catalog, first, second).generate(_decision(catalog), _MESSAGES)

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


def test_failed_call_without_reported_usage_keeps_total_cost_unknown(catalog):
    first = FakeProvider(ProviderError(ErrorKind.TIMEOUT))
    second = FakeProvider(GenerationResult("An answer.", "stop", TokenUsage(12, 8, 20)))

    result = _executor(catalog, first, second).generate(_decision(catalog), _MESSAGES)

    assert result.attempts[0].usage is None
    assert result.attempts[0].estimated_cost_usd is None
    assert result.attempts[1].estimated_cost_usd == Decimal("0.000020")
    assert result.estimated_total_cost_usd is None


def test_fallback_respects_the_budget_reserved_for_failed_calls(catalog):
    first = FakeProvider(ProviderError(ErrorKind.TIMEOUT))
    second = FakeProvider(GenerationResult("An answer.", "stop"))

    result = _executor(catalog, first, second).generate(_decision(catalog, "0.0004"), _MESSAGES)

    assert result.status == "failed"
    assert result.error.kind == ErrorKind.BUDGET_EXHAUSTED
    assert [attempt.status for attempt in result.attempts] == ["failed", "skipped"]
    assert not second.requests


@pytest.mark.parametrize("kind", [ErrorKind.INVALID_REQUEST, ErrorKind.AUTHENTICATION, ErrorKind.CONTENT_FILTERED])
def test_terminal_provider_errors_stop_fallback(catalog, kind):
    first = FakeProvider(ProviderError(kind))
    second = FakeProvider(GenerationResult("An answer.", "stop"))

    result = _executor(catalog, first, second).generate(_decision(catalog), _MESSAGES)

    assert result.status == "failed"
    assert result.error.kind == kind
    assert not second.requests


def test_forced_model_failure_never_falls_back(catalog):
    rules = RoutingRules.model_validate({
        "rules": [{"id": "force-first", "action": {"type": "force_model", "model_id": "groq:first"}}],
    })
    first = FakeProvider(ProviderError(ErrorKind.RATE_LIMITED))
    second = FakeProvider(GenerationResult("An answer.", "stop"))

    result = _executor(catalog, first, second).generate(_decision(catalog, rules=rules), _MESSAGES)

    assert result.status == "failed"
    assert result.error.kind == ErrorKind.RATE_LIMITED
    assert not second.requests


def test_expired_generation_deadline_stops_the_next_attempt(catalog, monkeypatch):
    first = FakeProvider(ProviderError(ErrorKind.UNAVAILABLE))
    second = FakeProvider(GenerationResult("An answer.", "stop"))
    readings = iter((0, 0, 10.1, 10.1))
    monkeypatch.setattr("fulcrum.execution.generate.monotonic", lambda: next(readings))

    result = _executor(catalog, first, second).generate(_decision(catalog), _MESSAGES)

    assert result.error.kind == ErrorKind.TIMEOUT
    assert first.requests[0].timeout_seconds == 2
    assert not second.requests


def test_executor_skips_a_provider_without_a_required_capability(catalog):
    first = FakeProvider(GenerationResult("Unused.", "stop"))
    second = FakeProvider(GenerationResult("An answer.", "stop"))
    second.capabilities = frozenset({Capability.VISION})
    decision = replace(_decision(catalog), required_capabilities=(Capability.VISION,))

    result = _executor(catalog, first, second).generate(decision, _MESSAGES)

    assert not first.requests
    assert result.attempts[0].error.kind == ErrorKind.UNSUPPORTED_CAPABILITY
    assert result.served_model_id == "mock:second"
