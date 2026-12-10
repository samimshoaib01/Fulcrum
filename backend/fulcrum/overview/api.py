import asyncio
from collections.abc import AsyncIterator
from dataclasses import replace
import json
from math import ceil
from time import monotonic

from fastapi import APIRouter, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import StreamingResponse
from sqlalchemy.exc import SQLAlchemyError

from fulcrum.execution import ModelExecutor
from fulcrum.model_catalog import ModelCatalog, Provider
from fulcrum.storage.overview import OverviewStore
from fulcrum.storage.routing_history import RoutingHistoryStore

from .types import OverviewSnapshot, ProviderNode, TrafficHistory, TrafficRange


api = APIRouter(prefix="/overview", tags=["overview"])


class OverviewUpdates:
    """Wake this worker's streams after a request changes. The timed refresh covers other workers."""

    def __init__(self) -> None:
        self.changed = asyncio.Event()

    def notify(self) -> None:
        event = self.changed
        self.changed = asyncio.Event()
        event.set()


def provider_nodes(catalog: ModelCatalog, executor: ModelExecutor) -> list[ProviderNode]:
    health = {row.provider: row for row in executor.provider_health()}
    providers = []
    for provider in Provider:
        models = {name: spec for name, spec in catalog.models.items() if spec.provider == provider}
        observed = health.get(provider)
        if observed is not None and observed.retry_after_seconds is not None:
            observed = replace(observed, retry_after_seconds=ceil(observed.retry_after_seconds))
        providers.append(ProviderNode(
            provider=provider, health=observed, catalog_models=len(models),
            enabled_models=sorted(name for name, spec in models.items() if spec.enabled),
        ))
    return providers


def _snapshot(history: RoutingHistoryStore, catalog: ModelCatalog, executor: ModelExecutor) -> OverviewSnapshot:
    try:
        requests = history.list_requests(limit=12).items
    except SQLAlchemyError:
        requests = None
    return OverviewSnapshot(database_available=requests is not None, recent_requests=requests, providers=provider_nodes(catalog, executor))


def _sse(event: str, payload: str) -> str:
    return f"event: {event}\ndata: {payload}\n\n"


async def _events(
    history: RoutingHistoryStore, store: OverviewStore, catalog: ModelCatalog, executor: ModelExecutor,
    updates: OverviewUpdates, period: TrafficRange,
) -> AsyncIterator[str]:
    last_snapshot = None
    last_traffic = float("-inf")
    traffic_dirty = True
    yield "retry: 1500\n\n"
    while True:
        change = updates.changed
        snapshot = await run_in_threadpool(_snapshot, history, catalog, executor)
        if last_snapshot is None or snapshot.recent_requests != last_snapshot.recent_requests:
            traffic_dirty = True
        if snapshot != last_snapshot:
            last_snapshot = snapshot
            yield _sse("snapshot", snapshot.model_dump_json())
        now = monotonic()
        elapsed = now - last_traffic
        if elapsed >= 15 or (traffic_dirty and elapsed >= 3):
            last_traffic = now
            traffic_dirty = False
            try:
                traffic = await run_in_threadpool(store.traffic, period)
            except SQLAlchemyError:
                yield _sse("traffic-unavailable", json.dumps({"range": period}))
            else:
                yield _sse("traffic", traffic.model_dump_json())
        try:
            await asyncio.wait_for(change.wait(), timeout=2)
        except TimeoutError:
            pass
        else:
            await asyncio.sleep(0.2)


@api.get("/traffic")
def traffic_history(request: Request, range: TrafficRange = "24h") -> TrafficHistory:
    store: OverviewStore = request.app.state.overview_store
    try:
        return store.traffic(range)
    except SQLAlchemyError as error:
        raise HTTPException(503, "Traffic history is unavailable.") from error


@api.get("/live")
async def live_overview(request: Request, range: TrafficRange = "24h") -> StreamingResponse:
    state = request.app.state
    return StreamingResponse(
        _events(state.routing_history_store, state.overview_store, state.model_catalog,
                state.model_executor, state.overview_updates, range),
        media_type="text/event-stream", headers={"Cache-Control": "no-cache, no-transform", "X-Accel-Buffering": "no"},
    )
