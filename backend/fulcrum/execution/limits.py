from typing import Protocol


class RateLimitExceeded(Exception):
    def __init__(self, retry_after: int | None) -> None:
        self.retry_after = retry_after


class RateLimiterUnavailable(Exception):
    pass


class ProviderCapacityExceeded(Exception):
    def __init__(self, retry_after: int) -> None:
        self.retry_after = retry_after


class AttemptTokenQuota(Protocol):
    async def reserve(self, tokens: int) -> str: ...

    async def settle(self, reservation: str, reserved: int, actual: int) -> None: ...
