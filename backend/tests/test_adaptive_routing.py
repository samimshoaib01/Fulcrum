from decimal import Decimal
from random import Random

import pytest

from fulcrum.model_catalog import ModelCatalog, Provider
from fulcrum.prompt_analysis import ComplexityLevel, HeuristicPromptAnalyzer
from fulcrum.routing import ModelRouter, RoutingOptions, RoutingRules
from fulcrum.routing.learning import FeedbackCounts, ThompsonExploration


_PROMPT = "What is the capital of France?"
_EASY = ComplexityLevel.EASY


class ControlledRandom(Random):
    def __init__(self, roll=0.0):
        super().__init__(0)
        self.roll = roll
        self.calls = 0

    def random(self):
        return self.roll

    def betavariate(self, alpha, beta):
        self.calls += 1
        return 0.72 if alpha > 15.8 else 0.96


@pytest.fixture
def router():
    common = {
        "provider": "mock", "context_window_tokens": 4096, "max_output_tokens": 1024,
        "input_usd_per_million_tokens": "0.10", "output_usd_per_million_tokens": "0.10",
        "estimated_p95_latency_ms": 10,
    }
    return ModelRouter(ModelCatalog.model_validate({"models": {
        "mock:a": {**common, "provider_model": "version-a", "quality": {"factual": {"default": 0.80}}},
        "mock:b": {**common, "provider_model": "version-b", "quality": {"factual": {"default": 0.78}}},
        "mock:c": {
            **common, "provider_model": "version-c",
            "quality": {"factual": {"default": 0.60}}, "output_usd_per_million_tokens": "20",
        },
    }}), {Provider.MOCK})


def _analysis():
    return HeuristicPromptAnalyzer().analyze(_PROMPT)


def test_thompson_sampling_only_reorders_surviving_close_candidates(router):
    rng = ControlledRandom()
    result = router.route(_analysis(), 32, learning={}, exploration=ThompsonExploration(1, rng=rng))

    assert result.selected_model_id == "mock:b"
    assert result.fallback_model_ids == ("mock:a", "mock:c")
    assert result.exploration.baseline_model_id == "mock:a"
    assert result.exploration.considered_model_ids == ("mock:a", "mock:b")
    assert [draw.sampled_quality for draw in result.exploration.draws] == [0.72, 0.96]
    chosen = next(model for model in result.candidates if model.status == "selected")
    assert chosen.reasons[0].code == "thompson_sample"
    assert chosen.scores[_EASY].quality == 0.78


@pytest.mark.parametrize(("rate", "roll", "reason"), [
    (0, 0, "disabled"),
    (0.05, 0.06, "baseline"),
])
def test_exploration_rate_can_keep_the_deterministic_result(router, rate, roll, reason):
    rng = ControlledRandom(roll)
    result = router.route(_analysis(), 32, learning={}, exploration=ThompsonExploration(rate, rng=rng))

    assert result.selected_model_id == "mock:a"
    assert result.exploration.reason == reason
    assert rng.calls == 0


def test_force_rules_budget_and_minimum_quality_precede_sampling(router):
    rng = ControlledRandom()
    exploration = ThompsonExploration(1, rng=rng)
    force = RoutingRules.model_validate({
        "rules": [{"id": "force", "action": {"type": "force_model", "model_id": "mock:b"}}],
    })
    forced = router.route(_analysis(), 32, rules=force, learning={}, exploration=exploration)
    assert forced.selected_model_id == "mock:b"
    assert forced.exploration.reason == "forced_model"
    assert forced.fallback_model_ids == ()

    restricted = router.route(
        _analysis(), 32, RoutingOptions(min_quality=0.79, max_cost_usd=Decimal("0.0001")),
        learning={}, exploration=exploration,
    )
    assert restricted.selected_model_id == "mock:a"
    assert restricted.exploration.reason == "no_safe_near_ties"
    assert {model.model_id for model in restricted.candidates if model.status == "rejected"} == {"mock:b", "mock:c"}
    assert rng.calls == 0


def test_feedback_updates_scoring_only_for_the_matching_model_version(router):
    result = router.route(_analysis(), 32, learning={
        ("mock:a", "version-a", _EASY): FeedbackCounts(negative=1),
        ("mock:b", "retired-version", _EASY): FeedbackCounts(negative=100),
        ("mock:b", "version-b", ComplexityLevel.HARD): FeedbackCounts(negative=100),
    })

    assert result.selected_model_id == "mock:b"
    scores = {model.model_id: model.scores[_EASY] for model in result.candidates}
    assert scores["mock:a"].quality == pytest.approx(16 / 21)
    assert scores["mock:a"].expected_quality.value == 0.80
    assert scores["mock:a"].quality_belief.feedback.negative == 1
    assert scores["mock:b"].quality == 0.78
