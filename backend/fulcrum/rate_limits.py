import logging
from dataclasses import dataclass
from hashlib import sha256

from anyio import CancelScope
from redis.asyncio import Redis
from redis.exceptions import RedisError

from fulcrum.execution.limits import RateLimitExceeded, RateLimiterUnavailable


logger = logging.getLogger(__name__)
# Charge both scopes, or neither. Redis time keeps workers on the same window.
_CHARGE = """
local now = tonumber(redis.call('TIME')[1])
local window = math.floor(now / 60)
local resets = (window + 1) * 60
local metric = ARGV[1]
local amount = tonumber(ARGV[2])
for i, key in ipairs(KEYS) do
    local limit = tonumber(ARGV[i + 2])
    local count = tonumber(redis.call('HGET', key, metric)) or 0
    if tonumber(redis.call('HGET', key, 'window')) ~= window then count = 0 end
    if amount > limit then
        return {-1, window}
    end
    if count + amount > limit then
        return {resets - now, window}
    end
end
for _, key in ipairs(KEYS) do
    if tonumber(redis.call('HGET', key, 'window')) ~= window then
        redis.call('DEL', key)
        redis.call('HSET', key, 'window', window)
    end
    redis.call('HINCRBY', key, metric, amount)
    redis.call('EXPIREAT', key, resets)
end
return {0, window}
"""
_SETTLE = """
local window = tonumber(ARGV[1])
local delta = tonumber(ARGV[2])
for _, key in ipairs(KEYS) do
    if tonumber(redis.call('HGET', key, 'window')) == window then
        redis.call('HINCRBY', key, 'tokens', delta)
    end
end
"""


@dataclass(frozen=True)
class RateLimits:
    workspace_requests: int
    caller_requests: int
    workspace_tokens: int
    caller_tokens: int
    login_attempts: int = 10
    total_login_attempts: int = 120


class RedisRateLimiter:
    def __init__(self, redis: Redis, limits: RateLimits, namespace: str) -> None:
        self._redis = redis
        self._limits = limits
        self._namespace = namespace

    def for_caller(self, workspace: str, caller: str) -> "CallerQuota":
        prefix = f"{self._namespace}:{{{workspace}}}"
        return CallerQuota(self._redis, (f"{prefix}:workspace", f"{prefix}:{caller}"), self._limits)


    async def admit_login(self, username: str) -> None:
        identity = sha256(username.strip().lower().encode()).hexdigest()
        prefix = f"{self._namespace}:{{login}}"
        keys = (f"{prefix}:total", f"{prefix}:account:{identity}")
        await _charge(self._redis, keys, "requests", 1, self._limits.total_login_attempts, self._limits.login_attempts)


async def _charge(redis: Redis, keys: tuple[str, str], metric: str, amount: int, total: int, caller: int) -> int:
    # A bound check before Redis also keeps unbounded user integers out of Lua.
    if amount > min(total, caller):
        raise RateLimitExceeded(None)
    try:
        retry, window = await redis.eval(_CHARGE, len(keys), *keys, metric, amount, total, caller)
    except RedisError as error:
        raise RateLimiterUnavailable from error
    if retry != 0:
        raise RateLimitExceeded(retry if retry > 0 else None)
    return window


@dataclass(frozen=True)
class CallerQuota:
    _redis: Redis
    _keys: tuple[str, str]
    _limits: RateLimits

    async def request(self) -> None:
        await _charge(self._redis, self._keys, "requests", 1, self._limits.workspace_requests, self._limits.caller_requests)

    async def reserve(self, tokens: int) -> int:
        return await _charge(self._redis, self._keys, "tokens", tokens, self._limits.workspace_tokens, self._limits.caller_tokens)

    async def settle(self, window: int, reserved: int, actual: int) -> None:
        if reserved == actual:
            return
        try:
            with CancelScope(shield=True):
                await self._redis.eval(_SETTLE, len(self._keys), *self._keys, window, actual - reserved)
        except RedisError:
            # A failed settlement must not discard a successful provider response.
            logger.warning("Token quota reconciliation failed.")
