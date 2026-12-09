from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from threading import Barrier, Event
from uuid import uuid4

import anyio
import pytest
from fastapi.testclient import TestClient

from fulcrum.billing.types import BillingSettings
from fulcrum.config import Settings
from fulcrum.main import create_app
from fulcrum.model_catalog import Provider, load_model_catalog
from fulcrum.providers.types import ErrorKind, GenerationResult, ProviderError, TokenUsage
from fulcrum.storage.billing import BillingStore
from fulcrum.storage.database import make_engine


REQUEST = {"prompt": "What is the capital of France?", "max_output_tokens": 12}
ANSWER = GenerationResult("Paris", "stop", TokenUsage(8, 4, 12))


@pytest.fixture
def settings(tmp_path):
    path = tmp_path / "models.toml"
    models = []
    for label, price, quality, enabled in (
        ("cheap", 1, 0.95, "true"), ("premium", 4, 0.8, "true"), ("tiny", 8, 0.8, "false"),
    ):
        models.append(f'''
[models."mock:{label}"]
provider = "mock"
provider_model = "{label}"
enabled = {enabled}
context_window_tokens = {4096 if enabled == "true" else 6}
max_output_tokens = {1024 if enabled == "true" else 4}
input_usd_per_million_tokens = "{price}"
output_usd_per_million_tokens = "{price}"
estimated_p95_latency_ms = 10
quality.factual = {{ default = {quality} }}
''')
    path.write_text("".join(models))
    return Settings(
        _env_file=None, model_catalog_path=path, database_url=f"sqlite:///{tmp_path / 'billing.db'}",
        routing_available_providers={"mock"}, ollama_model="", routing_exploration_rate=0,
        generation_initial_backoff_seconds=0, generation_max_backoff_seconds=0,
    )


class ProviderStub:
    capabilities = frozenset()

    def __init__(self, *outcomes):
        self.outcomes = iter(outcomes)
        self.models = []

    async def generate(self, request):
        self.models.append(request.model)
        outcome = next(self.outcomes, ANSWER)
        if isinstance(outcome, ProviderError):
            raise outcome
        return outcome


def _provider(monkeypatch, *outcomes):
    stub = ProviderStub(*outcomes)
    monkeypatch.setattr("fulcrum.main.make_providers", lambda *_: {Provider.MOCK: stub})
    return stub


def _profile(client, **kwargs):
    return client.post("/billing/profiles", json=kwargs).raise_for_status().json()["id"]


def _generate(client, profile, **kwargs):
    return client.post("/routing/generate", json={**REQUEST, "billing_profile_id": profile, **kwargs})


def _usage(client, profile, **query):
    return client.get(f"/billing/profiles/{profile}/usage", params=query).raise_for_status().json()


@pytest.mark.parametrize(("daily", "monthly", "blocked"), [
    ("0.00003", "0.001", ["daily"]),
    ("0.001", "0.00003", ["monthly"]),
    ("0.00003", "0.00003", ["daily", "monthly"]),
])
def test_period_budgets_block_attempts_and_report_resets(settings, monkeypatch, daily, monthly, blocked):
    provider = _provider(monkeypatch)
    with TestClient(create_app(settings)) as client:
        profile = _profile(client, daily_budget_usd=daily, monthly_budget_usd=monthly)
        _generate(client, profile).raise_for_status()
        response = _generate(client, profile, input_tokens=0)
        assert response.status_code == 429
        attempts = response.json()["execution"]["attempts"]
        assert [limit["period"] for limit in attempts[0]["budget_limits"]] == blocked
        usage = _usage(client, profile)
        for limit in attempts[0]["budget_limits"]:
            period = usage[limit["period"]]
            assert limit["resets_at"] == period["resets_at"]
            assert Decimal(period["remaining_usd"]) == Decimal("0.000018")
        assert Decimal(usage["daily"]["spent_usd"]) == Decimal("0.000012")
        assert usage["daily"]["attempts"] == 1
    assert provider.models == ["cheap"]


