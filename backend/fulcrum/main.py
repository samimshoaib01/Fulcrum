from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import lru_cache

import httpx2
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from redis.exceptions import RedisError
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from redis import Redis as SyncRedis
from redis.asyncio import Redis
from redis.backoff import NoBackoff
from redis.retry import Retry as SyncRetry
from redis.asyncio.retry import Retry
from sqlalchemy.exc import SQLAlchemyError

from fulcrum.billing.api import api as billing_api
from fulcrum.compat.openai import api as openai_api
from fulcrum.config import Settings
from fulcrum.deployment import DeploymentHeaders, verify_runtime_database
from fulcrum.evaluation.api import api as benchmarks_api
from fulcrum.execution import ModelExecutor, ProviderCircuitBreaker, RetryPolicy
from fulcrum.execution.admission import GenerationAdmission, GenerationAdmissionMiddleware
from fulcrum.execution.shared_health import RedisProviderCircuitBreaker
from fulcrum.execution.provider_limits import ProviderLimits
from fulcrum.experiments.api import api as experiments_api
from fulcrum.model_catalog import Provider, load_model_catalog
from fulcrum.model_catalog.api import api as models_api
from fulcrum.observability import InstrumentHTTP, Observability
from fulcrum.overview.api import OverviewUpdates, api as overview_api
from fulcrum.prompt_analysis import create_prompt_analyzer
from fulcrum.providers.registry import make_providers
from fulcrum.rate_limits import RateLimits, RedisBuckets, RedisRateLimiter
from fulcrum.routing import ModelRouter
from fulcrum.routing.api import api as routing_api, diagnostics_api, generation_api
from fulcrum.routing.learning import ThompsonExploration
from fulcrum.storage.billing import BillingStore
from fulcrum.storage.benchmarks import BenchmarkStore
from fulcrum.storage.database import check_connection, make_engine
from fulcrum.storage.experiments import ExperimentStore
from fulcrum.storage.model_performance import MeasuredPerformanceStore
from fulcrum.storage.overview import OverviewStore
from fulcrum.storage.routing_history import RoutingHistoryStore
from fulcrum.storage.routing_rules import RoutingRuleStore
from fulcrum.workspaces.api import (
    api as auth_api, bind_stores, charge_dashboard_request, keys_api, members_api, require_session,
)
from fulcrum.workspaces.demo import DemoStore
from fulcrum.workspaces.store import AccessStore
from fulcrum.workspaces.migration import SCHEMA_REVISION


@dataclass
class WorkspaceServices:
    billing_store: BillingStore
    benchmark_store: BenchmarkStore
    experiment_store: ExperimentStore
    overview_store: OverviewStore
    overview_updates: OverviewUpdates
    performance_store: MeasuredPerformanceStore
    routing_history_store: RoutingHistoryStore
    routing_rule_store: RoutingRuleStore
    model_executor: ModelExecutor


