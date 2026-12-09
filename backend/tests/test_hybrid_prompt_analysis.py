from math import sqrt

import pytest

from fulcrum.prompt_analysis import (
    AttachmentKind,
    Capability,
    ComplexityLevel,
    HeuristicPromptAnalyzer,
    HybridPromptAnalyzer,
    TaskType,
)
from fulcrum.prompt_analysis.examples import TASK_EXAMPLES


_PARAPHRASE = "How should the moving parts fit together? Return JSON."
_TASKS_BY_EXAMPLE = {example: task for task, examples in TASK_EXAMPLES.items() for example in examples}


def task_vector(task: TaskType) -> list[float]:
    return [float(candidate == task) for candidate in TaskType]


class FakeEncoder:
    def __init__(self, query_vector: list[float] | None = None) -> None:
        self.batches: list[list[str]] = []
        self.query_vector = query_vector if query_vector is not None else task_vector(TaskType.SYSTEM_DESIGN)

    def encode(self, texts: list[str]) -> list[list[float]]:
        self.batches.append(texts)
        return [
            task_vector(_TASKS_BY_EXAMPLE[text]) if text in _TASKS_BY_EXAMPLE else self.query_vector
            for text in texts
        ]


@pytest.mark.parametrize(
    "prompt",
    ["What is the capital of France?", "Fix my code.", "", "Analyze this dataset."],
)
def test_heuristic_fast_path_does_not_load_the_model(prompt):
    def unexpected_load(_):
        pytest.fail("The fast path should never load MiniLM.")

    heuristic = HeuristicPromptAnalyzer()
    hybrid = HybridPromptAnalyzer(load_encoder=unexpected_load)

    assert hybrid.analyze(prompt) == heuristic.analyze(prompt)


def test_semantic_match_recalculates_complexity_and_preserves_requirements():
    encoder = FakeEncoder()
    analyzer = HybridPromptAnalyzer(load_encoder=lambda _: encoder)

    result = analyzer.analyze(_PARAPHRASE, attachments=(AttachmentKind.IMAGE,))

    assert result.task_type == TaskType.SYSTEM_DESIGN
    assert result.complexity == 0.48
    assert result.complexity_level == ComplexityLevel.MEDIUM
    assert result.required_capabilities == {Capability.STRUCTURED_OUTPUT, Capability.VISION}
    assert result.uncertainty < HeuristicPromptAnalyzer().analyze(_PARAPHRASE).uncertainty
    assert not result.needs_task_refinement
    assert any("cosine similarity" in reason for reason in result.reasons)
    assert encoder.batches[-1] == [_PARAPHRASE]


def test_competing_task_rules_can_also_use_the_model():
    encoder = FakeEncoder(task_vector(TaskType.TRANSLATION))
    analyzer = HybridPromptAnalyzer(load_encoder=lambda _: encoder)

    result = analyzer.analyze("Summarize the passage and translate it into French.")

    assert result.task_type == TaskType.TRANSLATION
    assert len(encoder.batches) == 2


def test_precomputes_examples_once_and_embeds_only_uncertain_prompts():
    encoder = FakeEncoder()
    analyzer = HybridPromptAnalyzer(load_encoder=lambda _: encoder)

    assert analyzer.warm_up()
    analyzer.analyze("What is the capital of France?")
    analyzer.analyze(_PARAPHRASE)
    analyzer.analyze(_PARAPHRASE)
    assert analyzer.warm_up()

    assert encoder.batches == [list(_TASKS_BY_EXAMPLE), [_PARAPHRASE], [_PARAPHRASE]]


@pytest.mark.parametrize("weak_match", [True, False], ids=["low-similarity", "close-tie"])
def test_inconclusive_semantic_result_keeps_the_heuristic(weak_match):
    if weak_match:
        vector = task_vector(TaskType.GENERAL)
    else:
        vector = [
            1 / sqrt(2) if task in (TaskType.CODING, TaskType.WRITING) else 0.0
            for task in TaskType
        ]
    analyzer = HybridPromptAnalyzer(load_encoder=lambda _: FakeEncoder(vector))

    baseline = HeuristicPromptAnalyzer().analyze(_PARAPHRASE)
    result = analyzer.analyze(_PARAPHRASE)

    assert result.task_type == baseline.task_type
    assert result.uncertainty == baseline.uncertainty
    assert result.needs_task_refinement
    assert result.reasons[-1] == "MiniLM match was inconclusive."


@pytest.mark.parametrize("error", [FileNotFoundError, ImportError, RuntimeError])
def test_model_loading_failure_is_cached_and_returns_heuristic(error, caplog):
    attempts = []

    def broken_loader(path):
        attempts.append(path)
        raise error("Missing or invalid model files or dependencies")

    analyzer = HybridPromptAnalyzer(load_encoder=broken_loader)

    assert not analyzer.warm_up()
    first = analyzer.analyze(_PARAPHRASE)
    assert analyzer.analyze(_PARAPHRASE) == first
    assert first.task_type == TaskType.GENERAL
    assert first.reasons[-1] == "MiniLM unavailable."
    assert len(attempts) == 1
    assert caplog.text.count("MiniLM could not be loaded") == 1


def test_failed_inference_disables_model_and_keeps_heuristics(caplog):
    class BrokenAfterLoad(FakeEncoder):
        def encode(self, texts):
            if self.batches:
                raise RuntimeError("ONNX session stopped working")
            return super().encode(texts)

    analyzer = HybridPromptAnalyzer(load_encoder=lambda _: BrokenAfterLoad())

    assert analyzer.warm_up()
    assert analyzer.analyze(_PARAPHRASE).reasons[-1] == "MiniLM unavailable."
    assert not analyzer.warm_up()
    assert analyzer.analyze(_PARAPHRASE).task_type == TaskType.GENERAL
    assert caplog.text.count("MiniLM inference failed") == 1
