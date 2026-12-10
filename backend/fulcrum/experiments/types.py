from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from hashlib import sha256
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from fulcrum.routing.types import Preference


Label = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
ArmId = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,39}$")]


def percent_bucket(value: bytes) -> int:
    return int.from_bytes(value[:8], "big") * 100 // 2**64


class ExperimentArm(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    id: ArmId
    label: Label
    allocation: Annotated[int, Field(strict=True, gt=0, le=100)]
    preference: Preference | None = None
    fixed_model_id: str | None = None

    @model_validator(mode="after")
    def validate_strategy(self) -> Self:
        if (self.preference is None) == (self.fixed_model_id is None):
            raise ValueError("Specify either a router preference or a fixed model")
        return self


class ExperimentSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Label
    arms: Annotated[tuple[ExperimentArm, ...], Field(min_length=2, max_length=6)]
    grading_sample_percent: Annotated[int, Field(strict=True, ge=1, le=100)] = 10

    @model_validator(mode="after")
    def validate_arms(self) -> Self:
        if sum(arm.allocation for arm in self.arms) != 100:
            raise ValueError("Arm allocations must add up to 100 percent")
        if len({arm.id for arm in self.arms}) != len(self.arms):
            raise ValueError("Arm IDs must be unique")
        if len({(arm.preference, arm.fixed_model_id) for arm in self.arms}) != len(self.arms):
            raise ValueError("Arm strategies must be distinct")
        return self


class Experiment(ExperimentSettings):
    id: UUID
    strategy_version: str
    created_at: datetime
    stopped_at: datetime | None


@dataclass(frozen=True)
class Assignment:
    experiment_id: UUID
    arm: ExperimentArm
    subject_key: str
    grading_sample_percent: int

    def exposure(self, request_id: UUID) -> "Exposure":
        sample = percent_bucket(sha256(self.experiment_id.bytes + request_id.bytes).digest())
        return Exposure(
            experiment_id=self.experiment_id, arm_id=self.arm.id,
            grading_sampled=sample < self.grading_sample_percent,
        )


class Exposure(BaseModel):
    experiment_id: UUID
    arm_id: str
    grading_sampled: bool


class Grade(BaseModel):
    model_config = ConfigDict(extra="forbid")

    passed: Annotated[bool, Field(strict=True)] | None


class ArmResult(BaseModel):
    arm_id: str
    assigned_requests: int
    assigned_subjects: int
    pending_requests: int
    completed_requests: int
    failure_rate: float | None
    priced_requests: int
    known_cost_usd: Decimal
    cost_per_1000_usd: Decimal | None
    p95_latency_ms: int | None
    sampled_requests: int
    graded_requests: int
    passed_requests: int
    quality: float | None
    quality_interval_95: tuple[float, float] | None
    positive_feedback: int
    negative_feedback: int
    frontier: Literal["efficient", "dominated", "unavailable", "latency_excluded"] = "unavailable"
    dominated_by: tuple[str, ...] = ()
    incremental_cost_per_quality_point_usd: Decimal | None = None
    quality_delta_vs_control_pp: float | None = None
    cost_delta_vs_control_per_1000_usd: Decimal | None = None


class ExperimentReport(BaseModel):
    experiment: Experiment
    arms: list[ArmResult]
    frontier_arm_ids: list[str]
