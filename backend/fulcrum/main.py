from contextlib import asynccontextmanager

import httpx2
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError

from fulcrum.billing.api import api as billing_api
from fulcrum.config import Settings
from fulcrum.evaluation.api import api as benchmarks_api
from fulcrum.execution import ModelExecutor, ProviderCircuitBreaker, RetryPolicy
from fulcrum.experiments.api import api as experiments_api
from fulcrum.model_catalog import Provider, load_model_catalog
from fulcrum.model_catalog.api import api as models_api
from fulcrum.overview.api import OverviewUpdates, api as overview_api
from fulcrum.prompt_analysis import create_prompt_analyzer
from fulcrum.providers.registry import make_providers
from fulcrum.routing import ModelRouter
from fulcrum.routing.api import api as routing_api
from fulcrum.routing.learning import ThompsonExploration
from fulcrum.storage.billing import BillingStore
from fulcrum.storage.benchmarks import BenchmarkStore
from fulcrum.storage.database import check_connection, make_engine
from fulcrum.storage.experiments import ExperimentStore
from fulcrum.storage.model_performance import MeasuredPerformanceStore
from fulcrum.storage.overview import OverviewStore
from fulcrum.storage.routing_history import RoutingHistoryStore
from fulcrum.storage.routing_rules import RoutingRuleStore


def create_app(settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        active_settings = settings if settings is not None else Settings()
        engine = make_engine(active_settings.database_url)
        app.state.database_engine = engine
        try:
            catalog = load_model_catalog(settings=active_settings)
            app.state.model_catalog = catalog
            app.state.overview_store = OverviewStore(engine)
            app.state.overview_updates = OverviewUpdates()
            providers = {Provider(name) for name in active_settings.routing_available_providers}
            app.state.model_router = ModelRouter(catalog, providers)
            app.state.performance_store = MeasuredPerformanceStore(engine, catalog)
            app.state.routing_rule_store = RoutingRuleStore(engine, catalog)
            app.state.routing_history_store = RoutingHistoryStore(engine)
            app.state.billing_store = BillingStore(engine, catalog)
            app.state.benchmark_store = BenchmarkStore(engine)
            app.state.routing_exploration = ThompsonExploration(active_settings.routing_exploration_rate)
            with create_prompt_analyzer(active_settings) as analyzer:
                async with httpx2.AsyncClient() as provider_client:
                    adapters = make_providers(active_settings, provider_client)
                    app.state.provider_capabilities = {name: adapter.capabilities for name, adapter in adapters.items()}
                    app.state.experiment_store = ExperimentStore(
                        engine, frozenset(key for key, model in catalog.enabled_models().items() if model.provider in adapters),
                    )
                    app.state.generation_router = ModelRouter(
                        catalog, adapters.keys(),
                        provider_capabilities=app.state.provider_capabilities,
                    )
                    app.state.model_executor = ModelExecutor(
                        catalog, adapters,
                        timeout_seconds=active_settings.generation_timeout_seconds,
                        attempt_timeout_seconds=active_settings.generation_attempt_timeout_seconds,
                        retry_policy=RetryPolicy(
                            max_retries=active_settings.generation_max_retries,
                            initial_backoff_seconds=active_settings.generation_initial_backoff_seconds,
                            max_backoff_seconds=active_settings.generation_max_backoff_seconds,
                        ),
                        circuit_breaker=ProviderCircuitBreaker(
                            adapters.keys(),
                            failure_threshold=active_settings.provider_circuit_failure_threshold,
                            cooldown_seconds=active_settings.provider_circuit_cooldown_seconds,
                        ),
                    )
                    app.state.prompt_analyzer = analyzer
                    yield
        finally:
            engine.dispose()

    app = FastAPI(title="Fulcrum", lifespan=lifespan)
    app.include_router(routing_api)
    app.include_router(billing_api)
    app.include_router(experiments_api)
    app.include_router(overview_api)
    app.include_router(models_api)
    app.include_router(benchmarks_api)

    @app.get(
        "/health",
        responses={503: {"description": "Database unavailable"}},
    )
    def health(request: Request):
        try:
            check_connection(request.app.state.database_engine)
        except SQLAlchemyError:
            return JSONResponse(
                status_code=503,
                content={"status": "unavailable", "database": "unavailable"},
            )
        return {"status": "ok", "database": "ok"}

    return app


app = create_app()
