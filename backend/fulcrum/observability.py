from os import environ
from time import monotonic

from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import NoOpTracer, SpanKind, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator
from prometheus_client import CollectorRegistry, Counter, Histogram
from starlette.datastructures import Headers
from starlette.types import ASGIApp, Message, Receive, Scope, Send


class Observability:
    """Process metrics and traces with bounded labels and no request content."""

    def __init__(self, provider: TracerProvider | None = None) -> None:
        self.provider = provider
        self.tracer = provider.get_tracer("fulcrum") if provider is not None else NoOpTracer()
        self.registry = CollectorRegistry()
        self.http_requests = Counter(
            "fulcrum_http_requests_total", "HTTP requests by route template and status.",
            ("method", "route", "status"), registry=self.registry,
        )
        self.http_duration = Histogram(
            "fulcrum_http_request_duration_seconds", "Elapsed HTTP request time, including streams.",
            ("method", "route"), registry=self.registry,
        )
        self.routing_decisions = Counter(
            "fulcrum_routing_decisions_total", "Routing decisions by entry point and outcome.",
            ("operation", "preference", "outcome"), registry=self.registry,
        )
        self.generations = Counter(
            "fulcrum_generations_total", "Generation requests by final outcome.",
            ("outcome",), registry=self.registry,
        )
        self.provider_attempts = Counter(
            "fulcrum_provider_attempts_total", "Upstream attempts and skipped candidates.",
            ("provider", "outcome", "error"), registry=self.registry,
        )
        self.provider_duration = Histogram(
            "fulcrum_provider_attempt_duration_seconds", "Elapsed time for dispatched upstream attempts.",
            ("provider", "outcome"), buckets=(0.01, 0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 30, 60),
            registry=self.registry,
        )
        self.provider_tokens = Counter(
            "fulcrum_provider_tokens_total", "Input and output tokens reported by providers.",
            ("provider", "direction"), registry=self.registry,
        )

    @classmethod
    def create(cls, tracing_enabled: bool) -> "Observability":
        if not tracing_enabled:
            return cls()
        provider = TracerProvider(
            resource=Resource.create({"service.name": environ.get("OTEL_SERVICE_NAME", "fulcrum")}),
            shutdown_on_exit=False,
        )
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
        return cls(provider)

    def shutdown(self) -> None:
        if self.provider is not None:
            self.provider.shutdown()

    def span(self, name: str, **options):
        return self.tracer.start_as_current_span(
            name, record_exception=False, set_status_on_exception=False, **options,
        )


class InstrumentHTTP:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.propagator = TraceContextTextMapPropagator()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] in {"/metrics", "/health"}:
            await self.app(scope, receive, send)
            return
        telemetry: Observability = scope["app"].state.telemetry
        method = scope["method"]
        method = method if method in {"GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"} else "OTHER"
        status = 500
        start = monotonic()

        async def observe_response(message: Message) -> None:
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        context = self.propagator.extract(Headers(scope=scope))
        with telemetry.span(method, context=context, kind=SpanKind.SERVER) as span:
            try:
                await self.app(scope, receive, observe_response)
            finally:
                route = getattr(scope.get("route"), "path", None) or "unmatched"
                # Nested FastAPI routers can expose the original route without the inclusion prefix.
                if route != "unmatched" and "workspace_id" in scope.get("path_params", {}) and "{workspace_id}" not in route:
                    route = "/workspaces/{workspace_id}" + route
                telemetry.http_requests.labels(method, route, str(status)).inc()
                telemetry.http_duration.labels(method, route).observe(monotonic() - start)
                span.update_name(f"{method} {route}")
                span.set_attributes({
                    "http.request.method": method, "http.route": route, "http.response.status_code": status,
                })
                if status >= 500:
                    span.set_status(StatusCode.ERROR)