def test_simultaneous_requests_share_reservations_across_backend_instances(settings, monkeypatch):
    entered, release = Event(), Event()

    class WaitingProvider(ProviderStub):
        async def generate(self, request):
            self.models.append(request.model)
            entered.set()
            if not await anyio.to_thread.run_sync(release.wait, 8):
                pytest.fail("Test did not release the first provider call")
            return ANSWER

    provider = WaitingProvider()
    monkeypatch.setattr("fulcrum.main.make_providers", lambda *_: {Provider.MOCK: provider})
    with TestClient(create_app(settings)) as first, TestClient(create_app(settings)) as second:
        profile = _profile(first, daily_budget_usd="0.00002", monthly_budget_usd="0.00002")
        with ThreadPoolExecutor() as pool:
            future = pool.submit(_generate, first, profile)
            try:
                assert entered.wait(4)
                usage = _usage(second, profile)["daily"]
                assert Decimal(usage["pending_usd"]) == Decimal("0.00002")
                assert Decimal(usage["remaining_usd"]) == 0
                assert _generate(second, profile).status_code == 429
            finally:
                release.set()
            future.result(timeout=4).raise_for_status()
        usage = _usage(second, profile)["daily"]
        assert Decimal(usage["pending_usd"]) == 0
        assert Decimal(usage["remaining_usd"]) == Decimal("0.000008")
    assert provider.models == ["cheap"]


def test_savings_use_all_retry_and_fallback_spend_and_support_a_model_override(settings, monkeypatch):
    provider = _provider(
        monkeypatch, ProviderError(ErrorKind.UNAVAILABLE, usage=TokenUsage(3, 0, 3)),
        ProviderError(ErrorKind.MODEL_UNAVAILABLE, usage=TokenUsage(2, 0, 2)), ANSWER,
    )
    with TestClient(create_app(settings)) as client:
        profile = _profile(client, baseline_model_id="mock:premium")
        response = _generate(client, profile).raise_for_status().json()
        assert response["execution"]["served_model_id"] == "mock:premium"
        usage = _usage(client, profile)["monthly"]
        assert Decimal(usage["spent_usd"]) == Decimal("0.000053")
        assert Decimal(usage["baseline_cost_usd"]) == Decimal("0.000048")
        assert Decimal(usage["estimated_savings_usd"]) == Decimal("-0.000005")
        assert usage["compared_requests"] == 1
        assert [(row["model_id"], row["attempts"]) for row in usage["models"]] == [
            ("mock:cheap", 2), ("mock:premium", 1),
        ]
        alternative = _usage(client, profile, comparison_model_id="mock:cheap")
        assert Decimal(alternative["monthly"]["estimated_savings_usd"]) == Decimal("-0.000041")
        assert alternative["profile"]["baseline_model_id"] == "mock:premium"
        incompatible = _usage(client, profile, comparison_model_id="mock:tiny")["monthly"]
        assert incompatible["compared_requests"] == 0
        assert incompatible["excluded_requests"] == 1
    assert provider.models == ["cheap", "cheap", "premium"]


def test_two_transactions_cannot_reserve_the_same_balance(settings):
    catalog = load_model_catalog(settings=settings)
    engines = [make_engine(settings.database_url) for _ in range(2)]
    try:
        stores = [BillingStore(engine, catalog) for engine in engines]
        profile = stores[0].save(BillingSettings(daily_budget_usd="0.1")).id
        assert stores[1].get(profile).id == profile
        start = Barrier(2)

        def try_reserve(store):
            start.wait(timeout=4)
            return store.reserve(profile, uuid4(), "mock:cheap", Decimal("0.1"), ())

        with ThreadPoolExecutor(max_workers=2) as pool:
            reservations = list(pool.map(try_reserve, stores))
        assert sum(item.id is not None for item in reservations) == 1
        assert sum(bool(item.blocked_by) for item in reservations) == 1
    finally:
        for engine in engines:
            engine.dispose()


def test_unreported_usage_keeps_reservations_and_blocks_retry_and_fallback(settings, monkeypatch):
    provider = _provider(monkeypatch, ProviderError(ErrorKind.UNAVAILABLE))
    with TestClient(create_app(settings)) as client:
        profile = _profile(client, daily_budget_usd="0.00002", baseline_model_id="mock:premium")
        response = _generate(client, profile)
        assert response.status_code == 429
        assert len(response.json()["execution"]["attempts"]) == 3
        usage = _usage(client, profile)["daily"]
        assert Decimal(usage["spent_usd"]) == 0
        assert Decimal(usage["pending_usd"]) == Decimal("0.00002")
        assert usage["pending_attempts"] == 1
        assert usage["compared_requests"] == 0
    assert provider.models == ["cheap"]


