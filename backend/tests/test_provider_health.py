from concurrent.futures import ThreadPoolExecutor

from fulcrum.execution import ProviderCircuitBreaker
from fulcrum.model_catalog import Provider
from fulcrum.providers.types import ErrorKind, ProviderError


class Clock:
    now = 0.0

    def __call__(self):
        return self.now


def test_circuit_opens_after_consecutive_failures_and_admits_only_one_probe():
    clock = Clock()
    breaker = ProviderCircuitBreaker(
        (Provider.GROQ, Provider.MOCK), failure_threshold=2, cooldown_seconds=5, clock=clock,
    )
    failure = ProviderError(ErrorKind.TIMEOUT).details
    first, _ = breaker.acquire(Provider.GROQ)
    breaker.complete(first, failure)
    assert breaker.health(Provider.GROQ).circuit == "closed"
    second, _ = breaker.acquire(Provider.GROQ)
    breaker.complete(second, failure)
    assert breaker.acquire(Provider.GROQ) == (None, 5)
    assert breaker.health(Provider.MOCK).circuit == "closed"

    clock.now = 5
    assert breaker.health(Provider.GROQ).circuit == "half_open"
    with ThreadPoolExecutor(max_workers=8) as pool:
        attempts = list(pool.map(breaker.acquire, [Provider.GROQ] * 8))
    admitted = [permit for permit, _ in attempts if permit is not None]
    assert len(admitted) == 1
    assert admitted[0].probe
    assert breaker.health(Provider.GROQ).probe_in_flight
    breaker.complete(admitted[0], None)

    recovered = breaker.health(Provider.GROQ)
    assert recovered.circuit == "closed"
    assert recovered.consecutive_failures == 0
    assert recovered.failed_attempts == 2
    assert recovered.successful_attempts == 1


def test_failed_probe_reopens_circuit_and_respects_upstream_retry_after():
    clock = Clock()
    breaker = ProviderCircuitBreaker((Provider.GROQ,), failure_threshold=1, cooldown_seconds=5, clock=clock)
    ordinary, _ = breaker.acquire(Provider.GROQ)
    breaker.complete(ordinary, ProviderError(ErrorKind.UNAVAILABLE).details)

    clock.now = 5
    probe, _ = breaker.acquire(Provider.GROQ)
    breaker.complete(probe, ProviderError(ErrorKind.RATE_LIMITED, retry_after_seconds=12).details)

    health = breaker.health(Provider.GROQ)
    assert health.circuit == "open"
    assert health.retry_after_seconds == 12
    assert health.last_error == ErrorKind.RATE_LIMITED


def test_a_stale_success_cannot_close_a_newer_circuit():
    breaker = ProviderCircuitBreaker((Provider.GROQ,), failure_threshold=1)
    delayed, _ = breaker.acquire(Provider.GROQ)
    failure, _ = breaker.acquire(Provider.GROQ)
    breaker.complete(failure, ProviderError(ErrorKind.UNAVAILABLE).details)
    breaker.complete(delayed, None)

    health = breaker.health(Provider.GROQ)
    assert health.circuit == "open"
    assert health.successful_attempts == 1
    assert health.failed_attempts == 1


def test_a_cancelled_probe_releases_its_permit_without_counting_as_a_failure():
    clock = Clock()
    breaker = ProviderCircuitBreaker((Provider.GROQ,), failure_threshold=1, cooldown_seconds=1, clock=clock)
    initial, _ = breaker.acquire(Provider.GROQ)
    breaker.complete(initial, ProviderError(ErrorKind.UNAVAILABLE).details)
    clock.now = 1
    probe, _ = breaker.acquire(Provider.GROQ)
    breaker.abandon(probe)
    next_probe, _ = breaker.acquire(Provider.GROQ)

    assert next_probe.probe
    assert breaker.health(Provider.GROQ).failed_attempts == 1


def test_model_and_request_errors_do_not_open_the_provider_circuit():
    breaker = ProviderCircuitBreaker((Provider.GROQ,), failure_threshold=1)
    for kind in (ErrorKind.MODEL_UNAVAILABLE, ErrorKind.INVALID_REQUEST, ErrorKind.CONTENT_FILTERED):
        permit, _ = breaker.acquire(Provider.GROQ)
        breaker.complete(permit, ProviderError(kind).details)

    health = breaker.health(Provider.GROQ)
    assert health.circuit == "closed"
    assert health.consecutive_failures == 0
    assert health.failed_attempts == 3
    assert health.last_error == ErrorKind.CONTENT_FILTERED
