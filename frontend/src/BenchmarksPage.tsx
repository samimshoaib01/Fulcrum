import { useEffect, useState, type ChangeEvent } from "react";
import { parseBenchmarkUpload } from "./benchmarkImport";
import { useWorkspaceApi } from "./workspaceApi";
import { ExportButtons } from "./exports";
import { count, money, pct, stamp } from "./routingTypes";

type Metrics = {
  cases: number; pass_rate: number; mean_score: number; known_cost_usd: string | null;
  cost_coverage: number; cost_per_pass_usd: string | null; p95_latency_ms: number | null;
  statuses: Record<string, number>;
  cases_with_measured_latency?: number | null;
  cases_with_measured_output_tokens?: number | null;
};
type Arm = Metrics & { arm: string; by_group: Record<string, Metrics> };
type BenchmarkRun = { id: string; created_at: string; benchmark: string; execution: string; case_count: number };
type Report = {
  benchmark: string; execution: string; case_count: number; seed: number; case_fingerprint_sha256: string;
  max_output_tokens?: number | null; normalization?: string | null; calibration_database_used: boolean;
  models: Record<string, { provider_model: string; provider: string }>; summaries: Arm[];
};
type SavedBenchmark = BenchmarkRun & { report: Report };
type Comparison = Extract<ReturnType<typeof parseBenchmarkUpload>, { type: "comparison" }>;
const benchmarkNames: Record<string, string> = { gsm8k: "GSM8K", humaneval: "HumanEval", mmlu: "MMLU", routerbench: "RouterBench" };
const signed = new Intl.NumberFormat(undefined, { signDisplay: "exceptZero", maximumFractionDigits: 1 });
const armName = (id: string) => id.startsWith("fixed:") ? `Fixed · ${id.slice(6)}` :
  id.replace(/^router:/, "").replace(/^./, (letter) => letter.toUpperCase());

function costDelta(metrics: Metrics, baseline?: Metrics) {
  if (!baseline || baseline.cost_coverage !== 1 || metrics.cost_coverage !== 1 ||
      baseline.known_cost_usd === null || metrics.known_cost_usd === null || baseline.cases !== metrics.cases) return null;
  return Number(metrics.known_cost_usd) - Number(baseline.known_cost_usd);
}

