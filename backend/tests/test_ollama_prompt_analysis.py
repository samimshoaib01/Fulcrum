from dataclasses import replace
import json

import httpx2
from pydantic import ValidationError
import pytest

from fulcrum.config import Settings
from fulcrum.prompt_analysis import (
    AttachmentKind,
    Capability,
    ComplexityLevel,
    HeuristicPromptAnalyzer,
    HybridPromptAnalyzer,
    OllamaPromptAnalyzer,
    TaskType,
    create_prompt_analyzer,
)
from fulcrum.prompt_analysis.examples import TASK_EXAMPLES
from fulcrum.providers.ollama import OllamaChatClient


_UNRESOLVED = "How do we keep orders consistent across retries if a payment succeeds but its reply gets lost?"
_CLASSIFICATION = {"task_type": "system_design", "complexity": 0.85, "confidence": 0.9}


class InconclusiveEncoder:
    def encode(self, texts):
        return [[1.0, 0.0] for _ in texts]


class WritingEncoder:
    def encode(self, texts):
        return [
            [0.0, 1.0] if any(text in examples for task, examples in TASK_EXAMPLES.items() if task != TaskType.WRITING)
            else [1.0, 0.0]
            for text in texts
        ]


def chat_response(classification):
    return httpx2.Response(
        200,
        json={"done": True, "message": {"content": json.dumps(classification)}},
    )


def make_analyzer(http_client, local):
    ollama = OllamaChatClient(
        http_client,
        endpoint="http://127.0.0.1:11434",
        model="classification-model",
        timeout_seconds=2.5,
    )
    return OllamaPromptAnalyzer(local, ollama)


@pytest.mark.parametrize(
    "prompt",
    [
        "What is the capital of France?",
        "Design a distributed rate limiter and justify the trade-offs.",
        "Analyze this dataset.",
        "Fix my code.",
        "",
    ],
)
def test_clear_low_impact_and_underspecified_requests_skip_ollama(prompt):
    def unexpected_request(_):
        pytest.fail("This prompt should stay on the local path.")

    with httpx2.Client(transport=httpx2.MockTransport(unexpected_request)) as http_client:
        local = HeuristicPromptAnalyzer()
        analyzer = make_analyzer(http_client, local)

        assert analyzer.analyze(prompt) == local.analyze(prompt)


def test_successful_minilm_classification_skips_ollama():
    def unexpected_request(_):
        pytest.fail("MiniLM already resolved the task.")

    with httpx2.Client(transport=httpx2.MockTransport(unexpected_request)) as http_client:
        local = HybridPromptAnalyzer(load_encoder=lambda _: WritingEncoder())
        result = make_analyzer(http_client, local).analyze("I need a friendly note to invite my neighbours over.")

    assert result.task_type == TaskType.WRITING
    assert result.reasons[-1].startswith("MiniLM task match")


def test_inconclusive_minilm_uses_ollama_and_preserves_capabilities():
    def handle(request):
        payload = json.loads(request.content)
        assert payload["model"] == "classification-model"
        assert payload["stream"] is False
        assert set(payload["format"]["required"]) == {"task_type", "complexity", "confidence"}
        assert [message["role"] for message in payload["messages"]] == ["system", "user"]
        request_data = json.loads(payload["messages"][1]["content"])
        assert request_data == {
            "prompt": _UNRESOLVED + " Return JSON.",
            "attachment_types": ["image"],
            "known_task_type": None,
        }
        return chat_response(_CLASSIFICATION)

    with httpx2.Client(transport=httpx2.MockTransport(handle)) as http_client:
        local = HybridPromptAnalyzer(load_encoder=lambda _: InconclusiveEncoder())
        analyzer = make_analyzer(http_client, local)
        result = analyzer.analyze(_UNRESOLVED + " Return JSON.", attachments=(AttachmentKind.IMAGE,))

    assert result.task_type == TaskType.SYSTEM_DESIGN
    assert result.complexity == 0.85
    assert result.complexity_level == ComplexityLevel.HARD
    assert result.required_capabilities == {Capability.STRUCTURED_OUTPUT, Capability.VISION}
    assert "MiniLM match was inconclusive." in result.reasons
    assert not result.needs_task_refinement


def test_llm_can_refine_difficulty_without_overriding_a_known_task():
    def handle(request):
        payload = json.loads(request.content)
        request_data = json.loads(payload["messages"][1]["content"])
        assert request_data["known_task_type"] == TaskType.SYSTEM_DESIGN
        return chat_response({"task_type": "coding", "complexity": 0.68, "confidence": 0.95})

    with httpx2.Client(transport=httpx2.MockTransport(handle)) as http_client:
        local = HeuristicPromptAnalyzer()
        result = make_analyzer(http_client, local).analyze("Design a distributed booking service.")

    assert result.task_type == TaskType.SYSTEM_DESIGN
    assert result.complexity == 0.68
    assert result.plausible_complexity_levels == (ComplexityLevel.HARD, ComplexityLevel.MEDIUM)
    assert result.needs_complexity_refinement


