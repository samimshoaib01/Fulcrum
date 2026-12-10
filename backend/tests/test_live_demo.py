import asyncio
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from redis.asyncio import Redis
from sqlalchemy import select

from fulcrum.config import Settings
from fulcrum.execution.limits import RateLimitExceeded
from fulcrum.main import create_app
from fulcrum.rate_limits import RateLimits, RedisRateLimiter
from fulcrum.workspaces.api import COOKIE
from fulcrum.workspaces.migration import migrate
from fulcrum.workspaces.store import demo_workspaces, workspaces

from test_experiments import CONFIG
from test_rate_limits import _settings, redis_url
from test_workspace_isolation import PASSWORD, PROMPT, REPORT, RULES, VERIFIED, login, member, workspace
from test_workspace_keys import _auth, _issue


def _open(client):
    response = client.post("/auth/demo", headers=VERIFIED).raise_for_status()
    assert "HttpOnly" in response.headers["Set-Cookie"]
    assert "Secure" in response.headers["Set-Cookie"]
    assert "SameSite=strict" in response.headers["Set-Cookie"]
    assert "Max-Age=7200" in response.headers["Set-Cookie"]
    assert response.headers["Cache-Control"] == "no-store"
    row = response.json()
    assert (row["role"], row["demo"]) == ("owner", True)
    assert client.get("/auth/workspaces").raise_for_status().json() == [row]
    return row["id"]


def test_demo_owns_its_features_and_cannot_access_existing_statistics(tmp_path, redis_url):
    settings = _settings(tmp_path, redis_url, demo_enabled=True)
    app = create_app(settings)
    with ExitStack() as stack:
        admin, first, second = [
            stack.enter_context(TestClient(instance, base_url="https://testserver"))
            for instance in (app, create_app(settings), create_app(settings))
        ]
        migrate(app.state.database_engine)
        app.state.access_store.create_user("personal-admin", PASSWORD)
        login(admin, "personal-admin").raise_for_status()
        private_id = workspace(admin, "Existing workspace")
        private = f"/workspaces/{private_id}"
        benchmark = admin.post(private + "/benchmarks", headers=VERIFIED, json=REPORT).raise_for_status().json()
        result = admin.post(private + "/routing/generate", headers=VERIFIED, json={"prompt": PROMPT}).raise_for_status().json()
        assert admin.post("/auth/demo", headers=VERIFIED).status_code == 409
        assert admin.get(private + "/members").json()[0]["username"] == "personal-admin"

        assert first.get("/auth/demo").json() == {"enabled": True}
        assert first.post("/auth/demo").status_code == 403
        demo_id, other_id = _open(first), _open(second)
        assert demo_id != other_id
        base = f"/workspaces/{demo_id}"
        other = f"/workspaces/{other_id}"
        assert first.post("/auth/workspaces", headers=VERIFIED, json={"name": "Extra"}).status_code == 403
        for path in ("/benchmarks", "/routing/requests", "/members", "/api-keys", "/overview/traffic"):
            assert first.get(private + path).status_code == 404
            assert first.get(other + path).status_code == 404

        for path, body in [
            ("/routing/rule-sets", RULES), ("/billing/profiles", {"daily_budget_usd": "1"}),
            ("/experiments", CONFIG), ("/benchmarks", REPORT),
        ]:
            assert first.post(base + path, headers=VERIFIED, json=body).status_code == 201
            assert second.get(other + path).json() == []

        rows = first.get(base + "/members").raise_for_status().json()
        sample = next(row["username"] for row in rows if row["role"] == "viewer")
        assert member(first, demo_id, sample, "admin").status_code == 204
        assert member(first, demo_id, sample, None).status_code == 204
        assert member(first, demo_id, sample, "member").status_code == 204
        assert member(first, demo_id, "personal-admin", "admin").status_code == 404
        assert member(admin, private_id, sample, "admin").status_code == 404
        assert login(second, sample).status_code == 401

        key = _issue(first, base, ["generate", "models:read"])
        key_id = key["key"]["id"]
        rotated = first.post(base + f"/api-keys/{key_id}/rotate", headers=VERIFIED,
                             json={"version": key["key"]["version"]}).raise_for_status().json()
        assert first.get(base + "/v1/models", headers=_auth(key["secret"])).status_code == 401
        assert first.get(base + "/v1/models", headers=_auth(rotated["secret"])).status_code == 200
        assert first.get(private + "/v1/models", headers=_auth(rotated["secret"])).status_code == 401
        assert first.post(base + "/v1/chat/completions", headers=_auth(rotated["secret"]), json={
            "model": "fulcrum-auto", "messages": [{"role": "user", "content": PROMPT}],
        }).status_code == 200

        first.post("/auth/logout", headers=VERIFIED).raise_for_status()
        assert first.get(base + "/v1/models", headers=_auth(rotated["secret"])).status_code == 401
        with app.state.database_engine.begin() as connection:
            connection.execute(demo_workspaces.update().where(demo_workspaces.c.workspace_id == demo_id).values(
                expires_at=datetime.now(timezone.utc) - timedelta(hours=2),
            ))
        _open(first)
        with app.state.database_engine.connect() as connection:
            ids = set(connection.scalars(select(workspaces.c.id)))
        assert demo_id not in ids and {other_id, private_id} <= ids
        assert admin.get(private + f"/benchmarks/{benchmark['id']}").status_code == 200
        assert admin.get(private + f"/routing/requests/{result['request_id']}").status_code == 200


