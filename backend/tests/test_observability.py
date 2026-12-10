from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from prometheus_client.parser import text_string_to_metric_families

from fulcrum.config import Settings
from fulcrum.main import create_app
from fulcrum.observability import Observability
from fulcrum.storage.workspace import LEGACY_WORKSPACE_ID

from workspace_client import TestClient


def test_metrics_and_traces_capture_routes_without_workspace_or_prompt_content(tmp_path):
    exporter = InMemorySpanExporter()
    tracer = TracerProvider(shutdown_on_exit=False)
    tracer.add_span_processor(SimpleSpanProcessor(exporter))
    settings = Settings(_env_file=None, database_url=f"sqlite:///{tmp_path / 'telemetry.db'}")
    trace_id = "0123456789abcdef0123456789abcdef"
    parent = "0123456789abcdef"
    prompt = "What is the capital of France? private-marker"
    route = "/workspaces/{workspace_id}/routing/generate"

    with TestClient(create_app(settings, telemetry=Observability(tracer))) as client:
        response = client.post("/routing/generate", json={"prompt": prompt},
                               headers={"traceparent": f"00-{trace_id}-{parent}-01", "baggage": "secret=private-marker"})
        assert response.status_code == 200
        assert client.post("/routing/preview", json={"prompt": prompt}).status_code == 200
        assert client.get("/unknown/private-marker").status_code == 404
        metrics = client.get("/metrics").raise_for_status().text
        spans = exporter.get_finished_spans()

    samples = [sample for family in text_string_to_metric_families(metrics) for sample in family.samples]
    assert any(s.name == "fulcrum_http_requests_total" and s.labels == {
        "method": "POST", "route": route, "status": "200",
    } and s.value == 1 for s in samples)
    assert any(s.name == "fulcrum_http_requests_total" and s.labels["route"] == "unmatched" for s in samples)
    assert any(s.name == "fulcrum_provider_attempts_total" and s.labels["provider"] == "mock" for s in samples)
    assert any(s.name == "fulcrum_provider_tokens_total" and s.labels["direction"] == "input" for s in samples)
    assert any(s.name == "fulcrum_routing_decisions_total" and s.labels["operation"] == "preview" for s in samples)
    assert any(s.name == "fulcrum_generations_total" and s.labels["outcome"] == "completed" for s in samples)

    generation = next(span for span in spans if span.name == f"POST {route}")
    assert generation.context.trace_id == int(trace_id, 16)
    assert generation.parent.span_id == int(parent, 16)
    assert any(span.name == "fulcrum.routing.plan" and span.parent.span_id == generation.context.span_id for span in spans)
    assert any(span.name == "fulcrum.provider.attempt" and span.parent.span_id == generation.context.span_id for span in spans)
    attributes = str([(span.name, span.attributes, span.events) for span in spans])
    for marker in (prompt, "private-marker", LEGACY_WORKSPACE_ID, "fulcrum_session", "test-password-only"):
        assert marker not in metrics and marker not in attributes
