from collections.abc import Callable
from dataclasses import replace
import logging
from pathlib import Path
from threading import Lock
from typing import Protocol

from .examples import TASK_EXAMPLES
from .heuristic import HeuristicPromptAnalyzer, _request_text
from .minilm import MiniLMEncoder
from .types import AttachmentKind, PromptAnalysis, TaskType


logger = logging.getLogger(__name__)


class TextEncoder(Protocol):
    def encode(self, texts: list[str]) -> list[list[float]]:
        """Return unit-length vectors in the same order as the input texts."""
        ...


class _ExampleMatcher:
    def __init__(self, encoder: TextEncoder) -> None:
        self._encoder = encoder
        examples = [(task, text) for task, texts in TASK_EXAMPLES.items() for text in texts]
        vectors = encoder.encode([text for _, text in examples])
        self._examples = tuple(
            (task, vector) for (task, _), vector in zip(examples, vectors, strict=True)
        )

    def best_match(self, text: str) -> tuple[TaskType, float, float]:
        query, = self._encoder.encode([text])
        scores: dict[TaskType, float] = {}
        for task, example in self._examples:
            similarity = sum(left * right for left, right in zip(query, example, strict=True))
            scores[task] = max(scores.get(task, -1.0), similarity)

        best, runner_up = sorted(scores, key=scores.__getitem__, reverse=True)[:2]
        return best, scores[best], scores[best] - scores[runner_up]


class HybridPromptAnalyzer(HeuristicPromptAnalyzer):
    """Use local MiniLM only when task wording leaves room for refinement."""

    def __init__(
        self,
        model_directory: str | Path = ".model-cache/minilm",
        *,
        minimum_similarity: float = 0.40,
        minimum_margin: float = 0.06,
        load_encoder: Callable[[Path], TextEncoder] = MiniLMEncoder,
    ) -> None:
        if not (0 <= minimum_similarity <= 1 and 0 <= minimum_margin <= 2):
            raise ValueError("Similarity must be in [0, 1] and margin must be in [0, 2].")

        self._model_directory = Path(model_directory)
        self._minimum_similarity = minimum_similarity
        self._minimum_margin = minimum_margin
        self._load_encoder = load_encoder
        self._load_lock = Lock()
        self._load_attempted = False
        self._matcher: _ExampleMatcher | None = None

    def warm_up(self) -> bool:
        """Load the model and embed the examples once per analyzer instance."""
        return self._get_matcher() is not None

    def _get_matcher(self) -> _ExampleMatcher | None:
        # Keep parallel requests from building duplicate sessions during first use.
        with self._load_lock:
            if not self._load_attempted:
                self._load_attempted = True
                try:
                    self._matcher = _ExampleMatcher(self._load_encoder(self._model_directory))
                except Exception as error:
                    logger.warning("MiniLM could not be loaded (%s). Using heuristics.", type(error).__name__)
            return self._matcher

    def analyze(
        self,
        prompt: str,
        *,
        attachments: tuple[AttachmentKind, ...] = (),
    ) -> PromptAnalysis:
        heuristic = super().analyze(prompt, attachments=attachments)
        if not heuristic.needs_task_refinement:
            return heuristic

        matcher = self._get_matcher()
        if matcher is None:
            return replace(heuristic, reasons=heuristic.reasons + ("MiniLM unavailable.",))

        try:
            task, similarity, margin = matcher.best_match(_request_text(prompt))
        except Exception as error:
            with self._load_lock:
                if self._matcher is matcher:
                    self._matcher = None
                    logger.warning("MiniLM inference failed (%s). Using heuristics.", type(error).__name__)
            return replace(heuristic, reasons=heuristic.reasons + ("MiniLM unavailable.",))

        if similarity < self._minimum_similarity or margin < self._minimum_margin:
            return replace(heuristic, reasons=heuristic.reasons + ("MiniLM match was inconclusive.",))

        result = self._analyze(prompt, attachments, semantic_task=task)
        reason = f"MiniLM task match had cosine similarity {similarity:.2f} and lead {margin:.2f}."
        return replace(result, reasons=result.reasons + (reason,))
