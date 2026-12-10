from collections.abc import Callable, Collection, Mapping
from dataclasses import replace
from decimal import Decimal
from statistics import median

from fulcrum.model_catalog import ModelCatalog, ModelMeasurements, ModelSpec, Provider
from fulcrum.model_catalog.catalog import MIN_OUTPUT_TOKEN_SAMPLES
from fulcrum.prompt_analysis import Capability, ComplexityLevel, PromptAnalysis, TaskType

from .learning import ExplorationTrace, FeedbackCounts, LearningSnapshot, ThompsonExploration, quality_belief
from .rules import ForceModel, PreferModel, RoutingRules, RuleEffects, resolve_rules
from .types import (
    CandidateDecision,
    Preference,
    Reason,
    RoutingDecision,
    RoutingOptions,
    RoutingPolicy,
    Score,
    ScoreNormalization,
    Weights,
)


_WEIGHTS = {
    Preference.COST: Weights(0.70, 0.15, 0.15),
    Preference.SPEED: Weights(0.15, 0.70, 0.15),
    Preference.QUALITY: Weights(0.15, 0.15, 0.70),
    Preference.BALANCED: Weights(1 / 3, 1 / 3, 1 / 3),
}
_LEVEL_ORDER = tuple(ComplexityLevel)
MeasurementLookup = Callable[[str, TaskType, ComplexityLevel], ModelMeasurements]


def _quality_rejections(
    candidate: CandidateDecision, levels: tuple[ComplexityLevel, ...], floor: float
) -> tuple[Reason, ...]:
    reasons = []
    for level in levels:
        score = candidate.scores[level]
        base = score.expected_quality.value
        quality = min(base, score.quality) if base is not None else None
        if quality is None:
            reasons.append(Reason(
                "quality_unknown", f"No quality estimate for {level.value} complexity to check against {floor:.2f}."
            ))
        elif quality < floor:
            reasons.append(Reason(
                "quality_below_minimum", f"{level.value.title()} quality {quality:.2f} is below {floor:.2f}."
            ))
    return tuple(reasons)


def _rank(
    candidates: Collection[CandidateDecision], level: ComplexityLevel
) -> list[CandidateDecision]:
    return sorted(candidates, key=lambda model: (
        -round(model.scores[level].total, 12),
        model.scores[level].expected_quality.value is None,
        -model.scores[level].quality,
        model.expected_cost_usd,
        model.model_id,
    ))


def _top_model_changes(ranked: list[CandidateDecision], levels: tuple[ComplexityLevel, ...]) -> bool:
    return any(_rank(ranked, level)[0].model_id != ranked[0].model_id for level in levels[1:])


def _normalize_scores(
    candidates: list[CandidateDecision], levels: tuple[ComplexityLevel, ...], weights: Weights,
) -> tuple[list[CandidateDecision], ScoreNormalization]:
    # A typical eligible model scores 0.5 on each dimension. A ratio preserves
    # ordering and avoids flattening all values above a fixed threshold to zero.
    positive_costs = [candidate.expected_cost_usd for candidate in candidates if candidate.expected_cost_usd > 0]
    cost_pivot = median(positive_costs) if positive_costs else Decimal(0)
    latency_pivots = {}
    for level in levels:
        latencies = [candidate.scores[level].p95_latency_ms.value for candidate in candidates]
        known = [latency for latency in latencies if latency is not None]
        if known:
            latency_pivots[level] = median(known)

    scored = []
    for candidate in candidates:
        cost = candidate.expected_cost_usd
        affordability = 1.0 if cost == 0 else float(cost_pivot / (cost_pivot + cost))
        normalized = {}
        for level, score in candidate.scores.items():
            latency = score.p95_latency_ms.value
            pivot = latency_pivots.get(level)
            speed = pivot / (pivot + latency) if pivot is not None and latency is not None else 0.0
            total = weights.cost * affordability + weights.speed * speed + weights.quality * score.quality
            normalized[level] = replace(score, affordability=affordability, speed=speed, total=total)
        scored.append(replace(candidate, scores=normalized))
    return scored, ScoreNormalization(cost_pivot, latency_pivots)


