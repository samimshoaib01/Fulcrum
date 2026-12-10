import type { RequestSummary } from "./routingTypes";

export type TrafficRange = "1h" | "24h" | "7d";
export const outcomes = ["completed", "failed", "unserved", "pending"] as const;
export type Outcome = typeof outcomes[number];
export type TrafficBucket = { starts_at: string } & Record<Outcome, number>;

export type TrafficHistory = {
  range: TrafficRange;
  as_of: string;
  bucket_seconds: number;
  buckets: TrafficBucket[];
  served_models: { model_id: string; requests: number }[];
};

export type ProviderNode = {
  provider: string;
  enabled_models: string[];
  catalog_models: number;
  health: {
    circuit: "closed" | "open" | "half_open";
    consecutive_failures: number;
    successful_attempts: number;
    failed_attempts: number;
    last_error: string | null;
    retry_after_seconds: number | null;
    probe_in_flight: boolean;
  } | null;
};

export type OverviewSnapshot = {
  database_available: boolean;
  providers: ProviderNode[];
  provider_health_available?: boolean;
  recent_requests: RequestSummary[] | null;
};

export function providerState(node: ProviderNode) {
  const health = node.health;
  if (!health) return "Inactive";
  if (health.circuit === "open") return "Circuit open";
  if (health.circuit === "half_open") return health.probe_in_flight ? "Probing" : "Probe ready";
  if (node.enabled_models.length === 0) return "No enabled models";
  if (!health.successful_attempts && !health.failed_attempts) return "Awaiting traffic";
  return health.last_error ? "Recent error" : "Healthy";
}

export function trafficTotals(buckets: readonly TrafficBucket[]): Record<Outcome, number> {
  const totals = { completed: 0, failed: 0, unserved: 0, pending: 0 };
  for (const bucket of buckets) for (const outcome of outcomes) totals[outcome] += bucket[outcome];
  return totals;
}
