export class ApiError extends Error {
  constructor(message: string, public readonly status: number) {
    super(message);
  }
}

export async function request<T>(
  url: string, options?: RequestInit, acceptError?: (result: unknown) => result is T,
): Promise<T> {
  const headers = new Headers(options?.headers);
  if (options?.method && !["GET", "HEAD", "OPTIONS"].includes(options.method.toUpperCase())) {
    headers.set("X-Fulcrum-Request", "1");
  }
  const response = await fetch(url, { cache: "no-store", ...options, headers });
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    if (acceptError?.(body)) return body;
    const detail = body?.detail;
    throw new ApiError(typeof detail === "string" ? detail : detail?.[0]?.msg ?? "Could not load or save data.", response.status);
  }
  return response.status === 204 ? undefined as T : response.json();
}
