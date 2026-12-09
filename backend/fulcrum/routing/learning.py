from collections.abc import Mapping
from dataclasses import dataclass
from random import Random
from typing import TYPE_CHECKING

from fulcrum.prompt_analysis import ComplexityLevel

if TYPE_CHECKING:
    from .types import CandidateDecision, Weights


@dataclass(frozen=True)
class FeedbackCounts:
    positive: int = 0
    negative: int = 0


LearningSnapshot = Mapping[tuple[str, str, ComplexityLevel], FeedbackCounts]


@dataclass(frozen=True)
class QualityBelief:
    feedback: FeedbackCounts
    alpha: float
    beta: float

    @property
    def mean(self) -> float:
        return self.alpha / (self.alpha + self.beta)


def quality_belief(prior: float, counts: FeedbackCounts) -> QualityBelief:
    # Keep both Beta parameters positive, including for a catalog score of 0 or 1.
    bounded = min(0.999, max(0.001, prior))
    return QualityBelief(counts, 20 * bounded + counts.positive, 20 * (1 - bounded) + counts.negative)


@dataclass(frozen=True)
class ExplorationDraw:
    model_id: str
    sampled_quality: float
    sampled_score: float


@dataclass(frozen=True)
class ExplorationTrace:
    policy: str
    rate: float
    reason: str
    baseline_model_id: str
    chosen_model_id: str
    considered_model_ids: tuple[str, ...] = ()
    draws: tuple[ExplorationDraw, ...] = ()


class ThompsonExploration:
    """Sample quality only among closely ranked models that clear the quality floor."""

    def __init__(self, rate: float, *, rng: Random | None = None) -> None:
        if not 0 <= rate <= 1:
            raise ValueError("Exploration rate must be between 0 and 1")
        self._rate = rate
        self._rng = rng if rng is not None else Random()

    def choose(
        self,
        ranked: list["CandidateDecision"],
        level: ComplexityLevel,
        weights: "Weights",
        *,
        forced: bool,
        quality_floor: float,
    ) -> ExplorationTrace:
        baseline = ranked[0]
        policy = "thompson-v1"
        if forced or self._rate == 0:
            reason = "forced_model" if forced else "disabled"
            return ExplorationTrace(policy, self._rate, reason, baseline.model_id, baseline.model_id)

        # Apply the floor at every plausible level, using both the base estimate and learned mean.
        contenders = [
            candidate for candidate in ranked
            if baseline.scores[level].total - candidate.scores[level].total <= 0.05
            and candidate.scores[level].quality_belief is not None
            and all(
                score.expected_quality.value is not None
                and min(score.expected_quality.value, score.quality) >= quality_floor
                for score in candidate.scores.values()
            )
        ]
        candidate_ids = tuple(candidate.model_id for candidate in contenders)
        if len(contenders) < 2 or baseline.model_id not in candidate_ids:
            return ExplorationTrace(
                policy, self._rate, "no_safe_near_ties", baseline.model_id, baseline.model_id, candidate_ids,
            )
        if self._rng.random() >= self._rate:
            return ExplorationTrace(policy, self._rate, "baseline", baseline.model_id, baseline.model_id, candidate_ids)

        draws = []
        for candidate in contenders:
            score = candidate.scores[level]
            belief = score.quality_belief
            assert belief is not None
            quality = self._rng.betavariate(belief.alpha, belief.beta)
            total = score.total + weights.quality * (quality - score.quality)
            draws.append(ExplorationDraw(candidate.model_id, quality, total))

        chosen = max(draws, key=lambda draw: draw.sampled_score)
        return ExplorationTrace(
            policy, self._rate, "sampled", baseline.model_id, chosen.model_id, candidate_ids, tuple(draws),
        )
