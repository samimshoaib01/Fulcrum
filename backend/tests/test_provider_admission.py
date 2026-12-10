from uuid import uuid4

import anyio
import pytest
from fastapi.testclient import TestClient
from redis.asyncio import Redis

from fulcrum.config import ProviderQuota
from fulcrum.execution.admission import GenerationAdmission
from fulcrum.execution.limits import ProviderCapacityExceeded, RateLimitExceeded
from fulcrum.execution.provider_limits import ProviderLimits
from fulcrum.main import create_app
from fulcrum.model_catalog import Provider
from fulcrum.providers.mock import MockProvider
from fulcrum.rate_limits import RedisBuckets

from test_groq_fallback import _generate_with_preference
from test_rate_limits import _admin, _settings, redis_url


@pytest.mark.anyio
async def test_shared_provider_slots_and_quota_across_instances(redis_url):
    namespace = f"fulcrum:test:{uuid4().hex}"
    quotas = {
        "mock": ProviderQuota(requests_per_minute=2, tokens_per_minute=100, max_inflight=1),
        "mock:fast": ProviderQuota(requests_per_minute=1, tokens_per_minute=45),
    }
    async with Redis.from_url(redis_url) as first, Redis.from_url(redis_url) as second:
        one = ProviderLimits(RedisBuckets(first), namespace, quotas, concurrency=5, lease_seconds=5)
        two = ProviderLimits(RedisBuckets(second), namespace, quotas, concurrency=5, lease_seconds=5)
        permit = await one.acquire("mock", "mock:fast", 40)
        with pytest.raises(ProviderCapacityExceeded):
            await two.acquire("mock", "mock:reasoning", 40)
        await one.finish(permit, 40, 10, dispatched=True)
        with pytest.raises(RateLimitExceeded):
            await two.acquire("mock", "mock:fast", 30)
        other = await two.acquire("mock", "mock:reasoning", 70)
        await two.finish(other, 70, None, dispatched=False)
        other = await one.acquire("mock", "mock:reasoning", 70)
        await one.finish(other, 70, None, dispatched=True)
        with pytest.raises(RateLimitExceeded):
            await two.acquire("mock", "mock:reasoning", 1)


@pytest.mark.anyio
async def test_provider_slots_recover_after_an_expired_lease(redis_url):
    namespace = f"fulcrum:test:{uuid4().hex}"
    async with Redis.from_url(redis_url) as redis:
        limits = ProviderLimits(RedisBuckets(redis), namespace, {}, concurrency=1, lease_seconds=5)
        stale = await limits.acquire("mock", "mock:fast", 10)
        await redis.zadd(stale.lease_key, {stale.reservation: 0})
        live = await limits.acquire("mock", "mock:fast", 10)
        await limits.finish(stale, 10, None, dispatched=True)
        with pytest.raises(ProviderCapacityExceeded):
            await limits.acquire("mock", "mock:fast", 10)
        await limits.finish(live, 10, None, dispatched=True)


def test_provider_quota_skips_to_a_different_provider(redis_url, tmp_path, monkeypatch):
    monkeypatch.setattr("fulcrum.main.make_providers",
                        lambda *_: {Provider.GROQ: MockProvider(), Provider.GEMINI: MockProvider()})
    settings = _settings(
        tmp_path, redis_url, routing_available_providers=["gemini", "groq"],
        gemini_free_tier=True, groq_free_tier=True,
        provider_quotas={"groq": ProviderQuota(requests_per_minute=1)},
    )
    with TestClient(create_app(settings), base_url="https://testserver") as client:
        home = _admin(client)
        def generate():
            return _generate_with_preference(client, home, client.app.state.model_catalog,
                                             "groq:gpt-oss-20b", "gemini:3.5-flash-lite").raise_for_status().json()["execution"]
        assert generate()["served_model_id"] == "groq:gpt-oss-20b"
        result = generate()
        assert result["attempts"][0]["error"]["kind"] == "provider_quota_exceeded"
        assert result["served_model_id"] == "gemini:3.5-flash-lite"


@pytest.mark.anyio
async def test_capacity_and_deadline_apply_before_the_endpoint_can_respond():
    admission = GenerationAdmission(max_inflight=1, timeout=.06)
    entered = anyio.Event()
    released = anyio.Event()
    one, two, three = [], [], []

    async def unused_receive():
        await anyio.sleep_forever()

    async def blocked(*_):
        entered.set()
        try:
            await anyio.sleep_forever()
        finally:
            with anyio.CancelScope(shield=True):
                await released.wait()

    async def record(messages, message):
        messages.append(message)

    async with anyio.create_task_group() as group:
        async def first():
            await admission.run(blocked, {"type": "http"}, unused_receive, lambda message: record(one, message), compatible=True)
        group.start_soon(first)
        try:
            await entered.wait()
            await admission.run(blocked, {"type": "http"}, unused_receive, lambda message: record(two, message), compatible=True)
            assert two[0]["status"] == 503
            with anyio.fail_after(1):
                while not one:
                    await anyio.sleep(.001)
            assert one[0]["status"] == 504
            await admission.run(blocked, {"type": "http"}, unused_receive, lambda message: record(three, message), compatible=True)
            assert three[0]["status"] == 503
        finally:
            released.set()


@pytest.mark.anyio
async def test_stream_deadline_closes_with_a_timeout_event():
    admission = GenerationAdmission(max_inflight=1, timeout=.03)
    messages = []

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"text/event-stream")]})
        await send({"type": "http.response.body", "body": b"data: partial\n\n", "more_body": True})
        await anyio.sleep_forever()

    async def record(message):
        messages.append(message)

    await admission.run(app, {"type": "http"}, anyio.sleep_forever, record, compatible=True)
    assert messages[0]["status"] == 200
    assert b'"code": "timeout"' in messages[-1]["body"]
    assert messages[-1]["more_body"] is False


@pytest.mark.anyio
async def test_daily_quota_counts_retries_and_fallbacks_until_the_rolling_day_expires(redis_url):
    namespace = f"fulcrum:test:{uuid4().hex}"
    quotas = {"gemini": ProviderQuota(requests_per_day=2), "gemini:hydrogen": ProviderQuota(requests_per_day=1)}
    async with Redis.from_url(redis_url) as first, Redis.from_url(redis_url) as second:
        one = ProviderLimits(RedisBuckets(first), namespace, quotas, concurrency=2, lease_seconds=5)
        two = ProviderLimits(RedisBuckets(second), namespace, quotas, concurrency=2, lease_seconds=5)
        failed = await one.acquire("gemini", "gemini:hydrogen", 20)
        await one.finish(failed, 20, None, dispatched=True)
        with pytest.raises(RateLimitExceeded) as denied:
            await two.acquire("gemini", "gemini:hydrogen", 20)
        assert denied.value.retry_after >= 86_395
        pending = await two.acquire("gemini", "gemini:3.8-flash", 20)
        await two.finish(pending, 20, None, dispatched=False)
        fallback = await two.acquire("gemini", "gemini:3.8-flash", 20)
        await two.finish(fallback, 20, 20, dispatched=True)
        with pytest.raises(RateLimitExceeded):
            await one.acquire("gemini", "gemini:3.6-flash", 20)

        for window in failed.windows:
            await first.zadd(window.key, {failed.reservation: 0})
        recovered = await two.acquire("gemini", "gemini:hydrogen", 20)
        await two.finish(recovered, 20, 20, dispatched=True)
