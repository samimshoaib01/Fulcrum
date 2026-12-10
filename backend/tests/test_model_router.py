from dataclasses import replace
from decimal import Decimal

import pytest

from fulcrum.config import Settings
from fulcrum.model_catalog import MeasuredValue, ModelCatalog, ModelMeasurements, Provider, load_model_catalog
from fulcrum.prompt_analysis import Capability, ComplexityLevel, HeuristicPromptAnalyzer
from fulcrum.routing import ModelRouter, Preference, RoutingOptions
from fulcrum.routing.rules import RoutingRules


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
    assert candidate.scores[_MEDIUM].affordability == 0.5
    assert result.normalization.cost_pivot_usd == Decimal("0.00068")
    assert candidate.output_tokens_source == "provided"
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


def test_eligible_medians_rescale_smoothly_and_preserve_outlier_order(profiles, analysis):
    original = _router(profiles).route(analysis, 1000)
    profiles["mock:new"] = _spec("5.00", "8.00", 5000, 0.50, 0.20)
    updated = _router(profiles).route(analysis, 1000)
    assert original.normalization.latency_pivots_ms[_MEDIUM] == 900
    assert updated.normalization.latency_pivots_ms[_MEDIUM] == 925
    assert updated.normalization.cost_pivot_usd == Decimal("0.002518")
    candidates = _by_id(updated)
    outlier = candidates["mock:new"].scores[_MEDIUM]
    assert outlier.speed == pytest.approx(925 / 5925)
    assert 0 < outlier.affordability < candidates["mock:c"].scores[_MEDIUM].affordability

    profiles["mock:new"]["enabled"] = False
    rejected = _router(profiles).route(analysis, 1000)
    assert rejected.normalization == original.normalization
    assert _by_id(rejected)["mock:b"].scores == _by_id(original)["mock:b"].scores


def test_cost_estimates_use_observed_output_with_limits_and_explicit_override(profiles, analysis):
    def measured(model_id, *_):
        count = 19 if model_id == "mock:b" else 20
        return ModelMeasurements(median_output_tokens=MeasuredValue(40, count))

    router = _router(profiles)
    measured_costs = _by_id(router.route(analysis, 1000, measurements=measured))
    assert measured_costs["mock:a"].expected_cost_usd == Decimal("0.000632")
    assert measured_costs["mock:a"].output_tokens_source == "measured"
    assert measured_costs["mock:b"].expected_output_tokens == 256
    assert measured_costs["mock:b"].output_tokens_source == "estimate"

    capped = _by_id(router.route(analysis, 1000, RoutingOptions(max_output_tokens=20), measurements=measured))
    assert capped["mock:a"].expected_output_tokens == 20
    assert capped["mock:a"].expected_cost_usd == capped["mock:a"].reserved_cost_usd
    explicit = _by_id(router.route(analysis, 1000, RoutingOptions(expected_output_tokens=80), measurements=measured))
    assert explicit["mock:a"].expected_output_tokens == 80
    assert explicit["mock:a"].output_tokens_source == "provided"


def test_free_and_paid_models_keep_distinct_affordability(profiles, analysis):
    profiles["mock:a"].update(input_usd_per_million_tokens="0", output_usd_per_million_tokens="0")
    result = _router(profiles).route(analysis, 1000)
    assert result.normalization.cost_pivot_usd == Decimal("0.002518")
    scores = {key: candidate.scores[_MEDIUM].affordability for key, candidate in _by_id(result).items()}
    assert scores["mock:a"] == 1 > scores["mock:b"] > scores["mock:c"] > 0


def _rules(*rules):
    return RoutingRules.model_validate({"rules": rules})


def _model_rule(rule_id, action, model_id, *, when=None, **options):
    return {
        "id": rule_id,
        "when": when or {},
        "action": {"type": action, "model_id": model_id, **options},
    }


def test_matching_preference_boosts_weighted_score_and_preserves_fallbacks(profiles, analysis):
    router = _router(profiles)
    options = RoutingOptions(expected_output_tokens=500)
    baseline = router.route(analysis, 1000, options)
    rules = _rules(
        _model_rule("writing-only", "prefer_model", "mock:c", when={"task_type": "writing"}),
        _model_rule("coding", "prefer_model", "mock:a", when={"task_type": "coding"}),
        _model_rule("later", "prefer_model", "mock:c"),
    )

    result = router.route(analysis, 1000, options, rules=rules)

    assert baseline.selected_model_id == "mock:b"
    assert result.selected_model_id == "mock:a"
    assert result.fallback_model_ids == ("mock:b", "mock:c")
    selected = _by_id(result)["mock:a"]
    assert selected.scores[_MEDIUM].preference_boost == 0.10
    assert selected.scores[_MEDIUM].total == pytest.approx(
        _by_id(baseline)["mock:a"].scores[_MEDIUM].total + 0.10
    )
    assert selected.reasons[-1].code == "preferred_by_rule"
    assert selected.reasons[-1].rule_ids == ("coding",)
    assert [(item.rule_id, item.status) for item in result.rule_trace] == [
        ("coding", "applied"), ("later", "skipped"),
    ]


