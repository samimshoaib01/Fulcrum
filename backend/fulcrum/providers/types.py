from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import TYPE_CHECKING, Literal, Protocol

if TYPE_CHECKING:
    from fulcrum.prompt_analysis.types import Capability


@dataclass(frozen=True)
class Message:
    role: Literal["system", "user", "assistant"]
    content: str


def estimate_text_tokens(text: str) -> int:
    """Approximate text tokens from UTF-8 size for routing or mock usage."""
    return (len(text.encode("utf-8")) + 3) // 4


TextSink = Callable[[str], Awaitable[None]]


@dataclass(frozen=True)
class SamplingOptions:
    temperature: float | None = None
    top_p: float | None = None

    def params(self, top_p_key: str = "top_p") -> dict[str, float]:
        return {name: value for name, value in (
            ("temperature", self.temperature), (top_p_key, self.top_p),
        ) if value is not None}


@dataclass(frozen=True)
class GenerationRequest:
    model: str
    messages: tuple[Message, ...]
    max_output_tokens: int
    timeout_seconds: float
    sampling: SamplingOptions = SamplingOptions()


@dataclass(frozen=True)
class TokenUsage:
    input_tokens: int | None
    output_tokens: int | None
    total_tokens: int | None
    cached_input_tokens: int | None = None
    cache_write_input_tokens: int | None = None
    reasoning_tokens: int | None = None


@dataclass(frozen=True)
class GenerationResult:
    text: str
    finish_reason: Literal["stop", "length", "unknown"]
    usage: TokenUsage | None = None
    provider_request_id: str | None = None


class ErrorKind(StrEnum):
    AUTHENTICATION = "authentication"
    INVALID_REQUEST = "invalid_request"
    UNSUPPORTED_CAPABILITY = "unsupported_capability"
    TIMEOUT = "timeout"
    RATE_LIMITED = "rate_limited"
    UNAVAILABLE = "unavailable"
    MODEL_UNAVAILABLE = "model_unavailable"
    INVALID_RESPONSE = "invalid_response"
    CONTENT_FILTERED = "content_filtered"
    BUDGET_EXHAUSTED = "budget_exhausted"
    PROFILE_BUDGET_EXHAUSTED = "profile_budget_exhausted"
    BILLING_UNAVAILABLE = "billing_unavailable"
    TOKEN_LIMIT_EXCEEDED = "token_limit_exceeded"
    RATE_LIMITER_UNAVAILABLE = "rate_limiter_unavailable"
    PROVIDER_QUOTA_EXCEEDED = "provider_quota_exceeded"
    PROVIDER_CAPACITY_EXCEEDED = "provider_capacity_exceeded"
    PROVIDER_LIMITER_UNAVAILABLE = "provider_limiter_unavailable"
    CIRCUIT_OPEN = "circuit_open"
    PROVIDER_HEALTH_UNAVAILABLE = "provider_health_unavailable"
    CLIENT_DISCONNECTED = "client_disconnected"
    GENERATION_FAILED = "generation_failed"
    PROVIDER_FAILED_IN_REQUEST = "provider_failed_in_request"


_ERROR_MESSAGES = {
    ErrorKind.AUTHENTICATION: "The provider rejected its configured credentials.",
    ErrorKind.INVALID_REQUEST: "The provider rejected the generation request.",
    ErrorKind.UNSUPPORTED_CAPABILITY: "The provider cannot handle a required capability.",
    ErrorKind.TIMEOUT: "The provider or generation deadline timed out.",
    ErrorKind.RATE_LIMITED: "The provider rate limit was reached.",
    ErrorKind.UNAVAILABLE: "The provider is temporarily unavailable.",
    ErrorKind.MODEL_UNAVAILABLE: "The requested provider model is unavailable.",
    ErrorKind.INVALID_RESPONSE: "The provider did not return a usable text response.",
    ErrorKind.CONTENT_FILTERED: "The provider declined to return content.",
    ErrorKind.BUDGET_EXHAUSTED: "The next attempt exceeds the remaining estimated cost cap.",
    ErrorKind.PROFILE_BUDGET_EXHAUSTED: "The attempt exceeds the remaining daily or monthly budget.",
    ErrorKind.BILLING_UNAVAILABLE: "Billing could not reserve funds for the attempt.",
    ErrorKind.TOKEN_LIMIT_EXCEEDED: "The next attempt exceeds the workspace or caller token limit.",
    ErrorKind.RATE_LIMITER_UNAVAILABLE: "Rate limiting is temporarily unavailable.",
    ErrorKind.PROVIDER_QUOTA_EXCEEDED: "The next attempt would exceed a shared provider quota.",
    ErrorKind.PROVIDER_CAPACITY_EXCEEDED: "The provider has no generation slots available.",
    ErrorKind.PROVIDER_LIMITER_UNAVAILABLE: "Shared provider admission is unavailable.",
    ErrorKind.GENERATION_FAILED: "Generation failed unexpectedly.",
    ErrorKind.CLIENT_DISCONNECTED: "The client disconnected before generation finished.",
    ErrorKind.PROVIDER_HEALTH_UNAVAILABLE: "Shared provider health is temporarily unavailable.",
    ErrorKind.CIRCUIT_OPEN: "The provider circuit is open or a recovery probe is already running.",
    ErrorKind.PROVIDER_FAILED_IN_REQUEST: "A previous attempt in this request already exhausted retries with this provider.",
}

_RETRYABLE = {
    ErrorKind.TIMEOUT, ErrorKind.RATE_LIMITED, ErrorKind.UNAVAILABLE,
    ErrorKind.MODEL_UNAVAILABLE, ErrorKind.INVALID_RESPONSE,
    ErrorKind.CIRCUIT_OPEN, ErrorKind.PROVIDER_FAILED_IN_REQUEST,
}


@dataclass(frozen=True)
class GenerationError:
    kind: ErrorKind
    message: str
    retryable: bool
    upstream_status: int | None = None
    retry_after_seconds: float | None = None


class ProviderError(Exception):
    """A provider failure safe to show without leaking the upstream error body."""

    def __init__(
        self,
        kind: ErrorKind,
        *,
        upstream_status: int | None = None,
        usage: TokenUsage | None = None,
        provider_request_id: str | None = None,
        retry_after_seconds: float | None = None,
    ) -> None:
        self.details = GenerationError(
            kind, _ERROR_MESSAGES[kind], kind in _RETRYABLE, upstream_status, retry_after_seconds,
        )
        self.usage = usage
        self.provider_request_id = provider_request_id
        super().__init__(self.details.message)


class LLMProvider(Protocol):
    capabilities: frozenset[Capability]

    async def generate(self, request: GenerationRequest) -> GenerationResult:
        ...
