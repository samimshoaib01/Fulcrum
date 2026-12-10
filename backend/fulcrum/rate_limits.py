import logging
from dataclasses import dataclass
from hashlib import sha256
from typing import Literal
from uuid import uuid4

from anyio import CancelScope
from redis.asyncio import Redis
from redis.exceptions import RedisError

from fulcrum.execution.limits import ProviderCapacityExceeded, RateLimitExceeded, RateLimiterUnavailable


logger = logging.getLogger(__name__)

# Store integer units: a token is 60,000 units, so a rate per minute is also
# the number of units refilled per millisecond. Redis is the shared clock.
_BUCKETS = """
local stamp = redis.call('TIME')
local now = tonumber(stamp[1]) * 1000 + math.floor(tonumber(stamp[2]) / 1000)
local unit = 60000
local function balance(key, capacity, rate)
    local state = redis.call('HMGET', key, 'balance', 'updated')
    if not state[1] then return capacity * unit end
    return math.min(capacity * unit, tonumber(state[1]) + math.max(0, now - tonumber(state[2])) * rate)
end
local function save(key, amount, capacity, rate)
    redis.call('HSET', key, 'balance', string.format('%.0f', amount), 'updated', now)
    redis.call('PEXPIRE', key, math.max(unit, math.ceil((capacity * unit - amount) / rate)))
end
"""

_TAKE = _BUCKETS + """
local count, id, receipt_ttl, slots, lease_ms, windows =
    tonumber(ARGV[1]), ARGV[2], tonumber(ARGV[3]), tonumber(ARGV[4]), tonumber(ARGV[5]), tonumber(ARGV[6])
local first_window_key = count + (receipt_ttl > 0 and 2 or 1)
local lease = slots > 0 and KEYS[#KEYS]
local waiting = 0
local balances = {}
for i = 1, count do
    local offset = 6 + (i - 1) * 3
    local rate, capacity, cost = tonumber(ARGV[offset + 1]), tonumber(ARGV[offset + 2]), tonumber(ARGV[offset + 3])
    if cost > capacity then return {-1, 0} end
    balances[i] = balance(KEYS[i], capacity, rate) - cost * unit
    if balances[i] < 0 then waiting = math.max(waiting, math.ceil(-balances[i] / rate / 1000)) end
end
for i = 0, windows - 1 do
    local key = KEYS[first_window_key + i]
    local offset = 6 + count * 3 + i * 2
    local limit, duration = tonumber(ARGV[offset + 1]), tonumber(ARGV[offset + 2])
    redis.call('ZREMRANGEBYSCORE', key, '-inf', now - duration)
    local size = redis.call('ZCARD', key)
    if size >= limit then
        local oldest = redis.call('ZRANGE', key, size - limit, size - limit, 'WITHSCORES')
        waiting = math.max(waiting, math.ceil((tonumber(oldest[2]) + duration - now) / 1000))
    end
end
if waiting > 0 then return {1, waiting} end
if lease then
    redis.call('ZREMRANGEBYSCORE', lease, '-inf', now)
    if redis.call('ZCARD', lease) >= slots then
        -- A completion can free a slot before the lease expires.
        return {2, 1}
    end
end
for i = 1, count do
    local offset = 6 + (i - 1) * 3
    save(KEYS[i], balances[i], tonumber(ARGV[offset + 2]), tonumber(ARGV[offset + 1]))
end
if receipt_ttl > 0 then redis.call('SET', KEYS[count + 1], '1', 'PX', receipt_ttl) end
for i = 0, windows - 1 do
    local key = KEYS[first_window_key + i]
    local duration = tonumber(ARGV[6 + count * 3 + i * 2 + 2])
    redis.call('ZADD', key, now, id)
    redis.call('PEXPIRE', key, duration)
end
if lease then
    redis.call('ZADD', lease, now + lease_ms, id)
    local tail = redis.call('ZRANGE', lease, -1, -1, 'WITHSCORES')
    redis.call('PEXPIREAT', lease, tonumber(tail[2]))
end
return {0, 0}
"""

_SETTLE = _BUCKETS + """
if redis.call('DEL', KEYS[#KEYS]) == 0 then return end
for i = 1, #KEYS - 1 do
    local offset = (i - 1) * 3
    local rate, capacity, refund = tonumber(ARGV[offset + 1]), tonumber(ARGV[offset + 2]), tonumber(ARGV[offset + 3])
    local amount = math.min(capacity * unit, balance(KEYS[i], capacity, rate) + refund * unit)
    save(KEYS[i], amount, capacity, rate)
end
"""


@dataclass(frozen=True)
class Bucket:
    key: str
    rate: int
    capacity: int


@dataclass(frozen=True)
class RequestWindow:
    key: str
    limit: int
    duration_ms: int


