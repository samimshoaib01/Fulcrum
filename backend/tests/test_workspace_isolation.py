import asyncio
from contextlib import ExitStack
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import update
from sqlalchemy.exc import IntegrityError

from fulcrum.config import Settings
from fulcrum.main import create_app
from fulcrum.overview.api import _events
from fulcrum.storage.experiment_tables import exposures
from fulcrum.workspaces.api import COOKIE
from fulcrum.workspaces.migration import migrate
from fulcrum.workspaces.store import sessions

from test_experiments import CONFIG, PROMPT


PASSWORD = "workspace-testing-only"
VERIFIED = {"X-Fulcrum-Request": "1"}
RULES = {"rules": [{"id": "private", "action": {"type": "force_model", "model_id": "mock:fast"}}]}
REPORT = {
    "benchmark": "routerbench", "execution": "replay", "case_count": 1, "seed": 42,
    "case_fingerprint_sha256": "a" * 64,
    "models": {"mock:fast": {"provider": "mock", "provider_model": "mock-fast"}},
    "summaries": [{"arm": "router:balanced", "cases": 1, "pass_rate": 1, "mean_score": 1,
                   "cost_coverage": 1, "known_cost_usd": "0", "p95_latency_ms": None}],
}


def login(client, username, password=PASSWORD):
    return client.post("/auth/login", headers=VERIFIED, json={"username": username, "password": password})


def workspace(client, name):
    return client.post("/auth/workspaces", headers=VERIFIED, json={"name": name}).raise_for_status().json()["id"]


def member(client, space, username, role):
    return client.put(f"/workspaces/{space}/members", headers=VERIFIED, json={"username": username, "role": role})


@pytest.fixture
def users(tmp_path):
    app = create_app(Settings(_env_file=None, database_url=f"sqlite:///{tmp_path / 'workspaces.db'}"))
    with ExitStack() as stack:
        clients = [stack.enter_context(TestClient(app, base_url="https://testserver")) for _ in range(3)]
        migrate(app.state.database_engine)
        for client, name in zip(clients, ("alice", "bob", "casey"), strict=True):
            app.state.access_store.create_user(name, PASSWORD)
            login(client, name).raise_for_status()
        yield app, *clients


def test_session_is_required_expiring_and_revocable(users):
    app, alice, bob, casey = users
    a = workspace(alice, "Alice")
    path = f"/workspaces/{a}/routing/requests"
    assert alice.get(path).status_code == 200
    assert bob.get(path).status_code == 404
    assert bob.get(f"/workspaces/{uuid4()}/routing/requests").status_code == 404
    assert bob.get("/routing/requests").status_code == 404
    assert bob.get("/auth/workspaces").json() == []

    wrong = login(casey, "alice", "wrong password")
    assert wrong.status_code == 401
    replacement = login(casey, "alice").raise_for_status()
    header = replacement.headers["set-cookie"].lower()
    assert "httponly" in header and "secure" in header and "samesite=strict" in header
    replay = casey.cookies.get(COOKIE)
    assert casey.post("/auth/logout").status_code == 403
    casey.post("/auth/logout", headers=VERIFIED).raise_for_status()
    casey.cookies.set(COOKIE, replay)
    assert casey.get(path).status_code == 401
    assert casey.get(f"/workspaces/{a}/overview/live").status_code == 401

    from datetime import datetime, timedelta, timezone
    with app.state.database_engine.begin() as connection:
        connection.execute(update(sessions).values(expires_at=datetime.now(timezone.utc) - timedelta(seconds=1)))
    assert alice.get(path).status_code == 401


def test_roles_are_per_workspace_and_membership_changes_apply_to_existing_sessions(users):
    _, alice, bob, casey = users
    a, b = workspace(alice, "Alice"), workspace(bob, "Bob")
    home = f"/workspaces/{a}"
    assert member(alice, a, "bob", "viewer").status_code == 204
    assert {row["role"] for row in bob.get("/auth/workspaces").json()} == {"owner", "viewer"}
    assert bob.get(f"{home}/routing/requests").status_code == 200
    assert bob.post(f"{home}/routing/generate", headers=VERIFIED, json={"prompt": PROMPT}).status_code == 403
    assert bob.get(f"{home}/members").status_code == 403
    assert member(bob, a, "casey", "admin").status_code == 403
    assert bob.post(f"/workspaces/{b}/routing/generate", headers=VERIFIED, json={"prompt": PROMPT}).status_code == 200

    assert member(alice, a, "bob", "member").status_code == 204
    assert bob.post(f"{home}/routing/generate", json={"prompt": PROMPT}).status_code == 403
    assert bob.post(f"{home}/routing/generate", headers=VERIFIED, json={"prompt": PROMPT}).status_code == 200
    for path, body in [("/routing/rule-sets", RULES), ("/billing/profiles", {}), ("/experiments", CONFIG), ("/benchmarks", REPORT)]:
        assert bob.post(home + path, headers=VERIFIED, json=body).status_code == 403

    assert member(alice, a, "bob", "admin").status_code == 204
    assert bob.post(f"{home}/routing/rule-sets", headers=VERIFIED, json=RULES).status_code == 201
    assert member(bob, a, "casey", "member").status_code == 403
    assert member(alice, a, "alice", None).status_code == 404
    assert member(alice, a, "casey", "owner").status_code == 422
    assert member(alice, a, "bob", None).status_code == 204
    assert bob.get(f"{home}/routing/requests").status_code == 404
    assert casey.get(f"{home}/overview/live").status_code == 404


