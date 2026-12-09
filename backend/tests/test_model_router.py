from dataclasses import replace
from decimal import Decimal

import pytest

from fulcrum.model_catalog import MeasuredValue, ModelCatalog, ModelMeasurements, Provider
from fulcrum.prompt_analysis import Capability, ComplexityLevel, HeuristicPromptAnalyzer
from fulcrum.routing import ModelRouter, Preference, RoutingOptions


_MEDIUM = ComplexityLevel.MEDIUM
_HARD = ComplexityLevel.HARD


def _spec(input_price, output_price, latency, medium, hard, **overrides):
    return {
        "provider": "mock",
        "provider_model": "test-model",
        "context_window_tokens": 8192,
        "max_output_tokens": 2048,
        "input_usd_per_million_tokens": input_price,
        "output_usd_per_million_tokens": output_price,
        "estimated_p95_latency_ms": latency,
        "quality": {"coding": {"medium": medium, "hard": hard}},
        **overrides,
    }


@pytest.fixture
def profiles():
    return {
        "mock:a": _spec("0.60", "0.80", 900, 0.72, 0.0),
        "mock:b": _spec("1.50", "2.00", 300, 0.80, 1.0),
        "mock:c": _spec("2.00", "4.00", 950, 0.99, 0.99),
    }


@pytest.fixture
def analysis():
    return HeuristicPromptAnalyzer().analyze("Debug this Python function and add a regression test.")


def _router(profiles, providers=(Provider.MOCK,)):
    return ModelRouter(ModelCatalog.model_validate({"models": profiles}), providers)


def _by_id(decision):
    return {candidate.model_id: candidate for candidate in decision.candidates}


@pytest.mark.parametrize(("mode", "winner", "fallbacks"), [
    (Preference.COST, "mock:a", ("mock:b", "mock:c")),
    (Preference.SPEED, "mock:b", ("mock:a", "mock:c")),
    (Preference.QUALITY, "mock:c", ("mock:b", "mock:a")),
    (Preference.BALANCED, "mock:b", ("mock:a", "mock:c")),
])
def test_preferences_rank_models_and_explain_the_order(profiles, analysis, mode, winner, fallbacks):
    result = _router(profiles).route(
        analysis, 1000, RoutingOptions(preference=mode, expected_output_tokens=500)
    )

    assert result.status == "selected"
    assert result.selected_model_id == winner
    assert result.fallback_model_ids == fallbacks
    candidates = _by_id(result)
    chosen = candidates[winner]
    assert chosen.status == "selected"
    assert chosen.reasons[0].code == "top_rank"
    assert chosen.scores[_MEDIUM].expected_quality.source == "estimate"
    assert chosen.scores[_MEDIUM].p95_latency_ms.source == "estimate"
    for rank, model_id in enumerate(fallbacks, start=2):
        candidate = candidates[model_id]
        assert candidate.status == "fallback"
        assert candidate.rank == rank
        assert candidate.reasons[0].code == "lower_score"


def test_hard_requirements_are_checked_before_scoring_or_reading_measurements(profiles, analysis):
    profiles["mock:a"].update(enabled=False, max_output_tokens=128, context_window_tokens=256)
    profiles["mock:b"]["capabilities"] = ["vision"]
    profiles["mock:c"]["capabilities"] = ["vision"]

    def unexpected_measurements(*_):
        pytest.fail("A structurally rejected model should never be scored.")

    result = _router(profiles, providers=()).route(
        analysis,
        1000,
        RoutingOptions(
            preference=Preference.QUALITY,
            max_output_tokens=600,
            max_cost_usd=Decimal("0.001"),
            required_capabilities={Capability.VISION},
        ),
        measurements=unexpected_measurements,
    )

    assert result.status == "no_eligible_models"
    assert result.selected_model_id is None
    assert result.fallback_model_ids == ()
    assert result.reasons[-1].code == "no_eligible_models"
    assert result.required_capabilities == (Capability.VISION,)
    candidates = _by_id(result)
    assert {r.code for r in candidates["mock:a"].reasons} == {
        "disabled", "provider_unavailable", "missing_capabilities",
        "output_limit_exceeded", "context_window_exceeded", "budget_exceeded",
    }
    assert all(candidate.status == "rejected" and not candidate.scores for candidate in candidates.values())


def test_budget_checks_reserved_output_and_score_uses_expected_output(profiles, analysis):
    result = _router(profiles).route(
        analysis, 1000, RoutingOptions(
            expected_output_tokens=100, max_output_tokens=500, max_cost_usd=Decimal("0.001"),
        ),
    )

    candidate = _by_id(result)["mock:a"]
    assert result.selected_model_id == "mock:a"
    assert candidate.expected_cost_usd == Decimal("0.00068")
    assert candidate.reserved_cost_usd == Decimal("0.001")
    assert candidate.scores[_MEDIUM].affordability == pytest.approx(1 - 0.00068 / 0.006)
    assert result.fallback_model_ids == ()


