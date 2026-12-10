export async function request<T>(
  url: string, options?: RequestInit, acceptError?: (result: unknown) => result is T,
): Promise<T> {
  const response = await fetch(url, { cache: "no-store", ...options });
  if (!response.ok) {
    const body = await response.json().catch(() => null);
    if (acceptError?.(body)) return body;
    const detail = body?.detail;
    throw new Error(typeof detail === "string" ? detail : detail?.[0]?.msg ?? "Could not load or save data.");
  }
  return response.json();
}
