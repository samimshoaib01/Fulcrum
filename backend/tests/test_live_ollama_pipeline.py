"""Opt-in integration checks with the local MiniLM export and a real Ollama server."""

import os

import pytest

from fulcrum.config import Settings
from fulcrum.prompt_analysis import (
    ComplexityLevel,
    HeuristicPromptAnalyzer,
    HybridPromptAnalyzer,
    TaskType,
    create_prompt_analyzer,
)


@pytest.fixture(scope="module")
def live_analyzers():
    if os.environ.get("FULCRUM_RUN_LIVE_OLLAMA_TEST") != "1":
        pytest.skip("Set FULCRUM_RUN_LIVE_OLLAMA_TEST=1 to call the configured Ollama server.")

    model_directory = os.environ.get("FULCRUM_MINILM_TEST_MODEL")
    assert model_directory, "Set FULCRUM_MINILM_TEST_MODEL to the local MiniLM directory."
    config = Settings()
    assert config.ollama_model.strip(), "Set FULCRUM_OLLAMA_MODEL to a model available in Ollama."

    hybrid = HybridPromptAnalyzer(model_directory)
    assert hybrid.warm_up(), "The actual MiniLM model must load for this test."
    with create_prompt_analyzer(config, local_analyzer=hybrid) as pipeline:
        yield hybrid, pipeline


def test_live_heuristic_fast_path(live_analyzers):
    _, pipeline = live_analyzers
    prompt = "What is the capital of France?"

    result = pipeline.analyze(prompt)

    assert result == HeuristicPromptAnalyzer().analyze(prompt)
    assert result.task_type == TaskType.FACTUAL
    assert result.complexity_level == ComplexityLevel.EASY


def test_live_minilm_resolves_a_paraphrase_locally(live_analyzers):
    _, pipeline = live_analyzers
    prompt = "I missed the meeting. Give me the gist of what happened."

    assert HeuristicPromptAnalyzer().analyze(prompt).needs_task_refinement
    result = pipeline.analyze(prompt)

    assert result.task_type == TaskType.SUMMARIZATION
    assert result.reasons[-1].startswith("MiniLM task match")


def test_live_ollama_resolves_a_prompt_minilm_could_not_classify(live_analyzers):
    hybrid, pipeline = live_analyzers
    prompt = (
        "How do we keep orders consistent across retries if a payment "
        "succeeds but its reply gets lost?"
    )
    local = hybrid.analyze(prompt)
    assert local.needs_task_refinement
    assert local.reasons[-1] == "MiniLM match was inconclusive."

    result = pipeline.analyze(prompt)
    print(f"Ollama returned {result.task_type.value} with {result.complexity_level.value} complexity "
          f"({result.complexity:.2f}).")

    assert result.reasons[-1].startswith("Ollama classified"), result.reasons
    assert result.task_type == TaskType.SYSTEM_DESIGN
    assert result.complexity_level in (ComplexityLevel.MEDIUM, ComplexityLevel.HARD)
    assert not result.needs_task_refinement


def test_live_ollama_can_reassess_difficulty_for_a_known_task(live_analyzers):
    hybrid, pipeline = live_analyzers
    prompt = "Design a distributed booking service."
    local = hybrid.analyze(prompt)
    assert local.needs_complexity_refinement
    assert not local.needs_task_refinement

    result = pipeline.analyze(prompt)

    assert result.reasons[-1].startswith("Ollama classified"), result.reasons
    assert result.task_type == local.task_type == TaskType.SYSTEM_DESIGN
