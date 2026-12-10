from collections.abc import Callable, Collection
from dataclasses import dataclass
from threading import Lock
from time import monotonic
from typing import Literal

from fulcrum.model_catalog import Provider
from fulcrum.providers.types import ErrorKind, GenerationError


PROVIDER_FAILURES = {ErrorKind.TIMEOUT, ErrorKind.RATE_LIMITED, ErrorKind.UNAVAILABLE}


class ProviderHealthUnavailable(RuntimeError):
    """The shared circuit state could not be read or updated."""


@dataclass(frozen=True)
class ProviderHealth:
    provider: Provider
    circuit: Literal["closed", "open", "half_open"]
    consecutive_failures: int
    successful_attempts: int
    failed_attempts: int
    last_error: ErrorKind | None
    retry_after_seconds: float | None
    probe_in_flight: bool


@dataclass(frozen=True)
class AttemptPermit:
    provider: Provider
    epoch: int | str
    probe: bool = False


@dataclass
class _State:
    epoch: int = 0
    open_until: float | None = None
    probe_in_flight: bool = False
    consecutive_failures: int = 0
    successful_attempts: int = 0
    failed_attempts: int = 0
    last_error: ErrorKind | None = None


class ProviderCircuitBreaker:
    """Process-local health and one recovery probe per provider."""

    def __init__(
        self,
        providers: Collection[Provider],
        *,
        failure_threshold: int = 3,
        cooldown_seconds: float = 30.0,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self._states = {provider: _State() for provider in sorted(providers)}
        self._failure_threshold = failure_threshold
        self._cooldown = cooldown_seconds
        self._clock = clock
        self._lock = Lock()

    def acquire(self, provider: Provider) -> tuple[AttemptPermit | None, float | None]:
        with self._lock:
            state = self._states[provider]
            if state.open_until is None:
                return AttemptPermit(provider, state.epoch), None
            remaining = state.open_until - self._clock()
            if remaining > 0 or state.probe_in_flight:
                return None, max(0, remaining)
            state.probe_in_flight = True
            return AttemptPermit(provider, state.epoch, probe=True), None

    def complete(self, permit: AttemptPermit, error: GenerationError | None) -> None:
        with self._lock:
            state = self._states[permit.provider]
            if error is None:
                state.successful_attempts += 1
            else:
                state.failed_attempts += 1
            state.last_error = error.kind if error is not None else None

            # Calls admitted before a state change cannot close or reopen the newer circuit.
            if state.epoch != permit.epoch:
                return
            if error is not None and error.kind in PROVIDER_FAILURES:
                state.consecutive_failures += 1
                if permit.probe or state.consecutive_failures >= self._failure_threshold:
                    state.open_until = self._clock() + max(self._cooldown, error.retry_after_seconds or 0)
                    state.probe_in_flight = False
                    state.epoch += 1
            else:
                state.consecutive_failures = 0
                if permit.probe:
                    state.open_until = None
                    state.probe_in_flight = False
                    state.epoch += 1

    def abandon(self, permit: AttemptPermit) -> None:
        with self._lock:
            state = self._states[permit.provider]
            if permit.probe and state.epoch == permit.epoch:
                state.probe_in_flight = False

    def snapshot(self) -> tuple[ProviderHealth, ...]:
        with self._lock:
            now = self._clock()
            return tuple(
                self._health(provider, state, now) for provider, state in self._states.items()
            )

    def health(self, provider: Provider) -> ProviderHealth:
        with self._lock:
            return self._health(provider, self._states[provider], self._clock())

    @staticmethod
    def _health(provider: Provider, state: _State, now: float) -> ProviderHealth:
        retry_after = None if state.open_until is None else max(0, state.open_until - now)
        circuit = "closed" if retry_after is None else ("open" if retry_after > 0 else "half_open")
        return ProviderHealth(
            provider, circuit, state.consecutive_failures, state.successful_attempts, state.failed_attempts,
            state.last_error, retry_after, state.probe_in_flight,
        )
