from collections import defaultdict
from collections.abc import Callable, Iterable
from datetime import date, datetime, time, timedelta, timezone
from decimal import Decimal
from threading import Lock
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import JSON, Column, DateTime, ForeignKeyConstraint, Index, Integer, String, Table, UniqueConstraint, select
from sqlalchemy.engine import Connection, Engine, Row
from sqlalchemy.schema import CreateIndex, CreateTable

from fulcrum.billing.types import (
    BillingProfile, BillingReport, BillingSettings, CostTotals, ModelCost, Period, PeriodUsage,
)
from fulcrum.execution.budget import AttemptReservation, BudgetLimit
from fulcrum.model_catalog import ModelCatalog, ModelSpec
from fulcrum.providers.types import TokenUsage

from .workspace import LEGACY_WORKSPACE_ID, WorkspaceStore, workspace_column, workspace_metadata


ZERO = Decimal(0)
_profiles = Table(
    "billing_profiles", workspace_metadata,
    workspace_column(),
    Column("id", String(36), primary_key=True),
    Column("settings", JSON, nullable=False),
    UniqueConstraint("workspace_id", "id"),
)
_attempts = Table(
    "billing_attempts", workspace_metadata,
    workspace_column(),
    Column("id", String(36), primary_key=True),
    Column("profile_id", String(36), nullable=False),
    Column("request_id", String(36), nullable=False),
    Column("started_at", DateTime(timezone=True), nullable=False),
    Column("model_id", String, nullable=False),
    Column("provider", String, nullable=False),
    Column("reserved_usd", String, nullable=False),
    Column("spent_usd", String),
    Column("status", String, nullable=False),
    Column("input_tokens", Integer),
    Column("output_tokens", Integer),
    Column("required_capabilities", JSON, nullable=False),
    ForeignKeyConstraint(["workspace_id", "profile_id"], ["billing_profiles.workspace_id", "billing_profiles.id"]),
)
_by_time = Index("ix_billing_attempts_profile_time", _attempts.c.workspace_id, _attempts.c.profile_id, _attempts.c.started_at)
_by_request = Index("ix_billing_attempts_request", _attempts.c.request_id)


class UnknownBillingProfile(LookupError):
    pass


class UnknownComparisonModel(ValueError):
    pass


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _window(now: datetime, tz: str, period: Period) -> tuple[datetime, datetime]:
    zone = ZoneInfo(tz)
    local_day = now.astimezone(zone).date()
    if period == "daily":
        start = local_day
        end = start + timedelta(days=1)
    else:
        start = local_day.replace(day=1)
        end = date(start.year + (start.month == 12), start.month % 12 + 1, 1)
    return (
        datetime.combine(start, time.min, zone).astimezone(timezone.utc),
        datetime.combine(end, time.min, zone).astimezone(timezone.utc),
    )


def _usage(rows: Iterable[Row]) -> CostTotals:
    spent = pending = ZERO
    count = pending_count = 0
    for row in rows:
        count += 1
        if row.spent_usd is None:
            pending += Decimal(row.reserved_usd)
            pending_count += 1
        else:
            spent += Decimal(row.spent_usd)
    return CostTotals(spent_usd=spent, pending_usd=pending, pending_attempts=pending_count, attempts=count)


def _remaining(totals: CostTotals, limit: Decimal | None) -> Decimal | None:
    return None if limit is None else max(ZERO, limit - totals.spent_usd - totals.pending_usd)


