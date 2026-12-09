"""Opt-in checks against the actual local ONNX export."""

from math import ceil
import os
from statistics import median
from time import perf_counter

import pytest

from fulcrum.prompt_analysis import HeuristicPromptAnalyzer, HybridPromptAnalyzer, TaskType


# Keep evaluation wording out of the examples used to classify requests.
_CASES = (
    ("I missed the meeting. Give me the gist of what happened.", TaskType.SUMMARIZATION),
    ("Cut these release notes down to the essentials.", TaskType.SUMMARIZATION),
    ("Summarize the checkout outage report in two sentences.", TaskType.SUMMARIZATION),
    ("Help me pin down why the program quits just after I open it.", TaskType.CODING),
    ("This loop skips the last item. Can you spot what went wrong?", TaskType.CODING),
    ("Debug our checkout script after the latest release.", TaskType.CODING),
    ("Lay out the backend components for a photo sharing app with millions of users.", TaskType.SYSTEM_DESIGN),
    ("Design a distributed rate limiter and explain the trade-offs.", TaskType.SYSTEM_DESIGN),
    ("Which stores account for most of the drop shown in these figures?", TaskType.DATA_ANALYSIS),
    ("Plot monthly sales from this spreadsheet.", TaskType.DATA_ANALYSIS),
    ("How likely am I to roll a six at least once in two throws?", TaskType.MATH),
    ("Solve the equation 4x + 7 = 23.", TaskType.MATH),
    ("How would someone in Madrid say this sentence?", TaskType.TRANSLATION),
    ("Translate this support reply into French.", TaskType.TRANSLATION),
    ("I need a friendly note to invite my neighbours over.", TaskType.WRITING),
    ("Draft an email to the checkout team about the outage.", TaskType.WRITING),
    ("Name the inventor of the electric light bulb.", TaskType.FACTUAL),
    ("What is the capital of France?", TaskType.FACTUAL),
)


@pytest.fixture(scope="module")
def analyzer() -> HybridPromptAnalyzer:
    model_directory = os.environ.get("FULCRUM_MINILM_TEST_MODEL")
    if not model_directory:
        pytest.skip("Set FULCRUM_MINILM_TEST_MODEL to the local MiniLM directory.")

    hybrid = HybridPromptAnalyzer(model_directory)
    assert hybrid.warm_up(), f"Could not load the local MiniLM ONNX export from {model_directory}"
    return hybrid


def test_minilm_improves_task_accuracy_on_held_out_prompts(analyzer):
    heuristic = HeuristicPromptAnalyzer()
    baseline_correct = 0
    hybrid_correct = 0
    misses = []
    for prompt, expected in _CASES:
        baseline_correct += heuristic.analyze(prompt).task_type == expected
        actual = analyzer.analyze(prompt).task_type
        hybrid_correct += actual == expected
        if actual != expected:
            misses.append((prompt, expected.value, actual.value))

    total = len(_CASES)
    print(f"Held-out task accuracy: heuristics {baseline_correct}/{total}, hybrid {hybrid_correct}/{total}")
    assert hybrid_correct > baseline_correct, misses
    assert hybrid_correct / total >= 0.70, misses


def test_minilm_warm_latency_stays_within_cpu_budget(analyzer):
    heuristic = HeuristicPromptAnalyzer()
    prompts = [prompt for prompt, _ in _CASES if heuristic.analyze(prompt).needs_task_refinement]
    assert prompts

    timings = []
    for _ in range(8):
        for prompt in prompts:
            start = perf_counter()
            result = analyzer.analyze(prompt)
            timings.append((perf_counter() - start) * 1_000)
            assert result.reasons[-1].startswith("MiniLM")
            assert result.reasons[-1] != "MiniLM unavailable."

    p95 = sorted(timings)[ceil(0.95 * len(timings)) - 1]
    budget = float(os.environ.get("FULCRUM_MINILM_P95_MS", "100"))
    print(f"Warm fallback latency ({len(timings)} calls): p50 {median(timings):.1f} ms, p95 {p95:.1f} ms")
    assert p95 <= budget