export function BenchmarksPage() {
  const { request, workspace } = useWorkspaceApi();
  const canManage = workspace.role === "owner" || workspace.role === "admin";
  const [runs, setRuns] = useState<BenchmarkRun[]>([]);
  const [selected, setSelected] = useState("");
  const [run, setRun] = useState<SavedBenchmark | null>(null);
  const [group, setGroup] = useState("");
  const [baseline, setBaseline] = useState("");
  const [comparison, setComparison] = useState<Comparison | null>(null);
  const [comparisonKey, setComparisonKey] = useState("");
  const [importing, setImporting] = useState(false);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    void request<BenchmarkRun[]>("/benchmarks", { signal: controller.signal }).then((items) => {
      if (!controller.signal.aborted) { setRuns(items); setSelected(items[0]?.id ?? ""); setLoading(false); }
    }).catch((problem: Error) => {
      if (!controller.signal.aborted) { setError(problem.message); setLoading(false); }
    });
    return () => controller.abort();
  }, []);

  useEffect(() => {
    if (!selected) return;
    const controller = new AbortController();
    setLoading(true);
    setError("");
    void request<SavedBenchmark>(`/benchmarks/${selected}`, { signal: controller.signal }).then((item) => {
      if (!controller.signal.aborted) {
        setRun(item);
        setGroup("");
        setBaseline(item.report.summaries.find((arm) => arm.arm.startsWith("fixed:"))?.arm ?? item.report.summaries[0].arm);
        setLoading(false);
      }
    }).catch((problem: Error) => {
      if (!controller.signal.aborted) { setError(problem.message); setLoading(false); }
    });
    return () => controller.abort();
  }, [selected]);

  async function importReport(event: ChangeEvent<HTMLInputElement>) {
    const file = event.target.files?.[0];
    event.target.value = "";
    if (!file) return;
    setComparison(null);
    setImporting(true);
    setError("");
    try {
      const data = parseBenchmarkUpload(JSON.parse(await file.text()));
      if (data.type === "comparison") {
        setComparison(data);
        setComparisonKey(data.comparisons[0].key);
      } else {
        await saveReport(data.report);
      }
    } catch (problem) {
      setError(problem instanceof SyntaxError ? "The file does not contain valid JSON." :
        problem instanceof Error ? problem.message : "Could not import the benchmark report.");
    } finally {
      setImporting(false);
    }
  }

  async function saveReport(report: object) {
    const saved = await request<SavedBenchmark>("/benchmarks", {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(report),
    });
    setRuns((current) => [saved, ...current]);
    setSelected(saved.id);
    setComparison(null);
  }

  async function importComparison() {
    const report = comparison?.comparisons.find((run) => run.key === comparisonKey)?.report;
    if (!report) return;
    setImporting(true);
    setError("");
    try {
      await saveReport(report);
    } catch (problem) {
      setError(problem instanceof Error ? problem.message : "Could not import the benchmark report.");
    } finally {
      setImporting(false);
    }
  }

  const groups = [...new Set(run?.report.summaries.flatMap((arm) => Object.keys(arm.by_group)) ?? [])].sort();
  const rows = run?.report.summaries.flatMap((arm) => {
    const metrics = group ? arm.by_group[group] : arm;
    return metrics ? [{ arm: arm.arm, metrics }] : [];
  }) ?? [];
  const control = rows.find((row) => row.arm === baseline)?.metrics;
  const exportRows = rows.map(({ arm, metrics }) => ({
    benchmark: run?.benchmark, group: group || "All cases", arm, cases: metrics.cases, pass_rate: metrics.pass_rate,
    mean_score: metrics.mean_score, p95_latency_ms: metrics.p95_latency_ms, known_cost_usd: metrics.known_cost_usd,
    cost_coverage: metrics.cost_coverage, cost_per_pass_usd: metrics.cost_per_pass_usd,
    pass_rate_delta_vs_baseline_pp: control ? 100 * (metrics.pass_rate - control.pass_rate) : null,
    cost_delta_vs_baseline_usd: costDelta(metrics, control),
  }));

  return <>
    <header className="page-heading"><div><h1>Benchmark results</h1>
      <p>Compare routing modes with fixed models on the same benchmark cases.</p></div></header>
    {error && <p className="request-error" role="alert">{error}</p>}
    <section className="trace-panel">
      <div className="trace-panel-header"><div><h2>Benchmark runs</h2><p>Import a Fulcrum evaluation report or a RouterBench normalization comparison.</p></div></div>
      <div className="request-filters">
        <label className="request-field">Benchmark report<input type="file" accept=".json,application/json" disabled={importing || !canManage}
          onChange={(event) => void importReport(event)} /></label>
        {runs.length > 0 && <label className="request-field">Saved run<select value={selected} disabled={importing || !canManage}
          onChange={(event) => { setRun(null); setSelected(event.target.value); }}>
          {runs.map((item) => <option key={item.id} value={item.id}>{benchmarkNames[item.benchmark]} · {item.execution} · {stamp(item.created_at)}</option>)}
        </select></label>}
      </div>
      {comparison && <div className="request-filters">
        <label className="request-field">RouterBench comparison run
          <select value={comparisonKey} onChange={(event) => setComparisonKey(event.target.value)} disabled={importing}>
            {comparison.comparisons.map((run) => <option key={run.key} value={run.key}>{run.label}</option>)}
          </select>
        </label>
        <button className="request-button secondary" type="button" disabled={importing || !canManage}
          onClick={() => void importComparison()}>Import selected run</button>
      </div>}
      {importing && <p role="status">Importing benchmark report…</p>}
      {!run && !importing && <p className="manage-empty">{loading ? "Loading benchmark history…" :
        runs.length ? "Select a benchmark run to see its results." : "No benchmark runs yet."}</p>}
    </section>
    {run && !loading && <section className="trace-panel manage-section">
      <div className="trace-panel-header">
        <div><h2>{benchmarkNames[run.benchmark]}</h2><p>{run.execution === "replay" ? "Offline replay" : "Live generation"} · {count(run.case_count)} cases · Seed {run.report.seed}</p></div>
        <ExportButtons name={`fulcrum-${run.benchmark}`} rows={exportRows}
          data={run.report} />
      </div>
      <div className="request-filters">
        <label className="request-field">Task group<select value={group} onChange={(event) => setGroup(event.target.value)}>
          <option value="">All cases</option>{groups.map((item) => <option key={item}>{item}</option>)}</select></label>
        <label className="request-field">Comparison baseline<select value={baseline} onChange={(event) => setBaseline(event.target.value)}>
          {run.report.summaries.map((arm) => <option key={arm.arm} value={arm.arm}>{armName(arm.arm)}</option>)}</select></label>
      </div>
      <ul className="benchmark-bars" aria-label="Pass rate by strategy">{rows.map(({ arm, metrics }) => <li key={arm}>
        <span>{armName(arm)}</span><meter min="0" max="1" value={metrics.pass_rate} aria-label={`${armName(arm)} pass rate`} />
        <strong>{pct(metrics.pass_rate)}</strong>
      </li>)}</ul>
      <div className="manage-table-wrap"><table className="manage-table benchmark-table">
        <thead><tr><th scope="col">Strategy</th><th scope="col">Cases</th><th scope="col">Pass rate</th><th scope="col">Mean score</th>
          <th scope="col">Cost / pass</th><th scope="col">Known cost</th><th scope="col">p95 latency</th></tr></thead>
        <tbody>{rows.map(({ arm, metrics }) => {
          const delta = arm === baseline ? null : costDelta(metrics, control);
          return <tr key={arm}>
          <th scope="row">{armName(arm)}{arm === baseline && <small>Baseline</small>}</th>
          <td>{count(metrics.cases)}</td><td>{pct(metrics.pass_rate)}
            {control && arm !== baseline && <small>{signed.format(100 * (metrics.pass_rate - control.pass_rate))} pp vs baseline</small>}</td>
          <td>{pct(metrics.mean_score)}</td><td>{money(metrics.cost_per_pass_usd)}</td>
          <td>{money(metrics.known_cost_usd)}<small>{pct(metrics.cost_coverage)} priced</small>
            {delta != null && <small>{delta > 0 ? "+" : ""}{money(delta)} vs baseline</small>}</td>
          <td>{metrics.p95_latency_ms == null ? "—" : `${Math.round(metrics.p95_latency_ms)} ms`}
            {metrics.cases_with_measured_latency ? <small>{count(metrics.cases_with_measured_latency)} cases used measured scoring latency</small> : null}
          </td>
        </tr>; })}</tbody>
      </table></div>
      <details className="trace-disclosure"><summary>Run metadata</summary>
        <dl className="trace-definitions">
          <div><dt>Case fingerprint</dt><dd className="request-id">{run.report.case_fingerprint_sha256}</dd></div>
          {run.report.normalization && <div><dt>Normalization</dt><dd>{run.report.normalization}</dd></div>}
          {run.report.max_output_tokens && <div><dt>Max output tokens</dt><dd>{count(run.report.max_output_tokens)}</dd></div>}
          <div><dt>Calibration data</dt><dd>{run.report.calibration_database_used ? "Included" : "No calibration snapshot"}</dd></div>
          {Object.entries(run.report.models).map(([id, model]) => <div key={id}><dt>{id}</dt><dd>{model.provider_model}</dd></div>)}
        </dl>
      </details>
    </section>}
  </>;
}
