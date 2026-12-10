import { useEffect, useState, type FormEvent } from "react";
import { useWorkspaceApi } from "./workspaceApi";
import { ExportButtons } from "./exports";
import { ExperimentChart } from "./ExperimentChart";
import { count, percent, usd, type Experiment, type ExperimentReport } from "./experimentTypes";

const preferences = ["balanced", "cost", "speed", "quality"];
const taskTypes = ["coding", "system_design", "data_analysis", "math", "summarization",
  "translation", "writing", "factual", "general"];
const complexityLevels = ["easy", "medium", "hard"];
const display = (key: string) => key.replaceAll("_", " ").replace(/^./, (letter) => letter.toUpperCase());
const signed = new Intl.NumberFormat(undefined, { signDisplay: "exceptZero", maximumFractionDigits: 1 });

type DraftArm = { label: string; strategy: string; allocation: number };
const initialDraft: DraftArm[] = [
  { label: "Fixed baseline", strategy: "", allocation: 50 },
  { label: "Balanced", strategy: "balanced", allocation: 50 },
];

function splitEvenly(arms: DraftArm[]) {
  const base = Math.floor(100 / arms.length);
  return arms.map((arm, index) => ({ ...arm, allocation: base + Number(index < 100 % arms.length) }));
}

function ResultTable({ report }: { report: ExperimentReport }) {
  const labels = new Map(report.experiment.arms.map((arm) => [arm.id, arm.label]));
  return (
    <div className="experiment-table-wrap">
      <table className="experiment-table">
        <caption>Results by strategy</caption>
        <thead><tr>
          <th scope="col">Strategy</th><th scope="col">Cost per 1,000</th><th scope="col">Quality</th>
          <th scope="col">Graded / sampled</th><th scope="col">p95 latency</th><th scope="col">Unserved</th>
          <th scope="col">Frontier</th>
        </tr></thead>
        <tbody>{report.arms.map((row) => {
          const finalized = row.assigned_requests - row.pending_requests;
          return <tr key={row.arm_id}>
            <th scope="row">
              {labels.get(row.arm_id)}
              <small>{count(row.assigned_requests)} requests · {count(row.assigned_subjects)} subjects</small>
              <small>{count(row.pending_requests)} pending · 👍 {row.positive_feedback} · 👎 {row.negative_feedback}</small>
            </th>
            <td>{usd(row.cost_per_1000_usd)}<small>{row.priced_requests}/{finalized} priced</small>
              {finalized > 0 && row.cost_per_1000_usd === null && <small>{usd(row.known_cost_usd)} known spend</small>}
              {row.cost_delta_vs_control_per_1000_usd !== null &&
                <small>{Number(row.cost_delta_vs_control_per_1000_usd) > 0 ? "+" : ""}{usd(row.cost_delta_vs_control_per_1000_usd)} vs control</small>}
            </td>
            <td>{percent(row.quality)}
              {row.quality_interval_95 && <small>{percent(row.quality_interval_95[0])}–{percent(row.quality_interval_95[1])}</small>}
              {row.quality_delta_vs_control_pp !== null && <small>{signed.format(row.quality_delta_vs_control_pp)} pp vs control</small>}
            </td>
            <td>{row.graded_requests}/{row.sampled_requests}</td>
            <td>{row.p95_latency_ms === null ? "—" : `${count(row.p95_latency_ms)} ms`}</td>
            <td>{percent(row.failure_rate)}</td>
            <td>{row.frontier === "unavailable" ? "—" : display(row.frontier)}
              {row.dominated_by.length > 0 && <small>By {row.dominated_by.map((id) => labels.get(id)).join(", ")}</small>}
              {row.incremental_cost_per_quality_point_usd !== null &&
                <small>{usd(row.incremental_cost_per_quality_point_usd)} per additional point</small>}
            </td>
          </tr>;
        })}</tbody>
      </table>
    </div>
  );
}