def test_resources_and_live_views_are_isolated_even_with_known_ids(users, monkeypatch):
    app, alice, bob, _ = users
    a, b = workspace(alice, "Alice"), workspace(bob, "Bob")
    home, other = f"/workspaces/{a}", f"/workspaces/{b}"

    def create(path, body):
        return alice.post(home + path, headers=VERIFIED, json=body).raise_for_status().json()

    rule = create("/routing/rule-sets", RULES)["id"]
    profile = create("/billing/profiles", {"daily_budget_usd": "1"})["id"]
    exp = create("/experiments", CONFIG)["id"]
    benchmark = create("/benchmarks", REPORT)["id"]
    subject = str(uuid4())
    request = create("/routing/generate", {
        "prompt": PROMPT, "rule_set_id": rule, "billing_profile_id": profile,
        "experiment_id": exp, "experiment_subject_id": subject,
    })["request_id"]
    alice.put(f"{home}/routing/requests/{request}/feedback", headers=VERIFIED,
              json={"rating": "positive"}).raise_for_status()
    alice.put(f"{home}/experiments/{exp}/requests/{request}/grade", headers=VERIFIED,
              json={"passed": True}).raise_for_status()

    for path in [f"/routing/rule-sets/{rule}", f"/billing/profiles/{profile}", f"/billing/profiles/{profile}/usage",
                 f"/experiments/{exp}/results", f"/routing/requests/{request}", f"/benchmarks/{benchmark}"]:
        assert bob.get(other + path).status_code == 404, path
    for path, body in [
        (f"/routing/rule-sets/{rule}", RULES), (f"/billing/profiles/{profile}", {}),
        (f"/experiments/{exp}/stop", None), (f"/routing/requests/{request}/feedback", {"rating": "negative"}),
        (f"/experiments/{exp}/requests/{request}/grade", {"passed": False}),
    ]:
        assert bob.put(other + path, headers=VERIFIED, json=body).status_code == 404, path
    for override in [{"rule_set_id": rule}, {"billing_profile_id": profile},
                     {"experiment_id": exp, "experiment_subject_id": subject}]:
        assert bob.post(other + "/routing/generate", headers=VERIFIED,
                        json={"prompt": PROMPT, **override}).status_code == 404
    for path in ["/routing/rule-sets", "/billing/profiles", "/experiments", "/benchmarks"]:
        assert bob.get(other + path).json() == [], path
    assert bob.get(other + "/routing/requests").json()["items"] == []
    assert bob.get(other + "/routing/requests", params={"before": request}).status_code == 404
    for format in ("csv", "json"):
        export = "/routing/requests/export"
        assert request in alice.get(home + export, params={"format": format}).text
        assert request not in bob.get(other + export, params={"format": format}).text
    assert bob.get(other + "/overview/traffic").json()["served_models"] == []
    assert alice.get(home + "/overview/traffic").json()["served_models"][0]["requests"] == 1
    assert all(model["feedback"]["positive"] == 0 for model in bob.get(other + "/models").json()["models"])
    assert sum(model["feedback"]["positive"] for model in alice.get(home + "/models").json()["models"]) == 1
    assert bob.get(other + "/routing/provider-health").json() != alice.get(home + "/routing/provider-health").json()

    async def initial_frames(*args):
        generator = _events(*args)
        try:
            for _ in range(3):
                yield await anext(generator)
        finally:
            await generator.aclose()

    monkeypatch.setattr("fulcrum.overview.api._events", initial_frames)
    assert request in alice.get(home + "/overview/live").raise_for_status().text
    assert request not in bob.get(other + "/overview/live").raise_for_status().text

    with pytest.raises(IntegrityError), app.state.database_engine.begin() as connection:
        connection.execute(exposures.update().where(exposures.c.request_id == request).values(workspace_id=b))


def test_open_stream_rechecks_membership_before_emitting_more_data(users, monkeypatch):
    app, alice, bob, _ = users
    a = workspace(alice, "Alice")
    member(alice, a, "bob", "viewer").raise_for_status()
    actor = app.state.access_store.session_user(alice.cookies.get(COOKIE))

    async def revoke_after_snapshot(*args):
        generator = _events(*args)
        try:
            yield await anext(generator)
            read = await anext(generator)
            assert read.startswith("event: snapshot")
            yield read
            yield await anext(generator)  # Traffic from the same iteration.
            assert app.state.access_store.set_member(a, actor, "bob", None)
            with pytest.raises(StopAsyncIteration):
                await asyncio.wait_for(anext(generator), 4)
        finally:
            await generator.aclose()

    monkeypatch.setattr("fulcrum.overview.api._events", revoke_after_snapshot)
    assert "event: snapshot" in bob.get(f"/workspaces/{a}/overview/live").raise_for_status().text
    assert bob.get(f"/workspaces/{a}/overview/live").status_code == 404