def test_unknown_quality_is_visible_and_cannot_clear_an_explicit_floor(profiles, analysis):
    profiles["mock:c"]["quality"] = {}
    router = _router(profiles)
    without_floor = _by_id(router.route(analysis, 1000))["mock:c"]
    assert without_floor.scores[_MEDIUM].expected_quality.value is None
    assert without_floor.scores[_MEDIUM].expected_quality.source == "unknown"
    assert without_floor.scores[_MEDIUM].quality == 0.35

    result = router.route(analysis, 1000, RoutingOptions(min_quality=0.75))
    candidates = _by_id(result)
    assert result.selected_model_id == "mock:b"
    assert candidates["mock:c"].reasons[0].code == "quality_unknown"
    assert candidates["mock:a"].reasons[0].code == "quality_below_minimum"


def test_when_ranks_disagree_uncertainty_can_change_the_winner_and_fallbacks(profiles, analysis):
    uncertain = replace(analysis, plausible_complexity_levels=(_MEDIUM, _HARD), uncertainty=0.55)
    options = RoutingOptions(preference=Preference.COST, expected_output_tokens=500)
    router = _router(profiles)

    assert router.route(analysis, 1000, options).selected_model_id == "mock:a"
    result = router.route(uncertain, 1000, options)

    assert result.selected_model_id == "mock:b"
    assert result.ranking_level == _HARD
    assert result.fallback_model_ids == ("mock:c",)
    assert result.reasons[0].code == "complexity_safeguard"
    assert _by_id(result)["mock:a"].reasons[0].code == "quality_below_minimum"


def test_keeps_the_primary_winner_when_it_clears_the_uncertainty_floor(profiles, analysis):
    profiles["mock:b"]["quality"]["coding"]["hard"] = 0.74
    profiles["mock:c"]["quality"]["coding"]["medium"] = 0.75
    uncertain = replace(analysis, plausible_complexity_levels=(_MEDIUM, _HARD))

    result = _router(profiles).route(
        uncertain, 1000, RoutingOptions(preference=Preference.QUALITY, expected_output_tokens=500)
    )

    assert result.selected_model_id == "mock:b"
    assert result.ranking_level == _MEDIUM
    assert result.fallback_model_ids == ("mock:c",)
    assert result.reasons[0].code == "complexity_safeguard"


def test_uncertainty_can_leave_no_eligible_model(profiles, analysis):
    profiles["mock:b"]["quality"]["coding"].update(medium=0.63, hard=0.65)
    profiles["mock:c"]["quality"]["coding"].update(medium=0.75, hard=0.4)
    uncertain = replace(analysis, plausible_complexity_levels=(_MEDIUM, _HARD))
    options = RoutingOptions(preference=Preference.QUALITY, expected_output_tokens=500)

    result = _router(profiles).route(uncertain, 1000, options)

    assert result.status == "no_eligible_models"
    assert result.selected_model_id is None
    assert result.fallback_model_ids == ()
    assert [reason.code for reason in result.reasons] == ["complexity_safeguard", "no_eligible_models"]
    assert all(c.reasons[0].code == "quality_below_minimum" for c in result.candidates)


def test_same_top_model_at_both_levels_routes_normally(profiles, analysis):
    uncertain = replace(analysis, plausible_complexity_levels=(_MEDIUM, _HARD))
    result = _router(profiles).route(uncertain, 1000, RoutingOptions(preference=Preference.SPEED))

    assert result.selected_model_id == "mock:b"
    assert result.ranking_level == _MEDIUM
    assert result.reasons == ()


def test_explicit_quality_floor_must_clear_every_plausible_level(profiles, analysis):
    uncertain = replace(analysis, plausible_complexity_levels=(_MEDIUM, _HARD))
    result = _router(profiles).route(uncertain, 1000, RoutingOptions(min_quality=0.60))

    assert _by_id(result)["mock:a"].reasons[0].code == "quality_below_minimum"
    assert "Hard" in _by_id(result)["mock:a"].reasons[0].message
    assert "mock:a" not in result.fallback_model_ids


def test_ranking_uses_measurements_and_reports_sources(profiles, analysis):
    def measured(model_id, task, level):
        assert task == analysis.task_type and level == _MEDIUM
        if model_id == "mock:c":
            return ModelMeasurements(p95_latency_ms=MeasuredValue(40, 25))
        return ModelMeasurements()

    result = _router(profiles).route(
        analysis, 1000, RoutingOptions(preference=Preference.SPEED), measurements=measured,
    )

    assert result.selected_model_id == "mock:c"
    score = _by_id(result)["mock:c"].scores[_MEDIUM]
    assert score.p95_latency_ms.source == "measured"
    assert score.p95_latency_ms.sample_count == 25


def test_ties_have_a_stable_order_independent_of_catalog_order(profiles, analysis):
    result = _router({"mock:z": profiles["mock:b"], "mock:b": profiles["mock:b"]}).route(analysis, 1000)

    assert result.selected_model_id == "mock:b"
    assert result.fallback_model_ids == ("mock:z",)
    assert _by_id(result)["mock:z"].reasons[0].code == "tie_break"


def test_adding_a_model_does_not_rescale_existing_scores(profiles, analysis):
    original = _by_id(_router(profiles).route(analysis, 1000))
    profiles["mock:new"] = _spec("5.00", "8.00", 5000, 0.50, 0.20)
    updated = _by_id(_router(profiles).route(analysis, 1000))

    assert updated["mock:a"].scores == original["mock:a"].scores
    assert updated["mock:b"].scores == original["mock:b"].scores
    assert updated["mock:new"].scores[_MEDIUM].speed == 0
