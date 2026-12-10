import asyncio
import os
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from redis.asyncio import Redis

from fulcrum.config import Settings
from fulcrum.execution.limits import RateLimitExceeded
from fulcrum.main import create_app
from fulcrum.model_catalog import Provider
from fulcrum.providers.types import ErrorKind, ProviderError
from fulcrum.rate_limits import RateLimits, RedisRateLimiter
from fulcrum.workspaces.api import COOKIE
from fulcrum.workspaces.migration import migrate

from test_workspace_isolation import PASSWORD, PROMPT, VERIFIED, login, workspace
from test_workspace_keys import _auth, _issue


@pytest.fixture
def redis_url():
    url = os.environ.get("FULCRUM_TEST_REDIS_URL")
    if not url:
        pytest.skip("Set FULCRUM_TEST_REDIS_URL to run against Redis.")
    return url


def _settings(tmp_path, url, **limits):
    return Settings(
        _env_file=None, database_url=f"sqlite:///{tmp_path / 'rate.db'}", redis_url=url,
        rate_limit_namespace=f"fulcrum:test:{uuid4().hex}", **limits,
    )


def _admin(client):
    migrate(client.app.state.database_engine)
    client.app.state.access_store.create_user("owner", PASSWORD)
    login(client, "owner").raise_for_status()
    return f"/workspaces/{workspace(client, 'Primary')}"


@pytest.mark.anyio
async def test_atomic_concurrency_and_independent_workspaces(redis_url):
    limits = RateLimits(workspace_requests=9, caller_requests=6, workspace_tokens=500, caller_tokens=300)
    namespace = f"fulcrum:test:{uuid4().hex}"
    async with Redis.from_url(redis_url) as first, Redis.from_url(redis_url) as second:
        limiter_a = RedisRateLimiter(first, limits, namespace)
        limiter_b = RedisRateLimiter(second, limits, namespace)
        callers = [limiter_a.for_caller("a", "key:one"), limiter_b.for_caller("a", "key:two")]

        async def concurrent_request(i):
            try:
                await callers[i % 2].request()
                return True
            except RateLimitExceeded as error:
                assert 1 <= error.retry_after <= 60
                return False

        admitted = await asyncio.gather(*(concurrent_request(i) for i in range(40)))
        assert sum(admitted) == 9
        assert sum(admitted[::2]) <= 6
        assert sum(admitted[1::2]) <= 6
        await limiter_b.for_caller("b", "key:one").request()


@pytest.mark.anyio
async def test_token_reconciliation_charges_overage_and_is_idempotent(redis_url):
    namespace = f"fulcrum:test:{uuid4().hex}"
    async with Redis.from_url(redis_url) as redis:
        limiter = RedisRateLimiter(redis, RateLimits(10, 10, 100, 70), namespace)
        one = limiter.for_caller("a", "key:one")
        two = limiter.for_caller("a", "key:two")
        first = await one.reserve(60)
        await one.settle(first, 60, 35)
        await one.settle(first, 60, 0)
        with pytest.raises(RateLimitExceeded):
            await two.reserve(70)
        second = await two.reserve(65)
        assert first != second
        await two.settle(second, 65, 68)
        with pytest.raises(RateLimitExceeded):
            await one.reserve(1)
        key = f"{namespace}:bucket:v2:{{a}}:workspace:tpm"
        assert int(await redis.hget(key, "balance")) < 0
        before = await redis.hget(key, "balance")
        await two.settle(second, 65, 0)
        assert await redis.hget(key, "balance") == before