def create_app(settings: Settings | None = None, *, telemetry: Observability | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        active_settings = settings if settings is not None else Settings()
        engine = make_engine(active_settings.database_url)
        app.state.database_engine = engine
        app.state.access_store = AccessStore(engine)
        app.state.demo_store = DemoStore(engine)
        app.state.demo_enabled = active_settings.demo_enabled
        app.state.session_secure_cookie = active_settings.session_secure_cookie
        app.state.deployment_hardened = active_settings.deployment_hardened
        app.state.dashboard_dist_dir = active_settings.dashboard_dist_dir
        app.state.health_redis = None
        redis = health_redis = None
        app.state.telemetry = telemetry if telemetry is not None else Observability.create(active_settings.otel_enabled)
        app.state.rate_limiter = None
        app.state.generation_admission = GenerationAdmission(
            active_settings.generation_max_inflight, active_settings.generation_timeout_seconds,
        )
        provider_limits = None
        try:
            if active_settings.redis_url is not None:
                redis = Redis.from_url(
                    active_settings.redis_url.get_secret_value(), socket_connect_timeout=1, socket_timeout=1,
                    retry=Retry(NoBackoff(), 0),
                )
                health_redis = SyncRedis.from_url(
                    active_settings.redis_url.get_secret_value(), socket_connect_timeout=1, socket_timeout=1,
                    decode_responses=True, retry=SyncRetry(NoBackoff(), 0),
                )
                app.state.rate_limiter = RedisRateLimiter(redis, RateLimits(
                    active_settings.workspace_requests_per_minute, active_settings.caller_requests_per_minute,
                    active_settings.workspace_tokens_per_minute, active_settings.caller_tokens_per_minute,
                    active_settings.login_attempts_per_minute, active_settings.total_login_attempts_per_minute,
                    active_settings.workspace_request_burst, active_settings.caller_request_burst,
                    active_settings.workspace_token_burst, active_settings.caller_token_burst,
                    workspace_dashboard_requests=active_settings.workspace_dashboard_requests_per_minute,
                    caller_dashboard_requests=active_settings.caller_dashboard_requests_per_minute,
                    workspace_dashboard_request_burst=active_settings.workspace_dashboard_request_burst,
                    caller_dashboard_request_burst=active_settings.caller_dashboard_request_burst,
                ), active_settings.rate_limit_namespace)
                provider_limits = ProviderLimits(
                    RedisBuckets(redis), active_settings.rate_limit_namespace, active_settings.provider_quotas,
                    active_settings.provider_max_inflight, active_settings.generation_timeout_seconds + 5,
                )
            if active_settings.deployment_hardened:
                verify_runtime_database(engine, SCHEMA_REVISION)
                app.state.health_redis = health_redis
                if active_settings.dashboard_dist_dir is None or not (active_settings.dashboard_dist_dir / "index.html").is_file():
                    raise RuntimeError("The built Fulcrum dashboard is required.")
            catalog = load_model_catalog(settings=active_settings)
            invalid_quota_scopes = active_settings.provider_quotas.keys() - (set(Provider) | catalog.models.keys())
            if invalid_quota_scopes:
                raise ValueError(f"Unknown provider quota scopes: {', '.join(sorted(invalid_quota_scopes))}")
            app.state.model_catalog = catalog
            providers = {Provider(name) for name in active_settings.routing_available_providers}
            app.state.model_router = ModelRouter(catalog, providers)
            app.state.routing_exploration = ThompsonExploration(active_settings.routing_exploration_rate)
            with create_prompt_analyzer(active_settings) as analyzer:
                async with httpx2.AsyncClient() as provider_client:
                    adapters = make_providers(active_settings, provider_client)
                    if active_settings.free_models_only and set(adapters) != providers:
                        raise RuntimeError("Configure an API key for every enabled free provider.")
                    app.state.provider_capabilities = {name: adapter.capabilities for name, adapter in adapters.items()}
                    model_ids = frozenset(
                        key for key, model in catalog.enabled_models().items() if model.provider in adapters
                    )
                    app.state.generation_router = ModelRouter(
                        catalog, adapters.keys(), provider_capabilities=app.state.provider_capabilities,
                    )
                    retry_policy = RetryPolicy(
                        max_retries=active_settings.generation_max_retries,
                        initial_backoff_seconds=active_settings.generation_initial_backoff_seconds,
                        max_backoff_seconds=active_settings.generation_max_backoff_seconds,
                    )

                    @lru_cache(maxsize=256)
                    def workspace_services(workspace_id: str) -> WorkspaceServices:
                        circuit_settings = {
                            "failure_threshold": active_settings.provider_circuit_failure_threshold,
                            "cooldown_seconds": active_settings.provider_circuit_cooldown_seconds,
                        }
                        if health_redis is None:
                            breaker = ProviderCircuitBreaker(adapters.keys(), **circuit_settings)
                        else:
                            breaker = RedisProviderCircuitBreaker(
                                health_redis, adapters.keys(), namespace=active_settings.rate_limit_namespace,
                                workspace_id=workspace_id, probe_lease_seconds=active_settings.generation_timeout_seconds + 5,
                                **circuit_settings,
                            )
                        executor = ModelExecutor(
                            catalog, adapters, timeout_seconds=active_settings.generation_timeout_seconds,
                            attempt_timeout_seconds=active_settings.generation_attempt_timeout_seconds,
                            retry_policy=retry_policy, circuit_breaker=breaker, telemetry=app.state.telemetry,
                            provider_limits=provider_limits,
                        )
                        return WorkspaceServices(
                            billing_store=BillingStore(engine, catalog, workspace_id),
                            benchmark_store=BenchmarkStore(engine, workspace_id),
                            experiment_store=ExperimentStore(engine, model_ids, workspace_id),
                            overview_store=OverviewStore(engine, workspace_id),
                            overview_updates=OverviewUpdates(),
                            performance_store=MeasuredPerformanceStore(engine, catalog, workspace_id),
                            routing_history_store=RoutingHistoryStore(engine, workspace_id),
                            routing_rule_store=RoutingRuleStore(engine, catalog, workspace_id),
                            model_executor=executor,
                        )

                    app.state.workspace_services = workspace_services
                    app.state.prompt_analyzer = analyzer
                    yield
        finally:
            if redis is not None:
                await redis.aclose()
            if health_redis is not None:
                health_redis.close()
            engine.dispose()
            app.state.telemetry.shutdown()

    app = FastAPI(title="Fulcrum", lifespan=lifespan)
    app.add_middleware(GenerationAdmissionMiddleware)
    app.add_middleware(InstrumentHTTP)
    app.add_middleware(DeploymentHeaders)
    app.include_router(auth_api)
    workspace_api = APIRouter(prefix="/workspaces/{workspace_id}", dependencies=[Depends(bind_stores)])
    dashboard = APIRouter(dependencies=[Depends(require_session), Depends(charge_dashboard_request)])
    for api in (routing_api, billing_api, experiments_api, overview_api, benchmarks_api):
        dashboard.include_router(api)
    workspace_api.include_router(dashboard)
    workspace_api.include_router(generation_api)
    workspace_api.include_router(diagnostics_api)
    workspace_api.include_router(models_api)
    workspace_api.include_router(openai_api)
    workspace_api.include_router(members_api)
    workspace_api.include_router(keys_api)
    app.include_router(workspace_api)

    @app.exception_handler(SQLAlchemyError)
    async def database_error(request: Request, error: SQLAlchemyError):
        return JSONResponse(status_code=503, content={"detail": "Fulcrum database is unavailable."})

    @app.get("/metrics", include_in_schema=False)
    def metrics(request: Request) -> Response:
        if request.app.state.deployment_hardened:
            raise HTTPException(404)
        data = generate_latest(request.app.state.telemetry.registry)
        return Response(data, headers={"Content-Type": CONTENT_TYPE_LATEST, "Cache-Control": "no-store"})

    def dashboard_file(request: Request, name: str, *, cached: bool = False) -> FileResponse:
        directory = request.app.state.dashboard_dist_dir
        if directory is None:
            raise HTTPException(404)
        root = directory.resolve()
        path = (root / name).resolve()
        if not path.is_relative_to(root) or not path.is_file():
            raise HTTPException(404)
        policy = "public, max-age=31536000, immutable" if cached else "no-cache"
        return FileResponse(path, headers={"Cache-Control": policy})

    @app.get("/", include_in_schema=False)
    def dashboard(request: Request) -> FileResponse:
        return dashboard_file(request, "index.html")

    @app.get("/theme.js", include_in_schema=False)
    def dashboard_theme(request: Request) -> FileResponse:
        return dashboard_file(request, "theme.js")

    @app.get("/assets/{name}", include_in_schema=False)
    def dashboard_asset(request: Request, name: str) -> FileResponse:
        return dashboard_file(request, f"assets/{name}", cached=True)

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
        if request.app.state.health_redis is not None:
            try:
                request.app.state.health_redis.ping()
            except RedisError:
                return JSONResponse({"status": "error", "database": "ok", "redis": "unavailable"}, status_code=503)
            return {"status": "ok", "database": "ok", "redis": "ok"}
        return {"status": "ok", "database": "ok"}

    return app


app = create_app()