def test_force_selects_only_the_required_model_and_takes_priority_over_preferences(profiles, analysis):
    rules = _rules(
        _model_rule("prefer-a", "prefer_model", "mock:a"),
        _model_rule("force-c", "force_model", "mock:c"),
        _model_rule("force-b-later", "force_model", "mock:b"),
    )

    result = _router(profiles).route(analysis, 1000, RoutingOptions(preference=Preference.COST), rules=rules)

    assert result.selected_model_id == "mock:c"
    assert result.fallback_model_ids == ()
    assert _by_id(result)["mock:c"].reasons[0].code == "forced_by_rule"
    assert _by_id(result)["mock:a"].reasons[-1].rule_ids == ("force-c",)
    assert [(item.rule_id, item.status) for item in result.rule_trace] == [
        ("prefer-a", "skipped"), ("force-c", "applied"), ("force-b-later", "skipped"),
    ]


def test_an_ineligible_forced_model_leaves_no_fallback(profiles, analysis):
    profiles["mock:b"]["capabilities"] = ["vision"]
    result = _router(profiles).route(
        analysis,
        1000,
        RoutingOptions(required_capabilities={Capability.VISION}),
        rules=_rules(_model_rule("force-a", "force_model", "mock:a")),
    )

    assert result.status == "no_eligible_models"
    assert result.selected_model_id is None
    assert result.fallback_model_ids == ()
    assert result.reasons[0].code == "forced_model_ineligible"
    assert result.reasons[0].rule_ids == ("force-a",)
    assert _by_id(result)["mock:a"].reasons[0].code == "missing_capabilities"
    assert _by_id(result)["mock:b"].reasons[-1].code == "other_model_forced"


def test_exclusions_and_cost_caps_still_apply_to_a_forced_model(profiles, analysis):
    rules = _rules(
        _model_rule("force-a", "force_model", "mock:a"),
        _model_rule("excluded-a", "exclude_model", "mock:a"),
        {"id": "cap", "action": {"type": "max_cost", "max_cost_usd": "0.0001"}},
    )

    result = _router(profiles).route(analysis, 1000, rules=rules)

    assert result.status == "no_eligible_models"
    assert result.fallback_model_ids == ()
    reasons = _by_id(result)["mock:a"].reasons
    assert [(reason.code, reason.rule_ids) for reason in reasons] == [
        ("excluded_by_rule", ("excluded-a",)), ("budget_exceeded", ("cap",)),
    ]


def test_excluded_preferred_model_cannot_enter_the_fallback_order(profiles, analysis):
    rules = _rules(
        _model_rule("prefer", "prefer_model", "mock:c"),
        _model_rule("exclude", "exclude_model", "mock:c"),
    )

    result = _router(profiles).route(analysis, 1000, rules=rules)

    assert "mock:c" not in (result.selected_model_id, *result.fallback_model_ids)
    assert result.rule_trace[0].status == "skipped"
    assert _by_id(result)["mock:c"].reasons[0].rule_ids == ("exclude",)


def test_lowest_cost_cap_wins_and_trace_names_the_binding_rule(profiles, analysis):
    rules = _rules(
        {"id": "loose", "action": {"type": "max_cost", "max_cost_usd": "0.0030"}},
        {"id": "tight", "action": {"type": "max_cost", "max_cost_usd": "0.0010"}},
    )
    result = _router(profiles).route(
        analysis, 1000, RoutingOptions(max_cost_usd="0.0025", max_output_tokens=500), rules=rules,
    )

    assert result.max_cost_usd == Decimal("0.0025")
    assert result.effective_max_cost_usd == Decimal("0.0010")
    assert result.selected_model_id == "mock:a"
    assert _by_id(result)["mock:b"].reasons[0].rule_ids == ("tight",)
    assert [trace.status for trace in result.rule_trace] == ["skipped", "applied"]

    stricter = _router(profiles).route(
        analysis, 1000, RoutingOptions(max_cost_usd="0.0001"), rules=rules,
    )
    assert stricter.status == "no_eligible_models"
    assert all(trace.status == "skipped" for trace in stricter.rule_trace)
    assert stricter.effective_max_cost_usd == Decimal("0.0001")


