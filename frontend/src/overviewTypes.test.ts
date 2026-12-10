import { describe, expect, it } from "vitest";
import { providerState, trafficTotals, type ProviderNode } from "./overviewTypes";

const node: ProviderNode = {
  provider: "mock", enabled_models: ["mock:fast"], catalog_models: 1,
  health: { circuit: "closed", consecutive_failures: 0, successful_attempts: 0, failed_attempts: 0,
    last_error: null, retry_after_seconds: null, probe_in_flight: false },
};

describe("overview data", () => {
  it("distinguishes inactive providers, unobserved health, and circuit recovery", () => {
    expect(providerState({ ...node, health: null })).toBe("Inactive");
    expect(providerState(node)).toBe("Awaiting traffic");
    expect(providerState({ ...node, health: { ...node.health!, circuit: "open" } })).toBe("Circuit open");
    expect(providerState({ ...node, health: { ...node.health!, circuit: "half_open", probe_in_flight: true } })).toBe("Probing");
    expect(providerState({ ...node, health: { ...node.health!, successful_attempts: 1 } })).toBe("Healthy");
  });

  it("sums unserved and pending separately from execution failures", () => {
    expect(trafficTotals([
      { starts_at: "a", completed: 2, failed: 1, unserved: 0, pending: 0 },
      { starts_at: "b", completed: 1, failed: 0, unserved: 2, pending: 3 },
    ])).toEqual({ completed: 3, failed: 1, unserved: 2, pending: 3 });
  });
});