def test_demo_and_personal_generation_share_provider_limits(tmp_path, redis_url):
    settings = _settings(
        tmp_path, redis_url, demo_enabled=True,
        provider_quotas={"mock": {"requests_per_day": 1}},
    )
    with TestClient(create_app(settings), base_url="https://testserver") as client:
        migrate(client.app.state.database_engine)
        demo_id = _open(client)
        response = client.post(f"/workspaces/{demo_id}/routing/generate", headers=VERIFIED, json={"prompt": PROMPT})
        assert response.raise_for_status().json()["execution"]["status"] == "completed"
        client.app.state.access_store.create_user("quota-admin", PASSWORD)
        login(client, "quota-admin").raise_for_status()
        base = f"/workspaces/{workspace(client, 'Regular workspace')}"
        response = client.post(base + "/routing/generate", headers=VERIFIED, json={"prompt": PROMPT})
        execution = response.json()["execution"]
        assert execution["status"] == "failed"
        assert all(attempt["error"]["kind"] == "provider_quota_exceeded" for attempt in execution["attempts"])


def test_demo_opt_in_and_redis_outage(tmp_path):
    with pytest.raises(ValueError, match="requires Redis"):
        Settings(_env_file=None, demo_enabled=True)
    settings = _settings(tmp_path, f"unix://{tmp_path}/missing.sock", demo_enabled=True)
    with TestClient(create_app(settings), base_url="https://testserver") as client:
        migrate(client.app.state.database_engine)
        response = client.post("/auth/demo", headers=VERIFIED)
        assert response.status_code == 503
        assert COOKIE not in client.cookies
        with client.app.state.database_engine.connect() as connection:
            assert connection.execute(select(demo_workspaces)).first() is None


@pytest.mark.anyio
async def test_public_demo_rate_limits_are_shared_without_spending_login_quota(redis_url):
    namespace = f"fulcrum:demo-test:{uuid4().hex}"
    async with Redis.from_url(redis_url) as first, Redis.from_url(redis_url) as second:
        limiters = [RedisRateLimiter(client, RateLimits(60, 60, 1000, 1000), namespace)
                    for client in (first, second)]
        results = await asyncio.gather(
            *(limiters[i % 2].admit_demo("sign-in") for i in range(12)), return_exceptions=True,
        )
        assert sum(isinstance(result, RateLimitExceeded) for result in results) == 9
        results = await asyncio.gather(
            *(limiters[i % 2].admit_demo("generation") for i in range(12)), return_exceptions=True,
        )
        assert sum(isinstance(result, RateLimitExceeded) for result in results) == 8
        await limiters[0].admit_login("personal-admin")