def test_easy_only_rule_waits_until_easy_is_the_only_plausible_level(profiles, analysis):
    easy = ComplexityLevel.EASY
    rules = _rules(
        {"id": "easy-cap", "when": {"complexity": "easy"},
         "action": {"type": "max_cost", "max_cost_usd": "0.0001"}},
    )
    router = _router(profiles)
    ambiguous = replace(analysis, complexity_level=easy, plausible_complexity_levels=(easy, _MEDIUM))
    certain = replace(ambiguous, plausible_complexity_levels=(easy,))

    assert router.route(ambiguous, 1000, rules=rules).rule_trace == ()
    result = router.route(certain, 1000, rules=rules)
    assert result.status == "no_eligible_models"
    assert result.rule_trace[0].rule_id == "easy-cap"


def test_force_and_boost_cannot_bypass_the_complexity_safeguard(profiles, analysis):
    router = _router(profiles)
    ambiguous = replace(analysis, plausible_complexity_levels=(_MEDIUM, _HARD))
    options = RoutingOptions(preference=Preference.COST, expected_output_tokens=500)
    forced = router.route(ambiguous, 1000, options, rules=_rules(
        _model_rule("force-weak-model", "force_model", "mock:a"),
    ))
    preferred = router.route(ambiguous, 1000, options, rules=_rules(
        _model_rule("prefer-weak-model", "prefer_model", "mock:a", boost=1.0),
    ))

    assert forced.status == "no_eligible_models"
    assert forced.fallback_model_ids == ()
    assert _by_id(forced)["mock:a"].reasons[0].code == "quality_below_minimum"
    assert preferred.selected_model_id == "mock:b"
    assert preferred.rule_trace[0].status == "skipped"


def test_force_rule_pointing_to_a_removed_model_fails_closed(profiles, analysis):
    result = _router(profiles).route(
        analysis, 1000, rules=_rules(_model_rule("removed-model", "force_model", "mock:removed")),
    )

    assert result.status == "no_eligible_models"
    assert result.reasons[0].code == "forced_model_missing"
    assert result.reasons[0].rule_ids == ("removed-model",)
    assert all(model.reasons[-1].code == "other_model_forced" for model in result.candidates)


def test_rules_cannot_create_a_risky_choice_when_the_unadjusted_winner_is_stable(profiles, analysis):
    ambiguous = replace(analysis, plausible_complexity_levels=(_MEDIUM, _HARD))
    options = RoutingOptions(expected_output_tokens=500)
    router = _router(profiles)
    baseline = router.route(ambiguous, 1000, options)
    assert baseline.selected_model_id == "mock:b"
    assert baseline.reasons == ()

    preferred = router.route(ambiguous, 1000, options, rules=_rules(
        _model_rule("boost", "prefer_model", "mock:a"),
    ))
    forced = router.route(ambiguous, 1000, options, rules=_rules(
        _model_rule("force", "force_model", "mock:a"),
    ))

    assert preferred.selected_model_id == "mock:b"
    assert preferred.rule_trace[0].status == "skipped"
    assert forced.status == "no_eligible_models"
    for decision in (preferred, forced):
        assert decision.reasons[0].code == "complexity_safeguard"
        assert _by_id(decision)["mock:a"].reasons[0].code == "quality_below_minimum"
    assert preferred.reasons[0].rule_ids == ("boost",)
    assert forced.reasons[0].rule_ids == ("force",)


def test_free_tier_system_design_uses_task_evidence_alongside_speed():
    providers = [Provider.GEMINI, Provider.GROQ, Provider.OPENROUTER]
    catalog = load_model_catalog(settings=Settings(
        _env_file=None, model_catalog_path=None,
        gemini_free_tier=True, groq_free_tier=True, openrouter_free_tier=True,
    ))
    router = ModelRouter(catalog, providers)
    analyzer = HeuristicPromptAnalyzer()
    design = analyzer.analyze("Design a multi-region payment ledger with atomic transfers and failover.")
    factual = analyzer.analyze("What is the capital of Japan?")

    design_result = router.route(design, 100, RoutingOptions(preference=Preference.QUALITY))
    speed_result = router.route(design, 100, RoutingOptions(preference=Preference.SPEED))
    factual_result = router.route(factual, 100, RoutingOptions(preference=Preference.QUALITY))
    assert design_result.ranking_level == _HARD

    design_scores = [candidate.scores[_HARD] for candidate in design_result.candidates if candidate.scores]
    evidence = [score.expected_quality for score in design_scores if score.expected_quality.evaluation]
    assert len(design_scores) == 13
    assert len({estimate.value for estimate in evidence}) > 1
    assert max(evidence, key=lambda estimate: estimate.value).sample_count == 3
    assert all(score.quality == design_result.policy.unknown_quality_score
               for score in design_scores if score.expected_quality.source == "unknown")
    assert design_result.selected_model_id != speed_result.selected_model_id
    assert all(not score.expected_quality.evaluation
               for candidate in factual_result.candidates for score in candidate.scores.values())