class BillingStore(WorkspaceStore):
    def __init__(
        self, engine: Engine, catalog: ModelCatalog, workspace_id: str | None = None,
        *, clock: Callable[[], datetime] = _now,
    ) -> None:
        super().__init__(engine, workspace_id or LEGACY_WORKSPACE_ID)
        self._catalog = catalog
        self._clock = clock
        self._initialize_lock = Lock()
        self._initialized = workspace_id is not None

    def _initialize(self) -> None:
        with self._initialize_lock:
            if self._initialized:
                return
            with self._transaction() as connection:
                for table in (_profiles, _attempts):
                    connection.execute(CreateTable(table, if_not_exists=True))
                for index in (_by_time, _by_request):
                    connection.execute(CreateIndex(index, if_not_exists=True))
            self._initialized = True

    def comparison_models(self) -> list[str]:
        return sorted(self._catalog.models)

    def _model(self, model_id: str | None) -> ModelSpec | None:
        if model_id is None:
            return None
        model = self._catalog.models.get(model_id)
        if model is None:
            raise UnknownComparisonModel(f"Unknown comparison model: {model_id}")
        return model

    def save(self, settings: BillingSettings, profile_id: UUID | None = None) -> BillingProfile:
        self._model(settings.baseline_model_id)
        self._initialize()
        with self._transaction() as connection:
            if profile_id is None:
                profile_id = uuid4()
                connection.execute(_profiles.insert().values(
                    workspace_id=self._workspace_id, id=str(profile_id), settings=settings.model_dump(mode="json"),
                ))
            else:
                updated = connection.execute(_profiles.update().where(
                    self._scope(_profiles), _profiles.c.id == str(profile_id),
                ).values(settings=settings.model_dump(mode="json")))
                if updated.rowcount == 0:
                    raise UnknownBillingProfile
        return BillingProfile(id=profile_id, **settings.model_dump())

    def _profile(self, connection: Connection, profile_id: UUID, *, lock: bool = False) -> BillingProfile:
        if lock:
            # Acquire the write lock before reading balances. PostgreSQL locks this row
            # and SQLite serializes writers. Separate backend processes share the lock.
            query = _profiles.update().where(self._scope(_profiles), _profiles.c.id == str(profile_id)).values(
                settings=_profiles.c.settings,
            ).returning(_profiles.c.settings)
        else:
            query = select(_profiles.c.settings).where(self._scope(_profiles), _profiles.c.id == str(profile_id))
        settings = connection.scalar(query)
        if settings is None:
            raise UnknownBillingProfile
        return BillingProfile(id=profile_id, **settings)

    def list(self) -> list[BillingProfile]:
        self._initialize()
        with self._transaction() as connection:
            rows = connection.execute(select(_profiles.c.id, _profiles.c.settings).where(
                self._scope(_profiles),
            ).order_by(_profiles.c.id))
            return [BillingProfile(id=row.id, **row.settings) for row in rows]

    def get(self, profile_id: UUID) -> BillingProfile:
        self._initialize()
        with self._transaction() as connection:
            return self._profile(connection, profile_id)

    def _period_attempts(self, profile_id: UUID, start: datetime, end: datetime):
        return select(_attempts).where(
            self._scope(_attempts), _attempts.c.profile_id == str(profile_id),
            _attempts.c.started_at >= start, _attempts.c.started_at < end,
            _attempts.c.status != "skipped",
        )

    def reserve(
        self, profile_id: UUID, request_id: UUID, model_id: str, estimate: Decimal,
        required_capabilities: tuple[str, ...],
    ) -> AttemptReservation:
        self._initialize()
        with self._transaction() as connection:
            profile = self._profile(connection, profile_id, lock=True)
            now = self._clock()
            limits = []
            for period, budget in (("daily", profile.daily_budget_usd), ("monthly", profile.monthly_budget_usd)):
                if budget is None:
                    continue
                start, end = _window(now, profile.timezone, period)
                totals = _usage(connection.execute(self._period_attempts(profile_id, start, end)))
                remaining = budget - totals.spent_usd - totals.pending_usd
                if estimate > max(ZERO, remaining):
                    limits.append(BudgetLimit(period, max(ZERO, remaining), end))
            if limits:
                return AttemptReservation(None, tuple(limits))

            reservation_id = uuid4()
            connection.execute(_attempts.insert().values(
                workspace_id=self._workspace_id, id=str(reservation_id), profile_id=str(profile_id), request_id=str(request_id),
                started_at=now, model_id=model_id, provider=self._catalog.get(model_id).provider.value,
                reserved_usd=str(estimate), status="reserved", required_capabilities=list(required_capabilities),
            ))
            return AttemptReservation(reservation_id)

    def settle(
        self, profile_id: UUID, reservation_id: UUID, cost: Decimal | None, usage: TokenUsage | None, status: str,
    ) -> None:
        with self._transaction() as connection:
            self._profile(connection, profile_id, lock=True)
            connection.execute(_attempts.update().where(
                self._scope(_attempts), _attempts.c.id == str(reservation_id), _attempts.c.profile_id == str(profile_id),
                _attempts.c.status == "reserved",
            ).values(
                spent_usd=str(cost) if cost is not None else None, status=status,
                input_tokens=usage.input_tokens if usage is not None else None,
                output_tokens=usage.output_tokens if usage is not None else None,
            ))

    def report(self, profile_id: UUID, comparison_model_id: str | None = None) -> BillingReport:
        self._initialize()
        with self._transaction() as connection:
            profile = self._profile(connection, profile_id, lock=True)
            baseline_id = comparison_model_id if comparison_model_id is not None else profile.baseline_model_id
            baseline = self._model(comparison_model_id)
            if comparison_model_id is None and baseline_id is not None:
                baseline = self._catalog.models.get(baseline_id)
            now = self._clock()
            return BillingReport(
                profile=profile,
                comparison_model_id=baseline_id,
                daily=self._period_usage(connection, profile, now, "daily", baseline),
                monthly=self._period_usage(connection, profile, now, "monthly", baseline),
            )

    def _period_usage(
        self, connection: Connection, profile: BillingProfile, now: datetime, period: Period, baseline: ModelSpec | None,
    ) -> PeriodUsage:
        start, end = _window(now, profile.timezone, period)
        query = self._period_attempts(profile.id, start, end)
        rows = list(connection.execute(query))
        totals = _usage(rows)
        groups = defaultdict(list)
        for row in rows:
            groups[(row.model_id, row.provider)].append(row)
        models = [
            ModelCost(model_id=model_id, provider=provider, **_usage(attempts).model_dump())
            for (model_id, provider), attempts in sorted(groups.items())
        ]
        budget = profile.daily_budget_usd if period == "daily" else profile.monthly_budget_usd
        baseline_cost = comparable_spend = savings = None
        compared = excluded = 0
        if baseline is not None:
            baseline_cost = comparable_spend = ZERO
            completed = {row.request_id: row for row in rows if row.status == "completed"}
            if completed:
                # Compare a completed request with all its attempts, even if a retry
                # began in an earlier period.
                request_ids = query.with_only_columns(_attempts.c.request_id).where(_attempts.c.status == "completed")
                all_attempts = defaultdict(list)
                for row in connection.execute(select(_attempts).where(
                    self._scope(_attempts), _attempts.c.profile_id == str(profile.id), _attempts.c.request_id.in_(request_ids),
                    _attempts.c.status != "skipped",
                )):
                    all_attempts[row.request_id].append(row)
                for request_id, answered in completed.items():
                    inputs, outputs = answered.input_tokens, answered.output_tokens
                    actual = _usage(all_attempts[request_id])
                    if (
                        inputs is None or outputs is None or actual.pending_attempts
                        or not baseline.fits(inputs, max(1, outputs))
                        or not set(answered.required_capabilities) <= baseline.capabilities
                    ):
                        excluded += 1
                        continue
                    compared += 1
                    baseline_cost += baseline.estimate_token_cost(inputs, outputs)
                    comparable_spend += actual.spent_usd
            savings = baseline_cost - comparable_spend
        return PeriodUsage(
            **totals.model_dump(), starts_at=start, resets_at=end, budget_usd=budget,
            remaining_usd=_remaining(totals, budget), baseline_cost_usd=baseline_cost,
            comparable_spend_usd=comparable_spend, estimated_savings_usd=savings,
            compared_requests=compared, excluded_requests=excluded, models=models,
        )
