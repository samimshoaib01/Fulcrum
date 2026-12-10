import { describe, expect, it } from "vitest";
import { parseBenchmarkUpload } from "./benchmarkImport";

const summary = { arm: "router:balanced", cases: 2, pass_rate: 0.5 };
const report = {
  benchmark: "routerbench", execution: "replay", case_count: 2, seed: 42,
  summaries: [summary], results: [{ case_id: "example" }], comparisons: [],
};

describe("benchmark uploads", () => {
  it("uses the report summary without submitting per-case rows", () => {
    const upload = parseBenchmarkUpload(report);
    expect(upload.type).toBe("report");
    if (upload.type !== "report") return;
    expect(upload.report).toMatchObject({ case_count: 2, summaries: [summary] });
    expect(upload.report).not.toHaveProperty("results");
    expect(upload.report).not.toHaveProperty("comparisons");
  });

  it("offers both RouterBench runs and defaults to the normalized one", () => {
    const normalized = { ...report, normalization: "eligible-median-ratio" };
    const upload = parseBenchmarkUpload({
      routerbench_before: report,
      routerbench_after: normalized,
      live_smoke: { mmlu: report },
    });
    expect(upload.type).toBe("comparison");
    if (upload.type !== "comparison") return;
    expect(upload.comparisons.map((option) => option.key)).toEqual(["routerbench_after", "routerbench_before"]);
    expect(upload.comparisons[0].report.normalization).toBe(normalized.normalization);
    expect(upload.comparisons[1].report.normalization).toBeUndefined();
  });

  it("rejects exports that lack a strategy summary", () => {
    for (const data of [null, [summary], { summaries: [] }, { routerbench_after: { summaries: [] } }]) {
      expect(() => parseBenchmarkUpload(data)).toThrow("strategy summaries");
    }
  });
});
