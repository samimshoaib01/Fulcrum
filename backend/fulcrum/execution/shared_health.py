from collections.abc import Collection
from math import ceil
from uuid import uuid4

from redis import Redis
from redis.exceptions import RedisError

from fulcrum.model_catalog import Provider
from fulcrum.providers.types import ErrorKind, GenerationError

from .health import PROVIDER_FAILURES, AttemptPermit, ProviderHealth, ProviderHealthUnavailable


# Lease and cooldown timestamps use the Redis clock. A new epoch fences off
# attempts admitted before the circuit changed, including an expired probe.
_TRANSITION = """
local key, operation = KEYS[1], ARGV[1]
local time = redis.call('TIME')
local now = tonumber(time[1]) * 1000 + math.floor(tonumber(time[2]) / 1000)
local epoch, open_until, probe_until = unpack(redis.call('HMGET', key, 'epoch', 'open_until', 'probe_until'))
open_until = tonumber(open_until) or 0
probe_until = tonumber(probe_until) or 0

if operation == 'acquire' then
    local lease, next_epoch = tonumber(ARGV[2]), ARGV[3]
    if open_until > now then return {0, open_until - now} end
    if probe_until > now then return {0, probe_until - now} end
    if open_until > 0 then
        redis.call('HSET', key, 'epoch', next_epoch, 'probe_until', now + lease)
        return {1, next_epoch, 1}
    end
    if not epoch then
        epoch = next_epoch
        redis.call('HSET', key, 'epoch', epoch)
    end
    return {1, epoch, 0}
end

local permit, probe = ARGV[2], ARGV[3] == '1'
if operation == 'abandon' then
    if probe and permit == epoch then redis.call('HDEL', key, 'probe_until') end
    return 1
end

if not epoch then return 0 end
local error, transient, threshold, cooldown, next_epoch =
    ARGV[4], ARGV[5] == '1', tonumber(ARGV[6]), tonumber(ARGV[7]), ARGV[8]
redis.call('HINCRBY', key, error == '' and 'successful' or 'failed', 1)
redis.call('HSET', key, 'last_error', error)
if permit ~= epoch or (probe and probe_until <= now) then return 0 end

if transient then
    local count = redis.call('HINCRBY', key, 'consecutive', 1)
    if probe or count >= threshold then
        redis.call('HSET', key, 'open_until', now + cooldown, 'epoch', next_epoch)
        redis.call('HDEL', key, 'probe_until')
    end
else
    redis.call('HSET', key, 'consecutive', 0)
    if probe then
        redis.call('HSET', key, 'epoch', next_epoch)
        redis.call('HDEL', key, 'open_until', 'probe_until')
    end
end
return 1
"""

_SNAPSHOT = """
local time = redis.call('TIME')
local now = tonumber(time[1]) * 1000 + math.floor(tonumber(time[2]) / 1000)
local result = {}
for i, key in ipairs(KEYS) do
    local open_until, probe_until, consecutive, successful, failed, last_error =
        unpack(redis.call('HMGET', key, 'open_until', 'probe_until', 'consecutive', 'successful', 'failed', 'last_error'))
    local retry = open_until and math.max(0, tonumber(open_until) - now) or -1
    local circuit = retry < 0 and 'closed' or (retry > 0 and 'open' or 'half_open')
    result[i] = {circuit, tonumber(consecutive) or 0, tonumber(successful) or 0,
                 tonumber(failed) or 0, last_error or '', retry, (tonumber(probe_until) or 0) > now and 1 or 0}
end
return result
"""


class RedisProviderCircuitBreaker:
    """Workspace provider health shared by every worker connected to Redis."""

    def __init__(
        self, redis: Redis, providers: Collection[Provider], *, namespace: str, workspace_id: str,
        failure_threshold: int, cooldown_seconds: float, probe_lease_seconds: float,
    ) -> None:
        self._redis = redis
        self._providers = tuple(sorted(providers))
        self._keys = {
            provider: f"{namespace}:provider-health:{{{workspace_id}}}:{provider.value}" for provider in self._providers
        }
        self._threshold = failure_threshold
        self._cooldown = cooldown_seconds
        self._lease_ms = ceil(probe_lease_seconds * 1000)

    def _eval(self, script: str, keys: tuple[str, ...], *args: str | int):
        try:
            return self._redis.eval(script, len(keys), *keys, *args)
        except RedisError as error:
            raise ProviderHealthUnavailable from error

    def acquire(self, provider: Provider) -> tuple[AttemptPermit | None, float | None]:
        result = self._eval(_TRANSITION, (self._keys[provider],), "acquire", self._lease_ms, uuid4().hex)
        if not result[0]:
            return None, result[1] / 1000
        return AttemptPermit(provider, result[1], bool(result[2])), None

    def complete(self, permit: AttemptPermit, error: GenerationError | None) -> None:
        cooldown = max(self._cooldown, (error.retry_after_seconds or 0) if error is not None else 0)
        self._eval(
            _TRANSITION, (self._keys[permit.provider],), "complete", str(permit.epoch), int(permit.probe),
            error.kind.value if error else "", int(error is not None and error.kind in PROVIDER_FAILURES),
            self._threshold, ceil(cooldown * 1000), uuid4().hex,
        )

    def abandon(self, permit: AttemptPermit) -> None:
        if permit.probe:
            self._eval(_TRANSITION, (self._keys[permit.provider],), "abandon", str(permit.epoch), 1)

    def snapshot(self) -> tuple[ProviderHealth, ...]:
        if not self._providers:
            return ()
        rows = self._eval(_SNAPSHOT, tuple(self._keys.values()))
        return tuple(self._health(provider, row) for provider, row in zip(self._providers, rows, strict=True))

    def health(self, provider: Provider) -> ProviderHealth:
        row, = self._eval(_SNAPSHOT, (self._keys[provider],))
        return self._health(provider, row)

    @staticmethod
    def _health(provider: Provider, row: list) -> ProviderHealth:
        circuit, consecutive, successful, failed, error, retry_ms, probing = row
        return ProviderHealth(
            provider, circuit, consecutive, successful, failed,
            ErrorKind(error) if error else None, retry_ms / 1000 if retry_ms >= 0 else None, bool(probing),
        )