def test_reported_overage_is_recorded_and_blocks_further_paid_attempts(settings, monkeypatch):
    provider = _provider(monkeypatch, GenerationResult("Paris", "stop", TokenUsage(21, 4, 25)))
    with TestClient(create_app(settings)) as client:
        profile = _profile(client, daily_budget_usd="0.00002")
        _generate(client, profile).raise_for_status()
        usage = _usage(client, profile)["daily"]
        assert Decimal(usage["spent_usd"]) == Decimal("0.000025")
        assert Decimal(usage["remaining_usd"]) == 0
        assert Decimal(usage["pending_usd"]) == 0
        assert _generate(client, profile).status_code == 429
    assert provider.models == ["cheap"]


def test_budget_falls_back_to_an_affordable_candidate(settings, monkeypatch):
    provider = _provider(monkeypatch)
    with TestClient(create_app(settings)) as client:
        profile = _profile(client, daily_budget_usd="0.00005", baseline_model_id="mock:premium")
        rules = {"rules": [{"id": "premium-first", "action": {
            "type": "prefer_model", "model_id": "mock:premium", "boost": 1,
        }}]}
        rule_set = client.post("/routing/rule-sets", json=rules).raise_for_status().json()
        response = _generate(client, profile, rule_set_id=rule_set["id"]).raise_for_status().json()
        assert response["routing"]["decision"]["selected_model_id"] == "mock:premium"
        assert response["execution"]["served_model_id"] == "mock:cheap"
        assert Decimal(_usage(client, profile)["daily"]["estimated_savings_usd"]) == Decimal("0.000036")
    assert provider.models == ["cheap"]


def test_profile_validation_and_edits_persist(settings):
    with TestClient(create_app(settings)) as client:
        profile = _profile(client)
        assert client.post("/billing/profiles", json={"timezone": "missing"}).status_code == 422
        assert client.post("/billing/profiles", json={"monthly_budget_usd": "-1"}).status_code == 422
        assert client.post("/billing/profiles", json={"baseline_model_id": "unknown"}).status_code == 422
        assert _generate(client, str(uuid4())).status_code == 404
        assert client.get("/billing/models").json() == ["mock:cheap", "mock:premium", "mock:tiny"]
        client.put(f"/billing/profiles/{profile}", json={
            "daily_budget_usd": "1.50", "timezone": "Asia/Kolkata", "baseline_model_id": "mock:premium",
        }).raise_for_status()
    with TestClient(create_app(settings)) as client:
        saved = client.get(f"/billing/profiles/{profile}").raise_for_status().json()
        assert saved["daily_budget_usd"] == "1.50"
        assert saved["timezone"] == "Asia/Kolkata"
        assert saved["baseline_model_id"] == "mock:premium"


def test_daily_and_monthly_reset_at_local_midnight_and_keep_prior_reservations_in_older_window(settings):
    now = datetime(2026, 1, 30, 18, 29, tzinfo=timezone.utc)
    engine = make_engine(settings.database_url)
    try:
        store = BillingStore(engine, load_model_catalog(settings=settings), clock=lambda: now)
        profile = store.save(BillingSettings(
            timezone="Asia/Kolkata", daily_budget_usd="0.1", monthly_budget_usd="0.1",
        )).id
        first = store.reserve(profile, uuid4(), "mock:cheap", Decimal("0.1"), ())
        assert first.id is not None
        now += timedelta(minutes=2)
        report = store.report(profile)
        assert report.daily.remaining_usd == Decimal("0.1")
        assert report.monthly.remaining_usd == 0
        blocked = store.reserve(profile, uuid4(), "mock:cheap", Decimal("0.1"), ())
        assert [limit.period for limit in blocked.blocked_by] == ["monthly"]
        now += timedelta(days=1)
        report = store.report(profile)
        assert report.monthly.starts_at == datetime(2026, 1, 31, 18, 30, tzinfo=timezone.utc)
        assert report.monthly.remaining_usd == Decimal("0.1")
        store.settle(profile, first.id, Decimal("0.1"), ANSWER.usage, "completed")
        assert store.report(profile).monthly.spent_usd == 0
    finally:
        engine.dispose()