class ModelRouter:
    def __init__(
        self,
        catalog: ModelCatalog,
        available_providers: Collection[Provider],
        policy: RoutingPolicy | None = None,
        *,
        provider_capabilities: Mapping[Provider, frozenset[Capability]] | None = None,
    ) -> None:
        self._catalog = catalog
        self._available_providers = frozenset(available_providers)
        self._policy = policy if policy is not None else RoutingPolicy()
        self._provider_capabilities = dict(provider_capabilities) if provider_capabilities is not None else None

    def route(
        self,
        analysis: PromptAnalysis,
        input_tokens: int,
        options: RoutingOptions | None = None,
        *,
        measurements: MeasurementLookup | None = None,
        rules: RoutingRules | None = None,
        learning: LearningSnapshot | None = None,
        exploration: ThompsonExploration | None = None,
        fixed_model_id: str | None = None,
        requested_model_id: str | None = None,
    ) -> RoutingDecision:
        if type(input_tokens) is not int or input_tokens < 0:
            raise ValueError("input_tokens must be a nonnegative integer")

        options = options if options is not None else RoutingOptions()
        weights = _WEIGHTS[options.preference]
        required = analysis.required_capabilities | options.required_capabilities
        primary = analysis.complexity_level
        levels = tuple(dict.fromkeys((primary, *analysis.plausible_complexity_levels)))
        effects = resolve_rules(rules or RoutingRules(), analysis, levels, options.max_cost_usd)
        expected_output = options.output_estimate()
        candidates: dict[str, CandidateDecision] = {}
        reasons: list[Reason] = []
        selected_model_filter = requested_model_id or (fixed_model_id if effects.force is None else None)
        model_filter_reason = (
            Reason("api_model_requested", f"The client requested {requested_model_id}.")
            if requested_model_id is not None
            else Reason("experiment_fixed_model", "This experiment arm uses a single fixed model.")
        )
        ranking_level = primary

        if analysis.needs_clarification:
            reasons.append(Reason("missing_prompt_details", "Provide the missing details before routing."))
        else:
            for model_id, model in self._catalog.models.items():
                candidate = self._evaluate(
                    model_id, model, analysis.task_type, levels, required,
                    input_tokens, options, effects, measurements, learning, selected_model_filter, model_filter_reason,
                )
                candidates[model_id] = candidate

        eligible = [candidate for candidate in candidates.values() if not candidate.reasons]
        normalization = None
        if eligible:
            eligible, normalization = _normalize_scores(eligible, levels, weights)
            candidates.update((candidate.model_id, candidate) for candidate in eligible)
        ranked = _rank(eligible, primary)
        hardest = max(levels, key=_LEVEL_ORDER.index)
        if ranked and len(levels) > 1:
            safeguard = self._uncertainty_reason(ranked, levels, hardest, effects)
            if safeguard is not None:
                reasons.append(safeguard)
                ranked, ranking_level = self._apply_uncertainty_floor(ranked, candidates, primary, hardest)

        boosted = False
        if effects.force is not None:
            ranked = self._apply_force(ranked, candidates, effects, reasons)
        elif effects.prefer is not None:
            ranked, boosted = self._apply_preference(ranked, ranking_level, effects)

        explored = None
        if ranked:
            if exploration is not None:
                explored = exploration.choose(
                    ranked, ranking_level, weights, forced=effects.force is not None,
                    quality_floor=self._policy.uncertain_quality_floor,
                )
                if explored.chosen_model_id != explored.baseline_model_id:
                    ranked = sorted(ranked, key=lambda candidate: candidate.model_id != explored.chosen_model_id)
            self._explain_ranking(ranked, candidates, ranking_level, effects, explored)
            status = "selected"
        elif analysis.needs_clarification:
            status = "needs_clarification"
        else:
            status = "no_eligible_models"
            reasons.append(Reason(
                "no_eligible_models", "No configured model meets the request requirements. Review the model rejections."
            ))

        return RoutingDecision(
            status=status,
            selected_model_id=ranked[0].model_id if ranked else None,
            fallback_model_ids=tuple(candidate.model_id for candidate in ranked[1:]),
            candidates=tuple(candidates.values()),
            reasons=tuple(reasons),
            preference=options.preference,
            weights=weights,
            policy=self._policy,
            required_capabilities=tuple(sorted(required)),
            considered_levels=levels,
            ranking_level=ranking_level if ranked else None,
            input_tokens=input_tokens,
            expected_output_tokens=expected_output,
            max_output_tokens=options.max_output_tokens,
            max_cost_usd=options.max_cost_usd,
            min_quality=options.min_quality,
            effective_max_cost_usd=effects.max_cost_usd,
            rule_trace=effects.explain(boosted),
            exploration=explored,
            normalization=normalization,
        )

    def _evaluate(
        self,
        model_id: str,
        model: ModelSpec,
        task: TaskType,
        levels: tuple[ComplexityLevel, ...],
        capabilities: frozenset[Capability],
        input_tokens: int,
        options: RoutingOptions,
        effects: RuleEffects,
        measurements: MeasurementLookup | None,
        learning: LearningSnapshot | None,
        fixed_model_id: str | None,
        model_filter_reason: Reason,
    ) -> CandidateDecision:
        output_tokens = options.output_estimate()
        output_source = "provided" if options.expected_output_tokens is not None else "estimate"
        reserved_cost = model.estimate_token_cost(input_tokens, options.max_output_tokens)
        rejected = []
        if fixed_model_id is not None and model_id != fixed_model_id:
            rejected.append(model_filter_reason)
        if not model.enabled:
            rejected.append(Reason("disabled", "This model is disabled in the catalog."))
        if model.provider not in self._available_providers:
            rejected.append(Reason("provider_unavailable", f"The {model.provider.value} provider is unavailable."))
        if model_id in effects.excluded:
            rejected.append(Reason("excluded_by_rule", "Excluded by saved routing rules.", effects.excluded[model_id]))
        missing = capabilities - model.capabilities
        if missing:
            rejected.append(Reason("missing_capabilities", f"Missing capabilities: {', '.join(sorted(missing))}."))
        if self._provider_capabilities is not None and model.provider in self._available_providers:
            unsupported = (capabilities & model.capabilities) - self._provider_capabilities.get(model.provider, frozenset())
            if unsupported:
                rejected.append(Reason(
                    "adapter_missing_capabilities",
                    f"The configured generation adapter cannot handle: {', '.join(sorted(unsupported))}.",
                ))
        if options.max_output_tokens > model.max_output_tokens:
            rejected.append(Reason(
                "output_limit_exceeded", f"Requested output limit exceeds this model's {model.max_output_tokens} tokens."
            ))
        if input_tokens + options.max_output_tokens > model.context_window_tokens:
            rejected.append(Reason(
                "context_window_exceeded", f"Input and reserved output exceed this model's {model.context_window_tokens} tokens."
            ))
        if effects.max_cost_usd is not None and reserved_cost > effects.max_cost_usd:
            rejected.append(Reason(
                "budget_exceeded", f"Reserved token cost of ${reserved_cost:f} exceeds the ${effects.max_cost_usd:f} cap.",
                effects.cap_rule_ids,
            ))

        scores = {}
        if not rejected:
            for index, level in enumerate(levels):
                measured = measurements(model_id, task, level) if measurements is not None else None
                if index == 0 and output_source == "estimate" and measured is not None:
                    observed = measured.median_output_tokens
                    if observed is not None and observed.sample_count >= MIN_OUTPUT_TOKEN_SAMPLES:
                        output_tokens = min(options.max_output_tokens, max(0, round(observed.value)))
                        output_source = "measured"
                performance = self._catalog.performance_for(model_id, task, level, measurements=measured)
                quality = performance.quality.value
                quality_score = self._policy.unknown_quality_score if quality is None else quality
                belief = None
                if learning is not None:
                    feedback = learning.get((model_id, model.provider_model, level), FeedbackCounts())
                    belief = quality_belief(quality_score, feedback)
                    if feedback.positive or feedback.negative:
                        quality_score = belief.mean
                scores[level] = Score(
                    0.0, 0.0, quality_score, 0.0, performance.p95_latency_ms,
                    performance.quality, quality_belief=belief,
                )

        candidate = CandidateDecision(
            model_id, model.provider, model.provider_model, model.estimate_token_cost(input_tokens, output_tokens),
            reserved_cost, "rejected", tuple(rejected), scores,
            expected_output_tokens=output_tokens, output_tokens_source=output_source,
        )
        if not rejected and options.min_quality is not None:
            candidate = replace(candidate, reasons=_quality_rejections(candidate, levels, options.min_quality))
        return candidate

    def _uncertainty_reason(
        self,
        ranked: list[CandidateDecision],
        levels: tuple[ComplexityLevel, ...],
        hardest: ComplexityLevel,
        effects: RuleEffects,
    ) -> Reason | None:
        floor = f"Required quality of {self._policy.uncertain_quality_floor:.2f} at {hardest.value} complexity."
        if _top_model_changes(ranked, levels):
            return Reason("complexity_safeguard", f"The top model changed across plausible levels. {floor}")
        if effects.force is not None and isinstance(effects.force.action, ForceModel):
            forced_id = effects.force.action.model_id
            if any(candidate.model_id == forced_id for candidate in ranked) and (
                _rank(ranked, hardest)[0].model_id != forced_id
            ):
                return Reason(
                    "complexity_safeguard", f"The force rule changed the hardest-level choice. {floor}", (effects.force.id,),
                )
        elif effects.prefer is not None:
            adjusted, boosted = self._apply_preference(ranked, levels[0], effects)
            if boosted and _top_model_changes(adjusted, levels):
                return Reason(
                    "complexity_safeguard",
                    f"The preference rule favored different models across plausible levels. {floor}",
                    (effects.prefer.id,),
                )
        return None

    def _apply_uncertainty_floor(
        self,
        ranked: list[CandidateDecision],
        candidates: dict[str, CandidateDecision],
        primary: ComplexityLevel,
        hardest: ComplexityLevel,
    ) -> tuple[list[CandidateDecision], ComplexityLevel]:
        floor = self._policy.uncertain_quality_floor
        remaining = []
        for candidate in ranked:
            rejected = _quality_rejections(candidate, (hardest,), floor)
            if rejected:
                candidates[candidate.model_id] = replace(candidate, reasons=rejected)
            else:
                remaining.append(candidate)

        if remaining and remaining[0].model_id != ranked[0].model_id:
            return _rank(remaining, hardest), hardest
        return remaining, primary

    @staticmethod
    def _apply_force(
        ranked: list[CandidateDecision],
        candidates: dict[str, CandidateDecision],
        effects: RuleEffects,
        reasons: list[Reason],
    ) -> list[CandidateDecision]:
        rule = effects.force
        assert rule is not None and isinstance(rule.action, ForceModel)
        forced_id = rule.action.model_id
        for model_id, candidate in candidates.items():
            if model_id != forced_id:
                rejection = Reason("other_model_forced", f"The rule requires {forced_id}.", (rule.id,))
                candidates[model_id] = replace(candidate, reasons=(*candidate.reasons, rejection))

        remaining = [candidate for candidate in ranked if candidate.model_id == forced_id]
        if forced_id not in candidates:
            reasons.append(Reason(
                "forced_model_missing", f"The required model {forced_id} is missing from the catalog.", (rule.id,),
            ))
        elif not remaining:
            reasons.append(Reason(
                "forced_model_ineligible", f"The required model {forced_id} fails a routing requirement.", (rule.id,),
            ))
        return remaining

    @staticmethod
    def _apply_preference(
        ranked: list[CandidateDecision], level: ComplexityLevel, effects: RuleEffects
    ) -> tuple[list[CandidateDecision], bool]:
        rule = effects.prefer
        assert rule is not None and isinstance(rule.action, PreferModel)
        model_id, boost = rule.action.model_id, rule.action.boost
        for index, candidate in enumerate(ranked):
            if candidate.model_id == model_id:
                adjusted = ranked.copy()
                adjusted[index] = replace(candidate, scores={
                    difficulty: replace(score, total=score.total + boost, preference_boost=boost)
                    for difficulty, score in candidate.scores.items()
                })
                return _rank(adjusted, level), True
        return ranked, False

    @staticmethod
    def _explain_ranking(
        ranked: list[CandidateDecision],
        candidates: dict[str, CandidateDecision],
        level: ComplexityLevel,
        effects: RuleEffects,
        exploration: ExplorationTrace | None,
    ) -> None:
        best_score = ranked[0].scores[level].total
        sampled = exploration is not None and exploration.reason == "sampled"
        for rank, candidate in enumerate(ranked, start=1):
            breakdown = candidate.scores[level]
            score = breakdown.total
            if rank == 1 and effects.force is not None:
                outcome = Reason("forced_by_rule", "Selected the required model after eligibility checks.", (effects.force.id,))
            elif rank == 1 and sampled:
                outcome = Reason("thompson_sample", "Won the quality sample among eligible close alternatives.")
            elif rank == 1:
                outcome = Reason("top_rank", f"Ranked first at {level.value} complexity with a weighted score of {score:.4f}.")
            elif sampled:
                outcome = Reason("baseline_fallback", f"Remains an eligible fallback with baseline score {score:.4f}.")
            elif round(score, 12) == round(best_score, 12):
                outcome = Reason("tie_break", f"Tied on weighted score and placed #{rank} by the tie-break rules.")
            else:
                outcome = Reason("lower_score", f"Ranked #{rank} with a weighted score of {score:.4f} and remains a fallback.")
            other = ()
            belief = breakdown.quality_belief
            if belief is not None and (belief.feedback.positive or belief.feedback.negative):
                count = belief.feedback.positive + belief.feedback.negative
                other = (Reason("learned_quality", f"Used a quality estimate of {belief.mean:.3f} from {count} ratings and the prior."),)
            elif breakdown.expected_quality.source == "unknown":
                other = (Reason("unknown_quality_prior", "Used the configured ranking score for unknown quality."),)
            if candidate.scores[level].preference_boost and effects.prefer is not None:
                other += (Reason("preferred_by_rule", "Applied the saved preference boost.", (effects.prefer.id,)),)
            candidates[candidate.model_id] = replace(
                candidate, status="selected" if rank == 1 else "fallback", rank=rank, reasons=(outcome, *other)
            )