@pytest.mark.anyio
async def test_bucket_refills_gradually_and_rejects_both_scopes_atomically(redis_url):
    namespace = f"fulcrum:test:{uuid4().hex}"
    async with Redis.from_url(redis_url) as redis:
        limiter = RedisRateLimiter(redis, RateLimits(12, 12, 120, 120, caller_request_burst=1), namespace)
        one = limiter.for_caller("a", "key:one")
        two = limiter.for_caller("a", "key:two")
        await one.request()
        with pytest.raises(RateLimitExceeded) as denied:
            await one.request()
        assert 1 <= denied.value.retry_after <= 5
        workspace_key = f"{namespace}:bucket:v2:{{a}}:workspace:rpm"
        assert int(await redis.hget(workspace_key, "balance")) == 11 * 60_000
        key = f"{namespace}:bucket:v2:{{a}}:key:one:rpm"
        seconds, micros = await redis.time()
        await redis.hset(key, "updated", seconds * 1000 + micros // 1000 - 5000)
        await one.request()
        with pytest.raises(RateLimitExceeded):
            await one.request()
        await two.request()


def test_http_request_limits_apply_to_sessions_and_keys_and_survive_rotation(tmp_path, redis_url):
    settings = _settings(tmp_path, redis_url, workspace_requests_per_minute=4, caller_requests_per_minute=2)
    with TestClient(create_app(settings), base_url="https://testserver") as client:
        home = _admin(client)
        other = f"/workspaces/{workspace(client, 'Secondary')}"
        key = _issue(client, home, ["models:read"])
        path = home + "/models"
        for _ in range(2):
            assert client.get(path, headers=_auth(key["secret"])).status_code == 200
        rotate_path = f"{home}/api-keys/{key['key']['id']}/rotate"
        rotated = client.post(rotate_path, headers=VERIFIED, json={"version": 1}).raise_for_status().json()
        blocked_key = client.get(path, headers=_auth(rotated["secret"]))
        assert blocked_key.status_code == 429 and 1 <= int(blocked_key.headers["Retry-After"]) <= 60

        for _ in range(2):
            assert client.get(path).status_code == 200
        shared_key = _issue(client, home, ["models:read"])
        assert client.get(path, headers=_auth(shared_key["secret"])).status_code == 429
        assert client.get(other + "/models").status_code == 200


def test_generation_reconciles_tokens_and_rejects_an_oversized_attempt(tmp_path, redis_url):
    settings = _settings(tmp_path, redis_url, caller_tokens_per_minute=60, workspace_tokens_per_minute=60)
    with TestClient(create_app(settings), base_url="https://testserver") as client:
        home = _admin(client)
        auth = _auth(_issue(client, home)["secret"])
        generate = home + "/routing/generate"
        for _ in range(2):
            run = client.post(generate, headers=auth, json={"prompt": PROMPT, "max_output_tokens": 30})
            assert run.status_code == 200 and run.json()["execution"]["status"] == "completed"
        denied = client.post(generate, headers=auth, json={"prompt": PROMPT, "input_tokens": 0, "max_output_tokens": 60})
        assert denied.status_code == 429 and "Retry-After" not in denied.headers
        assert denied.json()["execution"]["error"]["kind"] == "token_limit_exceeded"
        assert denied.json()["execution"]["attempts"][0]["status"] == "skipped"


def test_an_unknown_usage_failure_consumes_quota_before_a_retry(tmp_path, redis_url, monkeypatch):
    class Unavailable:
        capabilities = frozenset()
        calls = 0

        async def generate(self, request):
            self.calls += 1
            raise ProviderError(ErrorKind.UNAVAILABLE)

    upstream = Unavailable()
    monkeypatch.setattr("fulcrum.main.make_providers", lambda *_: {Provider.MOCK: upstream})
    settings = _settings(
        tmp_path, redis_url, caller_tokens_per_minute=40, workspace_tokens_per_minute=40,
        generation_initial_backoff_seconds=0, generation_max_backoff_seconds=0,
    )
    with TestClient(create_app(settings), base_url="https://testserver") as client:
        home = _admin(client)
        profile = client.post(home + "/billing/profiles", headers=VERIFIED, json={}).raise_for_status().json()
        auth = _auth(_issue(client, home)["secret"])
        result = client.post(home + "/routing/generate", headers=auth, json={
            "prompt": PROMPT, "max_output_tokens": 20, "billing_profile_id": profile["id"],
        })
        assert result.status_code == 429 and 1 <= int(result.headers["Retry-After"]) <= 60
        attempts = result.json()["execution"]["attempts"]
        assert len(attempts) == 2 and attempts[0]["status"] == "failed"
        assert attempts[1]["error"]["kind"] == "token_limit_exceeded"
        assert upstream.calls == 1
        assert client.get(home + f"/billing/profiles/{profile['id']}/usage").json()["daily"]["attempts"] == 1


def test_redis_outage_fails_closed_but_key_revocation_stays_available(tmp_path):
    settings = _settings(tmp_path, f"unix://{tmp_path}/missing.sock")
    with TestClient(create_app(settings), base_url="https://testserver") as client:
        migrate(client.app.state.database_engine)
        store = client.app.state.access_store
        store.create_user("owner", PASSWORD)
        client.cookies.set(COOKIE, store.start_session("owner", PASSWORD))
        assert login(client, "owner").status_code == 503
        home = f"/workspaces/{workspace(client, 'Existing session')}"
        key = _issue(client, home)
        assert client.post(home + "/routing/generate", headers=_auth(key["secret"]), json={"prompt": PROMPT}).status_code == 503
        assert client.delete(home + f"/api-keys/{key['key']['id']}", headers=VERIFIED).status_code == 204
        assert client.post(home + "/routing/generate", headers=_auth(key["secret"]), json={"prompt": PROMPT}).status_code == 401


def test_openai_compatible_limits_return_json_errors_before_sse(tmp_path, redis_url):
    settings = _settings(tmp_path, redis_url, caller_requests_per_minute=2, caller_tokens_per_minute=40)
    with TestClient(create_app(settings), base_url="https://testserver") as client:
        home = _admin(client)
        auth = _auth(_issue(client, home)["secret"])
        endpoint = home + "/v1/chat/completions"
        body = {"model": "mock:fast", "messages": [{"role": "user", "content": PROMPT}], "stream": True}
        token_limit = client.post(endpoint, headers=auth, json={**body, "max_tokens": 60})
        assert token_limit.status_code == 429
        assert token_limit.json()["error"]["code"] == "token_limit_exceeded"
        ok = client.post(endpoint, headers=auth, json={**body, "max_tokens": 8})
        assert ok.status_code == 200 and "data: [DONE]" in ok.text
        request_limit = client.post(endpoint, headers=auth, json={**body, "max_tokens": 8})
        assert request_limit.status_code == 429 and "retry-after" in request_limit.headers
        assert request_limit.json()["error"]["type"] == "rate_limit_error"

def test_login_limits_are_shared_across_workers_and_normalize_usernames(tmp_path, redis_url):
    settings = _settings(tmp_path, redis_url, login_attempts_per_minute=2)
    with TestClient(create_app(settings), base_url="https://testserver") as first, TestClient(
        create_app(settings), base_url="https://testserver",
    ) as second:
        migrate(first.app.state.database_engine)
        store = first.app.state.access_store
        store.create_user("owner", PASSWORD)
        store.create_user("another", PASSWORD)
        assert login(first, "owner", "incorrect").status_code == 401
        assert login(second, " Owner ", "incorrect").status_code == 401
        blocked = login(first, "OWNER")
        assert blocked.status_code == 429
        assert 1 <= int(blocked.headers["Retry-After"]) <= 60
        assert login(second, "another").status_code == 204