export function ExperimentDashboard() {
  const { request, workspace } = useWorkspaceApi();
  const canManage = workspace.role === "owner" || workspace.role === "admin";
  const [experiments, setExperiments] = useState<Experiment[]>([]);
  const [models, setModels] = useState<string[]>([]);
  const [experimentId, setExperimentId] = useState("");
  const [report, setReport] = useState<ExperimentReport | null>(null);
  const [task, setTask] = useState("");
  const [complexity, setComplexity] = useState("");
  const [maxLatency, setMaxLatency] = useState("");
  const [refresh, setRefresh] = useState(0);
  const [name, setName] = useState("");
  const [sample, setSample] = useState(10);
  const [arms, setArms] = useState<DraftArm[]>(initialDraft);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    const options = { signal: controller.signal };
    void Promise.all([request<Experiment[]>("/experiments", options), request<string[]>("/experiments/models", options)])
      .then(([available, modelIds]) => {
        if (controller.signal.aborted) return;
        setExperiments(available);
        setModels(modelIds);
        setExperimentId(available[0]?.id ?? "");
        if (modelIds[0]) setArms((current) => current.map((arm, i) =>
          i === 0 && arm.strategy === "" ? { ...arm, strategy: `fixed:${modelIds[0]}` } : arm));
      })
      .catch((problem: Error) => { if (!controller.signal.aborted) setError(problem.message); });
    return () => controller.abort();
  }, []);

  useEffect(() => {
    if (!experimentId) return;
    const controller = new AbortController();
    const query = new URLSearchParams();
    if (task) query.set("task", task);
    if (complexity) query.set("complexity", complexity);
    const latency = Number(maxLatency);
    if (latency >= 1 && Number.isInteger(latency)) query.set("max_p95_latency_ms", String(latency));
    void request<ExperimentReport>(`/experiments/${experimentId}/results?${query}`, { signal: controller.signal })
      .then((result) => { if (!controller.signal.aborted) setReport(result); })
      .catch((problem: Error) => { if (!controller.signal.aborted) setError(problem.message); });
    return () => controller.abort();
  }, [experimentId, task, complexity, maxLatency, refresh]);

  function updateArm(index: number, patch: Partial<DraftArm>) {
    setArms((current) => current.map((arm, i) => i === index ? { ...arm, ...patch } : arm));
  }

  async function start(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setBusy(true);
    setError("");
    try {
      const created = await request<Experiment>("/experiments", {
        method: "POST", headers: { "content-type": "application/json" },
        body: JSON.stringify({
          name, grading_sample_percent: sample,
          arms: arms.map(({ label, strategy, allocation }, index) => ({
            id: `arm-${index + 1}`, label, allocation,
            ...(strategy.startsWith("fixed:") ? { fixed_model_id: strategy.slice(6) } : { preference: strategy }),
          })),
        }),
      });
      setExperiments((current) => [created, ...current]);
      setReport(null);
      setExperimentId(created.id);
      setName("");
    } catch (problem) {
      setError(problem instanceof Error ? problem.message : "Could not start the experiment.");
    } finally {
      setBusy(false);
    }
  }

  async function stop() {
    setBusy(true);
    setError("");
    try {
      const stopped = await request<Experiment>(`/experiments/${experimentId}/stop`, { method: "PUT" });
      setExperiments((current) => current.map((item) => item.id === stopped.id ? stopped : item));
      setRefresh((version) => version + 1);
    } catch (problem) {
      setError(problem instanceof Error ? problem.message : "Could not stop the experiment.");
    } finally {
      setBusy(false);
    }
  }

  const total = arms.reduce((sum, arm) => sum + arm.allocation, 0);
  const choices = [...preferences, ...models.map((model) => `fixed:${model}`)];
  const nextChoice = choices.find((choice) => !arms.some((arm) => arm.strategy === choice));
  const current = experiments.find((experiment) => experiment.id === experimentId);
  return (
    <section className="experiments">
      <h2>Routing experiments</h2>
      {error && <p className="experiment-error" role="alert">{error}</p>}
      <details open={experiments.length === 0 ? true : undefined}>
        <summary>New experiment</summary>
        <form onSubmit={start} className="experiment-form">
          <div className="experiment-controls">
            <label>Experiment name <input required maxLength={80} value={name} onChange={(event) => setName(event.target.value)} /></label>
            <label>Requests sampled for grading (%) <input type="number" min="1" max="100" required value={sample}
              onChange={(event) => setSample(event.target.valueAsNumber)} /></label>
          </div>
          {arms.map((arm, index) => (
            <fieldset key={index} className="experiment-controls experiment-arm">
              <legend>{index === 0 ? "Control" : `Variant ${index}`}</legend>
              <label>Label <input required maxLength={80} value={arm.label} onChange={(event) => updateArm(index, { label: event.target.value })} /></label>
              <label>Strategy
                <select required value={arm.strategy} onChange={(event) => updateArm(index, { strategy: event.target.value })}>
                  <option value="">Choose a strategy</option>
                  <optgroup label="Routing preferences">{preferences.map((mode) => <option key={mode} value={mode}>{display(mode)}</option>)}</optgroup>
                  <optgroup label="Fixed models">{models.map((model) => <option key={model} value={`fixed:${model}`}>{model}</option>)}</optgroup>
                </select>
              </label>
              <label>Allocation (%) <input required type="number" min="1" max="100" value={arm.allocation}
                onChange={(event) => updateArm(index, { allocation: event.target.valueAsNumber })} /></label>
              {arms.length > 2 && index > 0 && <button type="button" className="experiment-secondary"
                onClick={() => setArms(splitEvenly(arms.filter((_, i) => i !== index)))}>Remove</button>}
            </fieldset>
          ))}
          <div className="experiment-actions">
            <button type="submit" disabled={busy || total !== 100 || !canManage}>Start experiment</button>
            {nextChoice && arms.length < 6 && <button type="button" className="experiment-secondary"
              onClick={() => setArms(splitEvenly([...arms, { label: display(nextChoice), strategy: nextChoice, allocation: 1 }]))}>
              Add variant
            </button>}
            <span>Allocation total {total || 0}%</span>
          </div>
        </form>
      </details>
      {current && <>
        <div className="experiment-controls">
          <label>Experiment
            <select value={experimentId} onChange={(event) => { setReport(null); setExperimentId(event.target.value); }}>
              {experiments.map((item) => <option key={item.id} value={item.id}>{item.name}{item.stopped_at ? " (stopped)" : ""}</option>)}
            </select>
          </label>
          <label>Task
            <select value={task} onChange={(event) => { setReport(null); setTask(event.target.value); }}>
              <option value="">All tasks</option>
              {taskTypes.map((item) => <option key={item} value={item}>{display(item)}</option>)}
            </select>
          </label>
          <label>Difficulty
            <select value={complexity} onChange={(event) => { setReport(null); setComplexity(event.target.value); }}>
              <option value="">All difficulties</option>
              {complexityLevels.map((item) => <option key={item} value={item}>{display(item)}</option>)}
            </select>
          </label>
          <label>Max p95 latency (ms)
            <input type="number" min="1" step="1" placeholder="Any latency" value={maxLatency}
              onChange={(event) => { setReport(null); setMaxLatency(event.target.value); }} />
          </label>
        </div>
        <div className="experiment-actions">
          <button type="button" className="experiment-secondary" onClick={() => setRefresh((version) => version + 1)}>Refresh results</button>
          {current.stopped_at === null && canManage && <button type="button" className="experiment-secondary" disabled={busy}
            onClick={() => void stop()}>Stop experiment</button>}
          <span role="status">{current.stopped_at ? "Stopped" : "Active"} · {current.strategy_version}</span>
        </div>
        <aside className="experiment-enrollment">
          <label>Experiment ID <input readOnly value={current.id} /></label>
          <p>Send this ID and a stable <code>experiment_subject_id</code> with generation requests.</p>
        </aside>
        {report && <>
          <ExportButtons name="fulcrum-experiment" data={{ task, complexity, ...report }} rows={report.arms.map(
            ({ quality_interval_95, dominated_by, ...row }) => ({
              ...row, task, complexity, quality_lower_95: quality_interval_95?.[0], quality_upper_95: quality_interval_95?.[1],
              dominated_by: dominated_by.join(", "),
            }),
          )} />
          <ExperimentChart report={report} /><ResultTable report={report} />
        </>}
      </>}
    </section>
  );
}
