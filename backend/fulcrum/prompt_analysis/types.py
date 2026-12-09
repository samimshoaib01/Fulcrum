from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol


class TaskType(StrEnum):
    CODING = "coding"
    SYSTEM_DESIGN = "system_design"
    DATA_ANALYSIS = "data_analysis"
    MATH = "math"
    SUMMARIZATION = "summarization"
    TRANSLATION = "translation"
    WRITING = "writing"
    FACTUAL = "factual"
    GENERAL = "general"


class ComplexityLevel(StrEnum):
    EASY = "easy"
    MEDIUM = "medium"
    HARD = "hard"


class Capability(StrEnum):
    VISION = "vision"
    AUDIO_INPUT = "audio_input"
    FILE_INPUT = "file_input"
    WEB_SEARCH = "web_search"
    TOOL_CALLING = "tool_calling"
    STRUCTURED_OUTPUT = "structured_output"


class AttachmentKind(StrEnum):
    IMAGE = "image"
    AUDIO = "audio"
    FILE = "file"


@dataclass(frozen=True)
class PromptAnalysis:
    """Scores range from 0 to 1. Higher uncertainty means weaker evidence.

    Task refinement is useful when the request is actionable and its task cues
    are weak or conflicting. Complexity uncertainty alone does not require it.
    """

    task_type: TaskType
    complexity: float
    complexity_level: ComplexityLevel
    required_capabilities: frozenset[Capability]
    uncertainty: float
    plausible_complexity_levels: tuple[ComplexityLevel, ...]
    reasons: tuple[str, ...]
    needs_task_refinement: bool = False
    needs_complexity_refinement: bool = False
    needs_clarification: bool = False


class PromptAnalyzer(Protocol):
    """Shared contract for heuristic, semantic, and LLM-based analyzers."""

    def analyze(
        self,
        prompt: str,
        *,
        attachments: tuple[AttachmentKind, ...] = (),
    ) -> PromptAnalysis:
        ...
