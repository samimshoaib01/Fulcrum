from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from fulcrum.execution import ProviderHealth
from fulcrum.model_catalog import Provider
from fulcrum.storage.routing_history import RequestSummary


TrafficRange = Literal["1h", "24h", "7d"]


class TrafficBucket(BaseModel):
    starts_at: datetime
    completed: int = 0
    failed: int = 0
    unserved: int = 0
    pending: int = 0


class ModelTraffic(BaseModel):
    model_id: str
    requests: int


class TrafficHistory(BaseModel):
    range: TrafficRange
    bucket_seconds: int
    as_of: datetime
    buckets: list[TrafficBucket]
    served_models: list[ModelTraffic]


class ProviderNode(BaseModel):
    provider: Provider
    health: ProviderHealth | None
    enabled_models: list[str]
    catalog_models: int


class OverviewSnapshot(BaseModel):
    database_available: bool
    recent_requests: list[RequestSummary] | None
    providers: list[ProviderNode] = Field(default_factory=list)
    provider_health_available: bool = True
