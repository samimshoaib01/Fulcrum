from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Literal, Protocol
from uuid import UUID

from fulcrum.providers.types import TokenUsage


@dataclass(frozen=True)
class BudgetLimit:
    period: Literal["daily", "monthly"]
    remaining_usd: Decimal
    resets_at: datetime


@dataclass(frozen=True)
class AttemptReservation:
    id: UUID | None
    blocked_by: tuple[BudgetLimit, ...] = ()


class BudgetUnavailable(RuntimeError):
    """The ledger could not safely reserve funds."""


class AttemptBudget(Protocol):
    async def reserve(self, model_id: str, estimate: Decimal) -> AttemptReservation: ...

    async def settle(
        self, reservation_id: UUID, cost: Decimal | None, usage: TokenUsage | None,
        status: Literal["completed", "failed", "skipped"],
    ) -> None: ...
