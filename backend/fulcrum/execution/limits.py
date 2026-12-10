from typing import Protocol


class RateLimitExceeded(Exception):
    def __init__(self, retry_after: int | None) -> None:
        self.retry_after = retry_after


class RateLimiterUnavailable(Exception):
    pass


class AttemptTokenQuota(Protocol):
    async def reserve(self, tokens: int) -> int: ...

    async def settle(self, window: int, reserved: int, actual: int) -> None: ...