@pytest.mark.parametrize("classification", [
    {"task_type": "unknown", "complexity": 0.85, "confidence": 0.9},
    {"task_type": "coding", "complexity": 1.1, "confidence": 0.9},
    {"task_type": "coding", "complexity": 0.85, "confidence": "0.9"},
    {"task_type": "coding", "complexity": 0.85, "confidence": 0.9, "capabilities": ["tool_calling"]},
])
def test_invalid_classifications_preserve_the_local_result(classification):
    with httpx2.Client(transport=httpx2.MockTransport(lambda _: chat_response(classification))) as http_client:
        local = HeuristicPromptAnalyzer()
        result = make_analyzer(http_client, local).analyze(_UNRESOLVED)

    baseline = local.analyze(_UNRESOLVED)
    assert result == replace(
        baseline,
        reasons=baseline.reasons + ("Ollama classification unavailable or invalid.",),
    )


@pytest.mark.parametrize("failure", ["timeout", "connection", "not-found", "not-json", "unfinished"])
def test_transport_and_response_failures_preserve_the_local_result(failure):
    def handle(request):
        if failure == "timeout":
            raise httpx2.ReadTimeout("mock timeout", request=request)
        if failure == "connection":
            raise httpx2.ConnectError("mock connection failure", request=request)
        if failure == "not-found":
            return httpx2.Response(404, json={"error": "model not found"})
        if failure == "not-json":
            return httpx2.Response(200, text="offline")
        return httpx2.Response(200, json={"done": False, "message": {"content": "{}"}})

    with httpx2.Client(transport=httpx2.MockTransport(handle)) as http_client:
        local = HeuristicPromptAnalyzer()
        result = make_analyzer(http_client, local).analyze(_UNRESOLVED)

    baseline = local.analyze(_UNRESOLVED)
    assert result == replace(
        baseline,
        reasons=baseline.reasons + ("Ollama classification unavailable or invalid.",),
    )


def test_low_llm_confidence_preserves_local_uncertainty():
    with httpx2.Client(transport=httpx2.MockTransport(
        lambda _: chat_response({**_CLASSIFICATION, "confidence": 0.4})
    )) as http_client:
        local = HeuristicPromptAnalyzer()
        result = make_analyzer(http_client, local).analyze(_UNRESOLVED)

    baseline = local.analyze(_UNRESOLVED)
    assert result == replace(baseline, reasons=baseline.reasons + ("Ollama classification was inconclusive.",))


def test_factory_uses_environment_settings_for_a_remote_server(monkeypatch):
    requests = []

    def handle(request):
        requests.append(request)
        return chat_response(_CLASSIFICATION)

    client = httpx2.Client(transport=httpx2.MockTransport(handle))
    monkeypatch.setattr("fulcrum.prompt_analysis.factory.httpx2.Client", lambda: client)
    monkeypatch.setenv("FULCRUM_OLLAMA_ENDPOINT", "https://ollama.example.test/inference")
    monkeypatch.setenv("FULCRUM_OLLAMA_MODEL", "example-model")
    monkeypatch.setenv("FULCRUM_OLLAMA_TIMEOUT_SECONDS", "2.5")
    monkeypatch.setenv("FULCRUM_OLLAMA_API_KEY", "example-secret")

    with create_prompt_analyzer(local_analyzer=HeuristicPromptAnalyzer()) as analyzer:
        assert analyzer.analyze(_UNRESOLVED).task_type == TaskType.SYSTEM_DESIGN

    request, = requests
    assert str(request.url) == "https://ollama.example.test/inference/api/chat"
    assert request.headers["authorization"] == "Bearer example-secret"
    assert request.extensions["timeout"]["read"] == 2.5
    assert json.loads(request.content)["model"] == "example-model"
    assert client.is_closed


def test_blank_model_disables_ollama():
    local = HeuristicPromptAnalyzer()
    with create_prompt_analyzer(Settings(ollama_model=" "), local_analyzer=local) as analyzer:
        assert analyzer is local


@pytest.mark.parametrize("url", [
    "file:///tmp/ollama",
    "https://user:secret@ollama.example.test",
    "https://ollama.example.test?key=secret",
])
def test_invalid_ollama_endpoint_is_rejected(url):
    with pytest.raises(ValidationError):
        Settings(ollama_endpoint=url)
