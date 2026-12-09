import { afterEach, expect, test, vi } from "vitest";
import { getHealth } from "./health";

afterEach(() => vi.unstubAllGlobals());

test("reports healthy when the API and database are available", async () => {
  const fetch = vi.fn().mockResolvedValue(
    Response.json({ status: "ok", database: "ok" }),
  );
  vi.stubGlobal("fetch", fetch);

  await expect(getHealth()).resolves.toBe("healthy");
  expect(fetch).toHaveBeenCalledWith("/health", expect.any(Object));
});

test("reports unavailable when the health endpoint returns 503", async () => {
  vi.stubGlobal("fetch", vi.fn().mockResolvedValue(new Response(null, { status: 503 })));

  await expect(getHealth()).resolves.toBe("unavailable");
});

test("reports unavailable when the backend cannot be reached", async () => {
  vi.stubGlobal("fetch", vi.fn().mockRejectedValue(new TypeError("Connection failed")));

  await expect(getHealth()).resolves.toBe("unavailable");
});
