export type HealthStatus = "healthy" | "unavailable";

export async function getHealth(signal?: AbortSignal): Promise<HealthStatus> {
  try {
    const response = await fetch("/health", { signal, cache: "no-store" });
    if (!response.ok) {
      return "unavailable";
    }

    const health: { status?: unknown; database?: unknown } = await response.json();
    return health?.status === "ok" && health?.database === "ok"
      ? "healthy"
      : "unavailable";
  } catch {
    return "unavailable";
  }
}
