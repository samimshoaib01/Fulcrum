const comparisonRuns = [
  { key: "routerbench_after", label: "After normalization" },
  { key: "routerbench_before", label: "Before normalization" },
] as const;

function reportPayload(value: unknown) {
  if (!value || typeof value !== "object" || !("summaries" in value)) return null;
  if (!Array.isArray(value.summaries) || value.summaries.length === 0) return null;

  const { benchmark, execution, case_count, seed, case_fingerprint_sha256, normalization,
    calibration_database_used, max_output_tokens, models, summaries } = value as Record<string, unknown>;
  return { benchmark, execution, case_count, seed, case_fingerprint_sha256, normalization,
    calibration_database_used, max_output_tokens, models, summaries };
}

type Comparison = {
  key: typeof comparisonRuns[number]["key"];
  label: string;
  report: NonNullable<ReturnType<typeof reportPayload>>;
};

export function parseBenchmarkUpload(value: unknown) {
  const report = reportPayload(value);
  if (report) return { type: "report", report } as const;

  const comparisons: Comparison[] = [];
  if (value && typeof value === "object") {
    for (const run of comparisonRuns) {
      const report = reportPayload((value as Record<string, unknown>)[run.key]);
      if (report?.benchmark === "routerbench") comparisons.push({ ...run, report });
    }
  }
  if (comparisons.length) return { type: "comparison", comparisons } as const;

  throw new Error("Choose a Fulcrum evaluation report or RouterBench normalization comparison with strategy summaries.");
}
