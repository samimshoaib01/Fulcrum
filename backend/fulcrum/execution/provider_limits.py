from dataclasses import dataclass
from math import ceil

from fulcrum.config import ProviderQuota
from fulcrum.rate_limits import Bucket, RedisBuckets


@dataclass(frozen=True)
class ProviderPermit:
    reservation: str
    lease_key: str
    receipt_prefix: str
    requests: tuple[Bucket, ...]
    tokens: tuple[Bucket, ...]


class ProviderLimits:
    def __init__(
        self, buckets: RedisBuckets, namespace: str, quotas: dict[str, ProviderQuota],
        concurrency: int, lease_seconds: float,
    ) -> None:
        self._buckets = buckets
        self._namespace = namespace
        self._quotas = quotas
        self._concurrency = concurrency
        self._lease_ms = ceil(lease_seconds * 1000)

    async def acquire(self, provider: str, model_id: str, tokens: int) -> ProviderPermit:
        # Provider and all model budgets use one hash slot, across every workspace.
        prefix = f"{self._namespace}:provider:v2:{{{provider}}}"
        lease_key = f"{prefix}:leases"
        receipt_prefix = f"{prefix}:receipt"
        requests = []
        token_buckets = []
        for scope in (provider, model_id):
            quota = self._quotas.get(scope)
            if quota is None:
                continue
            if quota.requests_per_minute is not None:
                rpm = quota.requests_per_minute
                requests.append(Bucket(f"{prefix}:{scope}:rpm", rpm, quota.request_burst or rpm))
            if quota.tokens_per_minute is not None:
                tpm = quota.tokens_per_minute
                token_buckets.append(Bucket(f"{prefix}:{scope}:tpm", tpm, quota.token_burst or tpm))
        charges = tuple((bucket, 1) for bucket in requests) + tuple((bucket, tokens) for bucket in token_buckets)
        quota = self._quotas.get(provider)
        slots = quota.max_inflight if quota and quota.max_inflight is not None else self._concurrency
        reservation = await self._buckets.take(
            charges, receipt_prefix=receipt_prefix if token_buckets or requests else None,
            lease=(lease_key, slots, self._lease_ms),
        )
        return ProviderPermit(reservation, lease_key, receipt_prefix, tuple(requests), tuple(token_buckets))

    async def finish(self, permit: ProviderPermit, reserved: int, actual: int | None, *, dispatched: bool) -> None:
        try:
            # Keep a conservative reservation when a dispatched attempt has unknown usage.
            if permit.requests or permit.tokens:
                token_refund = reserved if not dispatched else reserved - (reserved if actual is None else actual)
                adjustments = tuple((bucket, token_refund) for bucket in permit.tokens)
                if not dispatched:
                    adjustments += tuple((bucket, 1) for bucket in permit.requests)
                await self._buckets.settle_adjustments(adjustments, f"{permit.receipt_prefix}:{permit.reservation}")
        finally:
            await self._buckets.release(permit.lease_key, permit.reservation)
