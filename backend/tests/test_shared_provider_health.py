from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from redis import Redis
from redis.exceptions import ConnectionError

from fulcrum.config import Settings
from fulcrum.execution.shared_health import RedisProviderCircuitBreaker
from fulcrum.main import create_app
from fulcrum.model_catalog import Provider
from fulcrum.providers.types import ErrorKind, ProviderError

from test_rate_limits import redis_url
from workspace_client import TestClient


def test_workers_share_failures_lease_a_single_probe_and_fence_late_completions(redis_url):
    namespace, workspace_id = f"fulcrum:test:{uuid4().hex}", str(uuid4())
    provider = Provider.MOCK
    key = f"{namespace}:provider-health:{{{workspace_id}}}:mock"
    settings = dict(namespace=namespace, workspace_id=workspace_id, failure_threshold=1,
                    cooldown_seconds=1, probe_lease_seconds=30)
    unavailable = ProviderError(ErrorKind.UNAVAILABLE, retry_after_seconds=5).details

    with Redis.from_url(redis_url, decode_responses=True) as first, Redis.from_url(redis_url, decode_responses=True) as second:
        a = RedisProviderCircuitBreaker(first, [provider], **settings)
        b = RedisProviderCircuitBreaker(second, [provider], **settings)
        one, _ = a.acquire(provider)
        stale_closed, _ = b.acquire(provider)
        a.complete(one, unavailable)
        opened = b.health(provider)
        assert opened.circuit == "open" and opened.failed_attempts == 1
        assert 1 < opened.retry_after_seconds <= 5
        assert b.acquire(provider)[0] is None

        b.complete(stale_closed, None)
        assert a.health(provider).circuit == "open"
        isolated = RedisProviderCircuitBreaker(second, [provider], **{**settings, "workspace_id": str(uuid4())})
        assert isolated.health(provider).failed_attempts == 0

        first.hset(key, "open_until", 1)
        ready = Barrier(2)

        def compete(breaker):
            ready.wait()
            return breaker.acquire(provider)

        with ThreadPoolExecutor(max_workers=2) as pool:
            candidates = list(pool.map(compete, [a, b]))
        probe, = [permit for permit, _ in candidates if permit is not None]
        assert probe.probe and b.snapshot()[0].probe_in_flight

        # Simulate a worker dying and let a new worker take over its expired lease.
        first.hset(key, "probe_until", 1)
        replacement, _ = b.acquire(provider)
        assert replacement.probe and replacement.epoch != probe.epoch
        a.abandon(probe)
        a.complete(probe, unavailable)
        assert b.health(provider).probe_in_flight and b.health(provider).circuit == "half_open"
        b.abandon(replacement)
        assert not a.health(provider).probe_in_flight
        winner, _ = a.acquire(provider)
        a.complete(winner, None)
        final = b.snapshot()[0]
        assert final.circuit == "closed" and not final.probe_in_flight
        assert final.successful_attempts == 2 and final.failed_attempts == 2


def test_second_backend_observes_first_workers_provider_failure(tmp_path, redis_url, monkeypatch):
    class Down:
        capabilities = frozenset()
        calls = 0

        async def generate(self, _):
            self.calls += 1
            raise ProviderError(ErrorKind.UNAVAILABLE)

    provider = Down()
    monkeypatch.setattr("fulcrum.main.make_providers", lambda *_: {Provider.MOCK: provider})
    settings = Settings(
        _env_file=None, database_url=f"sqlite:///{tmp_path / 'workers.db'}", redis_url=redis_url,
        rate_limit_namespace=f"fulcrum:test:{uuid4().hex}", provider_circuit_failure_threshold=1,
        generation_max_retries=0,
    )
    with TestClient(create_app(settings)) as first, TestClient(create_app(settings)) as second:
        request = {"prompt": "What is the capital of France?"}
        assert first.post("/routing/generate", json=request).status_code == 502
        health = second.get("/routing/provider-health").raise_for_status().json()[0]
        assert health["circuit"] == "open" and health["failed_attempts"] == 1
        blocked = second.post("/routing/generate", json=request)
        assert blocked.status_code == 503
        assert all(attempt["error"]["kind"] == "circuit_open" for attempt in blocked.json()["execution"]["attempts"])
        assert provider.calls == 1


def test_health_store_outage_blocks_dispatch_but_keeps_diagnostics_available(tmp_path, redis_url, monkeypatch):
    class NeverCalled:
        capabilities = frozenset()

        async def generate(self, _):
            pytest.fail("Provider dispatched without a shared permit.")

    def unavailable(*args, **kwargs):
        raise ConnectionError("shared circuit state unavailable")

    monkeypatch.setattr("fulcrum.main.make_providers", lambda *_: {Provider.MOCK: NeverCalled()})
    monkeypatch.setattr(Redis, "eval", unavailable)
    settings = Settings(
        _env_file=None, database_url=f"sqlite:///{tmp_path / 'outage.db'}", redis_url=redis_url,
        rate_limit_namespace=f"fulcrum:test:{uuid4().hex}",
    )
    with TestClient(create_app(settings)) as client:
        response = client.post("/routing/generate", json={"prompt": "What is the capital of France?"})
        assert response.status_code == 503
        assert response.json()["execution"]["error"]["kind"] == "provider_health_unavailable"
        assert client.get("/routing/provider-health").status_code == 503
        assert client.get("/models").raise_for_status().json()["provider_health_available"] is False
        assert client.get("/metrics").is_success
