from collections import Counter, defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from math import ceil
from random import Random
from time import perf_counter_ns

from fulcrum.config import Settings
from fulcrum.execution import ModelExecutor, ProviderCircuitBreaker, RetryPolicy
from fulcrum.model_catalog import ModelCatalog, Provider
from fulcrum.prompt_analysis import ComplexityLevel, PromptAnalysis, PromptAnalyzer, TaskType
from fulcrum.providers.types import LLMProvider, Message, estimate_text_tokens
from fulcrum.routing import ModelRouter
from fulcrum.routing.router import MeasurementLookup
from fulcrum.routing.types import Preference, RoutingDecision, RoutingOptions

from .datasets import Case


@dataclass(frozen=True)
class Result:
    case_id: str
    group: str
    arm: str
    selected_model: str | None
    served_model: str | None
    status: str
    score: float
    cost_usd: Decimal | None
    latency_ms: float | None
    complexity: str | None = None
    attempts: int | None = None
    latency_source: str | None = None
    output_tokens_source: str | None = None
    measured_latency_candidates: int = 0
    measured_output_candidates: int = 0


@dataclass(frozen=True)
class Arm:
    name: str
    router: ModelRouter
    preference: Preference
    fixed: str | None = None
    executor: ModelExecutor | None = None


_FIXED_ANALYSIS = PromptAnalysis(TaskType.GENERAL, 0, ComplexityLevel.EASY, frozenset(), 0, (), ())


def build_arms(
    catalog: ModelCatalog, fixed: list[str], settings: Settings, providers: Mapping[Provider, LLMProvider] | None = None,
) -> list[Arm]:
    if not fixed or len(set(fixed)) != len(fixed) or not set(fixed) <= catalog.models.keys():
        raise ValueError("Provide distinct --fixed IDs from the model pool")
    capabilities = {name: provider.capabilities for name, provider in providers.items()} if providers is not None else None

    def make_arm(name: str, pool: ModelCatalog, preference: Preference, model_id: str | None = None) -> Arm:
        available = providers.keys() if providers is not None else {model.provider for model in pool.models.values()}
        router = ModelRouter(pool, available, provider_capabilities=capabilities)
        executor = None
        if providers is not None:
            executor = ModelExecutor(
                pool, providers, timeout_seconds=settings.generation_timeout_seconds,
                attempt_timeout_seconds=settings.generation_attempt_timeout_seconds,
                retry_policy=RetryPolicy(
                    settings.generation_max_retries, settings.generation_initial_backoff_seconds,
                    settings.generation_max_backoff_seconds,
                ),
                circuit_breaker=ProviderCircuitBreaker(
                    providers.keys(), failure_threshold=settings.provider_circuit_failure_threshold,
                    cooldown_seconds=settings.provider_circuit_cooldown_seconds,
                ),
            )
        return Arm(name, router, preference, model_id, executor)

    return [
        *(make_arm(f"router:{preference.value}", catalog, preference) for preference in Preference),
        *(make_arm(f"fixed:{model_id}", ModelCatalog(models={model_id: catalog.get(model_id)}),
                   Preference.BALANCED, model_id) for model_id in fixed),
    ]


def _decision(
    arm: Arm, case: Case, analysis: PromptAnalysis, max_tokens: int, measurements: MeasurementLookup | None,
) -> RoutingDecision:
    return arm.router.route(
        analysis, estimate_text_tokens(case.prompt),
        RoutingOptions(preference=arm.preference, max_output_tokens=max_tokens),
        measurements=measurements if arm.fixed is None else None,
    )


def _score_sources(decision: RoutingDecision) -> dict:
    level = decision.ranking_level
    if level is None:
        return {}
    candidates = [candidate for candidate in decision.candidates if candidate.rank is not None]
    selected = next(candidate for candidate in candidates if candidate.rank == 1)
    return {
        "latency_source": selected.scores[level].p95_latency_ms.source,
        "output_tokens_source": selected.output_tokens_source,
        "measured_latency_candidates": sum(c.scores[level].p95_latency_ms.source == "measured" for c in candidates),
        "measured_output_candidates": sum(c.output_tokens_source == "measured" for c in candidates),
    }


