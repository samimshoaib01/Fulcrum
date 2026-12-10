from collections import Counter
from dataclasses import dataclass
from decimal import Decimal
from math import ceil, sqrt

from .types import ArmResult


@dataclass(frozen=True)
class Observation:
    subject_key: str
    status: str
    known_cost: Decimal
    fully_priced: bool
    elapsed_ms: int | None
    sampled: bool
    grade: bool | None
    feedback: str | None


def _quality_interval(quality: float, graded: list[Observation]) -> tuple[float, float] | None:
    counts = Counter(row.subject_key for row in graded)
    if len(counts) < 2:
        return None
    # Effective sample size approximates fully correlated grades within a cohort.
    n = len(graded) ** 2 / sum(count ** 2 for count in counts.values())
    z = 1.96
    center = (quality + z * z / (2 * n)) / (1 + z * z / n)
    radius = z * sqrt(quality * (1 - quality) / n + z * z / (4 * n * n)) / (1 + z * z / n)
    return max(0, center - radius), min(1, center + radius)


def summarize(arm_id: str, observations: list[Observation]) -> ArmResult:
    finalized = [row for row in observations if row.status != "pending"]
    completed = sum(row.status == "completed" for row in finalized)
    priced = sum(row.fully_priced for row in finalized)
    cost = sum((row.known_cost for row in finalized), Decimal(0))
    sampled = [row for row in finalized if row.sampled]
    graded = [row for row in sampled if row.status != "completed" or row.grade is not None]
    passed = sum(row.status == "completed" and row.grade is True for row in graded)
    quality = passed / len(graded) if graded else None
    latency = sorted(row.elapsed_ms for row in finalized if row.elapsed_ms is not None)
    return ArmResult(
        arm_id=arm_id, assigned_requests=len(observations),
        assigned_subjects=len({row.subject_key for row in observations}),
        pending_requests=len(observations) - len(finalized), completed_requests=completed,
        failure_rate=(len(finalized) - completed) / len(finalized) if finalized else None,
        priced_requests=priced, known_cost_usd=cost,
        cost_per_1000_usd=1000 * cost / priced if priced and priced == len(finalized) else None,
        p95_latency_ms=latency[ceil(len(latency) * 0.95) - 1] if latency else None,
        sampled_requests=len(sampled), graded_requests=len(graded), passed_requests=passed, quality=quality,
        quality_interval_95=_quality_interval(quality, graded) if quality is not None else None,
        positive_feedback=sum(row.feedback == "positive" for row in finalized),
        negative_feedback=sum(row.feedback == "negative" for row in finalized),
    )


def mark_frontier(results: list[ArmResult], max_p95_latency_ms: int | None = None) -> list[str]:
    points = []
    for row in results:
        row.frontier = "unavailable"
        row.dominated_by = ()
        row.incremental_cost_per_quality_point_usd = None
        if row.cost_per_1000_usd is None or row.quality is None:
            continue
        if max_p95_latency_ms is not None and (row.p95_latency_ms is None or row.p95_latency_ms > max_p95_latency_ms):
            row.frontier = "latency_excluded"
        else:
            points.append(row)
    efficient = []
    for row in points:
        dominant = [other.arm_id for other in points if other.cost_per_1000_usd <= row.cost_per_1000_usd
                    and other.quality >= row.quality
                    and (other.cost_per_1000_usd < row.cost_per_1000_usd or other.quality > row.quality)]
        row.dominated_by = tuple(dominant)
        row.frontier = "dominated" if dominant else "efficient"
        if not dominant:
            efficient.append(row)

    efficient.sort(key=lambda row: (row.cost_per_1000_usd, row.arm_id))
    previous = None
    for row in efficient:
        if previous is not None and row.quality > previous.quality:
            points_gained = 100 * (Decimal(row.passed_requests) / row.graded_requests
                                   - Decimal(previous.passed_requests) / previous.graded_requests)
            row.incremental_cost_per_quality_point_usd = (row.cost_per_1000_usd - previous.cost_per_1000_usd) / points_gained
        previous = row
    return [row.arm_id for row in efficient]


def compare_to_control(results: list[ArmResult]) -> None:
    control = results[0]
    for arm in results[1:]:
        if control.quality is not None and arm.quality is not None:
            arm.quality_delta_vs_control_pp = 100 * (arm.quality - control.quality)
        if control.cost_per_1000_usd is not None and arm.cost_per_1000_usd is not None:
            arm.cost_delta_vs_control_per_1000_usd = arm.cost_per_1000_usd - control.cost_per_1000_usd
