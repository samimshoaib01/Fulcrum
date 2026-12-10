from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, Field, StringConstraints, model_validator


Rate = Annotated[float, Field(ge=0, le=1)]
Cost = Annotated[Decimal, Field(ge=0, allow_inf_nan=False)]
Duration = Annotated[float, Field(ge=0, allow_inf_nan=False)]
ArmName = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
Benchmark = Literal["gsm8k", "humaneval", "mmlu", "routerbench"]


class Metrics(BaseModel):
    cases: Annotated[int, Field(gt=0)]
    pass_rate: Rate
    mean_score: Rate
    known_cost_usd: Cost | None = None
    cost_coverage: Rate
    cost_per_pass_usd: Cost | None = None
    p95_latency_ms: Duration | None = None
    statuses: dict[str, Annotated[int, Field(ge=0)]] = Field(default_factory=dict)
    cases_with_measured_latency: Annotated[int, Field(ge=0)] | None = None
    cases_with_measured_output_tokens: Annotated[int, Field(ge=0)] | None = None


class ArmSummary(Metrics):
    arm: ArmName
    by_group: dict[str, Metrics] = Field(default_factory=dict)


class BenchmarkModel(BaseModel):
    provider: str
    provider_model: str


class BenchmarkReport(BaseModel):
    benchmark: Benchmark
    execution: Literal["live", "replay"]
    case_count: Annotated[int, Field(gt=0)]
    seed: int
    case_fingerprint_sha256: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
    normalization: str | None = None
    calibration_database_used: bool = False
    max_output_tokens: Annotated[int, Field(gt=0)] | None = None
    models: dict[str, BenchmarkModel] = Field(default_factory=dict)
    summaries: Annotated[list[ArmSummary], Field(min_length=1, max_length=100)]

    @model_validator(mode="after")
    def validate_arms(self):
        if len({row.arm for row in self.summaries}) != len(self.summaries):
            raise ValueError("Benchmark arm names must be unique")
        if any(row.cases != self.case_count for row in self.summaries):
            raise ValueError("Each arm must cover the same benchmark cases")
        return self


class BenchmarkRun(BaseModel):
    id: UUID
    created_at: datetime
    benchmark: Benchmark
    execution: Literal["live", "replay"]
    case_count: int


class SavedBenchmark(BenchmarkRun):
    report: BenchmarkReport
