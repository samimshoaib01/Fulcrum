from contextlib import asynccontextmanager

import httpx2
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError

from fulcrum.config import Settings
from fulcrum.execution import ModelExecutor
from fulcrum.model_catalog import Provider, load_model_catalog
from fulcrum.prompt_analysis import create_prompt_analyzer
from fulcrum.providers.registry import make_providers
from fulcrum.routing import ModelRouter, RoutingPolicy
from fulcrum.routing.api import api as routing_api
from fulcrum.storage.database import check_connection, make_engine
from fulcrum.storage.model_performance import MeasuredPerformanceStore
from fulcrum.storage.routing_rules import RoutingRuleStore


def create_app(settings: Settings | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        active_settings = settings if settings is not None else Settings()
        engine = make_engine(active_settings.database_url)
        app.state.database_engine = engine
        try:
            catalog = load_model_catalog(settings=active_settings)
            providers = {Provider(name) for name in active_settings.routing_available_providers}
            policy = RoutingPolicy(
                cost_reference_usd=active_settings.routing_cost_reference_usd,
                latency_reference_ms=active_settings.routing_latency_reference_ms,
            )
            app.state.model_router = ModelRouter(catalog, providers, policy)
            app.state.performance_store = MeasuredPerformanceStore(engine, catalog)
            app.state.routing_rule_store = RoutingRuleStore(engine, catalog)
            with httpx2.Client() as provider_client, create_prompt_analyzer(active_settings) as analyzer:
                adapters = make_providers(active_settings, provider_client)
                app.state.generation_router = ModelRouter(
                    catalog, adapters.keys(), policy,
                    provider_capabilities={provider: adapter.capabilities for provider, adapter in adapters.items()},
                )
                app.state.model_executor = ModelExecutor(
                    catalog, adapters,
                    timeout_seconds=active_settings.generation_timeout_seconds,
                    attempt_timeout_seconds=active_settings.generation_attempt_timeout_seconds,
                )
                app.state.prompt_analyzer = analyzer
                yield
        finally:
            engine.dispose()

    app = FastAPI(title="Fulcrum", lifespan=lifespan)
    app.include_router(routing_api)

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