def replay(
    cases: list[Case], arms: list[Arm], analyzer: PromptAnalyzer, max_tokens: int,
    measurements: MeasurementLookup | None = None,
) -> list[Result]:
    results = []
    for case in cases:
        analysis = analyzer.analyze(case.prompt)
        for arm in arms:
            decision = _decision(arm, case, _FIXED_ANALYSIS if arm.fixed else analysis, max_tokens, measurements)
            selected = decision.selected_model_id
            outcome = (case.recorded or {}).get(selected) if selected is not None else None
            sources = _score_sources(decision)
            if outcome is not None:
                status = "pass" if outcome.score == 1 else "incorrect"
                results.append(Result(case.id, case.group, arm.name, selected, selected, status, outcome.score,
                                      outcome.cost_usd, None, None if arm.fixed else analysis.complexity_level,
                                      **sources))
            else:
                status = "missing_recording" if selected else decision.status
                results.append(Result(case.id, case.group, arm.name, selected, None, status, 0,
                                      None if selected else Decimal(0), None,
                                      None if arm.fixed else analysis.complexity_level,
                                      **sources))
    return results


async def live(
    cases: list[Case], arms: list[Arm], analyzer: PromptAnalyzer, grade: Callable[[Case, str], str],
    max_tokens: int, seed: int, measurements: MeasurementLookup | None = None,
) -> list[Result]:
    results = []
    rng = Random(seed)
    for case in cases:
        order = list(arms)
        rng.shuffle(order)
        for arm in order:
            assert arm.executor is not None
            started = perf_counter_ns()
            analysis = _FIXED_ANALYSIS if arm.fixed else analyzer.analyze(case.prompt)
            decision = _decision(arm, case, analysis, max_tokens, measurements)
            execution = await arm.executor.generate(decision, (Message("user", case.prompt),))
            latency = (perf_counter_ns() - started) / 1_000_000
            successful = execution.result
            attempts = tuple(attempt for attempt in execution.attempts if attempt.status != "skipped")
            cost = execution.estimated_total_cost_usd if attempts else Decimal(0)
            if successful is not None:
                status = grade(case, successful.text)
            elif execution.error is not None:
                status = execution.error.kind.value
            else:
                status = execution.status
            results.append(Result(
                case.id, case.group, arm.name, decision.selected_model_id, execution.served_model_id,
                status, float(status == "pass"), cost, latency, None if arm.fixed else analysis.complexity_level,
                len(attempts), **_score_sources(decision),
            ))
    return results


def _summary(rows: list[Result]) -> dict:
    statuses = Counter(row.status for row in rows)
    latencies = sorted(row.latency_ms for row in rows if row.latency_ms is not None)
    costs = [row.cost_usd for row in rows if row.cost_usd is not None]
    spent = sum(costs, Decimal(0)) if costs else None
    passed = statuses["pass"]
    comparable_cost = spent if len(costs) == len(rows) else None
    return {
        "cases": len(rows), "pass_rate": passed / len(rows), "mean_score": sum(row.score for row in rows) / len(rows),
        "statuses": dict(sorted(statuses.items())),
        "known_cost_usd": spent, "cost_coverage": len(costs) / len(rows),
        "cost_per_pass_usd": comparable_cost / passed if comparable_cost is not None and passed else None,
        "p95_latency_ms": latencies[ceil(len(latencies) * 0.95) - 1] if latencies else None,
        "served_models": dict(Counter(row.served_model for row in rows if row.served_model is not None)),
        "latency_sources": dict(Counter(row.latency_source for row in rows if row.latency_source)),
        "output_tokens_sources": dict(Counter(row.output_tokens_source for row in rows if row.output_tokens_source)),
        "cases_with_measured_latency": sum(row.measured_latency_candidates > 0 for row in rows),
        "cases_with_measured_output_tokens": sum(row.measured_output_candidates > 0 for row in rows),
    }


def summarize(results: list[Result]) -> list[dict]:
    arms = defaultdict(list)
    for row in results:
        arms[row.arm].append(row)
    summaries = []
    for arm, rows in sorted(arms.items()):
        groups = defaultdict(list)
        for row in rows:
            groups[row.group].append(row)
        summaries.append({"arm": arm, **_summary(rows), "by_group": {
            group: _summary(group_rows) for group, group_rows in sorted(groups.items())
        }})
    return summaries


def compare(summaries: list[dict]) -> list[dict]:
    routed = [row for row in summaries if row["arm"].startswith("router:")]
    fixed = [row for row in summaries if row["arm"].startswith("fixed:")]
    return [
        {
            "arm": arm["arm"], "baseline": base["arm"],
            "pass_rate_delta_pp": 100 * (arm["pass_rate"] - base["pass_rate"]),
            "mean_score_delta": arm["mean_score"] - base["mean_score"],
            "cost_delta_usd": arm["known_cost_usd"] - base["known_cost_usd"]
            if arm["cost_coverage"] == base["cost_coverage"] == 1 else None,
            "p95_latency_delta_ms": arm["p95_latency_ms"] - base["p95_latency_ms"]
            if arm["p95_latency_ms"] is not None and base["p95_latency_ms"] is not None else None,
        }
        for arm in routed for base in fixed
    ]