class RedisBuckets:
    def __init__(self, redis: Redis, receipt_seconds: int = 86_400) -> None:
        self._redis = redis
        self._receipt_ms = receipt_seconds * 1000

    async def take(
        self, charges: tuple[tuple[Bucket, int], ...], *,
        receipt_prefix: str | None = None,
        lease: tuple[str, int, int] | None = None,
        request_windows: tuple[RequestWindow, ...] = (),
    ) -> str:
        if any(amount > bucket.capacity for bucket, amount in charges):
            raise RateLimitExceeded(None)
        reservation = uuid4().hex
        keys = [bucket.key for bucket, _ in charges]
        if receipt_prefix:
            keys.append(f"{receipt_prefix}:{reservation}")
        keys.extend(window.key for window in request_windows)
        if lease:
            keys.append(lease[0])
        args = [value for bucket, amount in charges for value in (bucket.rate, bucket.capacity, amount)]
        args.extend(value for window in request_windows for value in (window.limit, window.duration_ms))
        try:
            code, retry = await self._redis.eval(
                _TAKE, len(keys), *keys, len(charges), reservation,
                self._receipt_ms if receipt_prefix else 0, lease[1] if lease else 0, lease[2] if lease else 0,
                len(request_windows), *args,
            )
        except RedisError as error:
            raise RateLimiterUnavailable from error
        if code == 2:
            raise ProviderCapacityExceeded(retry)
        if code:
            raise RateLimitExceeded(retry if retry else None)
        return reservation

    async def settle(self, buckets: tuple[Bucket, ...], receipt: str, refund: int) -> None:
        await self.settle_adjustments(tuple((bucket, refund) for bucket in buckets), receipt)

    async def settle_adjustments(self, adjustments: tuple[tuple[Bucket, int], ...], receipt: str) -> None:
        keys = [bucket.key for bucket, _ in adjustments] + [receipt]
        args = [value for bucket, refund in adjustments for value in (bucket.rate, bucket.capacity, refund)]
        try:
            with CancelScope(shield=True):
                await self._redis.eval(_SETTLE, len(keys), *keys, *args)
        except RedisError:
            logger.warning("Token quota reconciliation failed.")

    async def release(self, key: str, reservation: str) -> None:
        try:
            with CancelScope(shield=True):
                await self._redis.zrem(key, reservation)
        except RedisError:
            logger.warning("Provider admission cleanup failed. The record will expire.")


@dataclass(frozen=True)
class RateLimits:
    workspace_requests: int
    caller_requests: int
    workspace_tokens: int
    caller_tokens: int
    login_attempts: int = 10
    total_login_attempts: int = 120
    workspace_request_burst: int | None = None
    caller_request_burst: int | None = None
    workspace_token_burst: int | None = None
    caller_token_burst: int | None = None
    workspace_dashboard_requests: int = 120
    caller_dashboard_requests: int = 60
    workspace_dashboard_request_burst: int = 40
    caller_dashboard_request_burst: int = 20


DemoOperation = Literal["sign-in", "generation", "benchmark upload"]
_DEMO_LIMITS: dict[DemoOperation, tuple[int, int, int]] = {
    "sign-in": (6, 3, 60),
    "generation": (12, 4, 120),
    "benchmark upload": (3, 2, 20),
}


class RedisRateLimiter:
    def __init__(self, redis: Redis, limits: RateLimits, namespace: str, *, receipt_seconds: int = 86_400) -> None:
        self._buckets = RedisBuckets(redis, receipt_seconds)
        self._limits = limits
        self._namespace = f"{namespace}:bucket:v2"

    def for_caller(self, workspace: str, caller: str) -> "CallerQuota":
        prefix = f"{self._namespace}:{{{workspace}}}"
        limits = self._limits
        return CallerQuota(
            self._buckets, f"{prefix}:{caller}:receipt",
            (
                Bucket(f"{prefix}:workspace:rpm", limits.workspace_requests, limits.workspace_request_burst or limits.workspace_requests),
                Bucket(f"{prefix}:{caller}:rpm", limits.caller_requests, limits.caller_request_burst or limits.caller_requests),
            ), (
                Bucket(f"{prefix}:workspace:dashboard:rpm", limits.workspace_dashboard_requests,
                       limits.workspace_dashboard_request_burst),
                Bucket(f"{prefix}:{caller}:dashboard:rpm", limits.caller_dashboard_requests,
                       limits.caller_dashboard_request_burst),
            ), (
                Bucket(f"{prefix}:workspace:tpm", limits.workspace_tokens, limits.workspace_token_burst or limits.workspace_tokens),
                Bucket(f"{prefix}:{caller}:tpm", limits.caller_tokens, limits.caller_token_burst or limits.caller_tokens),
            ),
        )

    async def admit_login(self, username: str) -> None:
        identity = sha256(username.strip().lower().encode()).hexdigest()
        prefix = f"{self._namespace}:{{login}}"
        total, account = self._limits.total_login_attempts, self._limits.login_attempts
        await self._buckets.take((
            (Bucket(f"{prefix}:total", total, total), 1),
            (Bucket(f"{prefix}:account:{identity}", account, account), 1),
        ))

    async def admit_demo(self, operation: DemoOperation) -> None:
        prefix = f"{self._namespace}:{{demo}}"
        per_minute, burst, per_day = _DEMO_LIMITS[operation]
        label = operation.replace(" ", "-")
        await self._buckets.take(
            ((Bucket(f"{prefix}:{label}:rpm", per_minute, burst), 1),),
            request_windows=(RequestWindow(f"{prefix}:{label}:day", per_day, 86_400_000),),
        )


@dataclass(frozen=True)
class CallerQuota:
    _buckets: RedisBuckets
    _receipt_prefix: str
    _requests: tuple[Bucket, Bucket]
    _dashboard_requests: tuple[Bucket, Bucket]
    _tokens: tuple[Bucket, Bucket]

    async def request(self, *, dashboard: bool = False) -> None:
        buckets = self._dashboard_requests if dashboard else self._requests
        await self._buckets.take(tuple((bucket, 1) for bucket in buckets))

    async def reserve(self, tokens: int) -> str:
        return await self._buckets.take(tuple((bucket, tokens) for bucket in self._tokens),
                                        receipt_prefix=self._receipt_prefix)

    async def settle(self, reservation: str, reserved: int, actual: int) -> None:
        await self._buckets.settle(self._tokens, f"{self._receipt_prefix}:{reservation}", reserved - actual)
