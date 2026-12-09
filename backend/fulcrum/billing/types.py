from datetime import datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, field_validator


Period = Literal["daily", "monthly"]
UsdLimit = Annotated[Decimal, Field(ge=0, allow_inf_nan=False, max_digits=18, decimal_places=9)]


class BillingSettings(BaseModel):
    model_config = ConfigDict(extra="forbid")

    daily_budget_usd: UsdLimit | None = None
    monthly_budget_usd: UsdLimit | None = None
    timezone: str = "UTC"
    baseline_model_id: str | None = None

    @field_validator("timezone")
    @classmethod
    def validate_timezone(cls, value: str) -> str:
        try:
            ZoneInfo(value)
        except (ZoneInfoNotFoundError, ValueError) as error:
            raise ValueError("Use an IANA timezone such as Asia/Kolkata or UTC") from error
        return value


class BillingProfile(BillingSettings):
    id: UUID


class CostTotals(BaseModel):
    spent_usd: Decimal
    pending_usd: Decimal
    pending_attempts: int
    attempts: int


class ModelCost(CostTotals):
    model_id: str
    provider: str


class PeriodUsage(CostTotals):
    starts_at: datetime
    resets_at: datetime
    budget_usd: Decimal | None
    remaining_usd: Decimal | None
    baseline_cost_usd: Decimal | None
    comparable_spend_usd: Decimal | None
    estimated_savings_usd: Decimal | None
    compared_requests: int
    excluded_requests: int
    models: list[ModelCost]


class BillingReport(BaseModel):
    profile: BillingProfile
    comparison_model_id: str | None
    daily: PeriodUsage
    monthly: PeriodUsage
