from datetime import datetime, timezone

from sqlalchemy import BigInteger, cast, extract, func, inspect, select
from sqlalchemy.engine import Engine

from fulcrum.overview.types import ModelTraffic, TrafficBucket, TrafficHistory, TrafficRange

from .routing_history import _history

from .workspace import LEGACY_WORKSPACE_ID, WorkspaceStore


_WINDOWS: dict[TrafficRange, tuple[int, int]] = {"1h": (300, 12), "24h": (3600, 24), "7d": (86400, 7)}


class OverviewStore(WorkspaceStore):
    def __init__(self, engine: Engine, workspace_id: str = LEGACY_WORKSPACE_ID) -> None:
        super().__init__(engine, workspace_id)

    def traffic(self, period: TrafficRange, *, now: datetime | None = None) -> TrafficHistory:
        now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
        seconds, count = _WINDOWS[period]
        current = int(now.timestamp()) // seconds * seconds
        bins = {
            start: TrafficBucket(starts_at=datetime.fromtimestamp(start, timezone.utc))
            for start in range(current - seconds * (count - 1), current + 1, seconds)
        }
        lowest = next(iter(bins.values())).starts_at
        columns = _history.c
        models = []
        with self._transaction() as connection:
            if inspect(connection).has_table(_history.name):
                epoch = (func.strftime("%s", func.substr(columns.created_at, 1, 19)) if connection.dialect.name == "sqlite"
                         else func.floor(extract("epoch", columns.created_at)))
                timestamp = cast(epoch, BigInteger)
                bucket = (timestamp - timestamp % seconds).label("bucket")
                time_filter = (self._scope(_history), columns.created_at >= lowest, columns.created_at <= now)
                counts = connection.execute(select(bucket, columns.status, func.count()).where(
                    *time_filter,
                ).group_by(bucket, columns.status))
                for start, status, amount in counts:
                    if status in {"completed", "failed", "pending"}:
                        row = bins[start]
                        setattr(row, status, getattr(row, status) + amount)
                    else:
                        bins[start].unserved += amount

                volume = func.count()
                rows = connection.execute(select(columns.served_model_id, volume).where(
                    *time_filter, columns.status == "completed", columns.served_model_id.is_not(None),
                ).group_by(columns.served_model_id).order_by(volume.desc(), columns.served_model_id))
                models = [ModelTraffic(model_id=model, requests=amount) for model, amount in rows]
        return TrafficHistory(range=period, bucket_seconds=seconds, as_of=now, buckets=list(bins.values()), served_models=models)
