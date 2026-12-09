import logging
from decimal import Decimal
from uuid import UUID

from anyio import CancelScope
from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from sqlalchemy.exc import SQLAlchemyError

from fulcrum.execution.budget import AttemptReservation, BudgetUnavailable
from fulcrum.providers.types import TokenUsage
from fulcrum.storage.billing import BillingStore, UnknownBillingProfile, UnknownComparisonModel

from .types import BillingProfile, BillingReport, BillingSettings


api = APIRouter(prefix="/billing", tags=["billing"])
logger = logging.getLogger(__name__)


class RequestBudget:
    def __init__(
        self, store: BillingStore, profile_id: UUID, request_id: UUID, required_capabilities: tuple[str, ...],
    ) -> None:
        self._store = store
        self._profile_id = profile_id
        self._request_id = request_id
        self._required_capabilities = required_capabilities

    async def reserve(self, model_id: str, estimate: Decimal) -> AttemptReservation:
        try:
            return await run_in_threadpool(
                self._store.reserve, self._profile_id, self._request_id, model_id, estimate, self._required_capabilities,
            )
        except (SQLAlchemyError, UnknownBillingProfile) as error:
            raise BudgetUnavailable from error

    async def settle(self, reservation_id: UUID, cost: Decimal | None, usage: TokenUsage | None, status: str) -> None:
        try:
            with CancelScope(shield=True):
                await run_in_threadpool(self._store.settle, self._profile_id, reservation_id, cost, usage, status)
        except (SQLAlchemyError, UnknownBillingProfile):
            # The reservation still counts against the budget if reconciliation fails.
            logger.warning("Could not settle billing attempt %s", reservation_id)


def _error(error: Exception) -> HTTPException:
    if isinstance(error, UnknownBillingProfile):
        return HTTPException(status_code=404, detail="Billing profile was not found.")
    if isinstance(error, UnknownComparisonModel):
        return HTTPException(status_code=422, detail=str(error))
    return HTTPException(status_code=503, detail="Billing data is unavailable.")


def require_profile(store: BillingStore, profile_id: UUID) -> BillingProfile:
    try:
        return store.get(profile_id)
    except (UnknownBillingProfile, SQLAlchemyError) as error:
        raise _error(error) from error


@api.get("/models")
def comparison_models(request: Request) -> list[str]:
    store: BillingStore = request.app.state.billing_store
    return store.comparison_models()


@api.post("/profiles", status_code=201)
def create_profile(body: BillingSettings, request: Request) -> BillingProfile:
    store: BillingStore = request.app.state.billing_store
    try:
        return store.save(body)
    except (UnknownComparisonModel, SQLAlchemyError) as error:
        raise _error(error) from error


@api.get("/profiles/{profile_id}")
def get_profile(profile_id: UUID, request: Request) -> BillingProfile:
    return require_profile(request.app.state.billing_store, profile_id)


@api.put("/profiles/{profile_id}")
def update_profile(profile_id: UUID, body: BillingSettings, request: Request) -> BillingProfile:
    store: BillingStore = request.app.state.billing_store
    try:
        return store.save(body, profile_id)
    except (UnknownBillingProfile, UnknownComparisonModel, SQLAlchemyError) as error:
        raise _error(error) from error


@api.get("/profiles/{profile_id}/usage")
def get_usage(profile_id: UUID, request: Request, comparison_model_id: str | None = None) -> BillingReport:
    store: BillingStore = request.app.state.billing_store
    try:
        return store.report(profile_id, comparison_model_id)
    except (UnknownBillingProfile, UnknownComparisonModel, SQLAlchemyError) as error:
        raise _error(error) from error
