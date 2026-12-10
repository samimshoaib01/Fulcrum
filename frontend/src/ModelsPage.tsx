import { useEffect, useState } from "react";
import { useWorkspaceApi } from "./workspaceApi";
import { ExportButtons } from "./exports";
import { ProviderTopology } from "./OverviewDashboard";
import { providerState, type ProviderNode } from "./overviewTypes";
import { count, label, levels, money, pct, tasks } from "./routingTypes";

type Evidence = { value: number | null; source: string; sample_count: number };
export type CatalogModel = {
  id: string; provider: string; provider_model: string; enabled: boolean; available: boolean;
  capabilities: string[]; effective_capabilities: string[]; context_window_tokens: number; max_output_tokens: number;
  input_usd_per_million_tokens: string; output_usd_per_million_tokens: string;
  performance: { p95_latency_ms: Evidence; quality: Evidence };
  feedback: { positive: number; negative: number }; learned_quality: number | null;
};
export type Catalog = { models: CatalogModel[]; providers: ProviderNode[]; measurements_available: boolean; provider_health_available?: boolean };

const capabilities = ["vision", "audio_input", "file_input", "web_search", "tool_calling", "structured_output"];
const evidence = (reading: Evidence) => label(reading.source) + (reading.sample_count ? ` · ${reading.sample_count} samples` : "");

export function ModelsPage() {
  const { request } = useWorkspaceApi();
  const [catalog, setCatalog] = useState<Catalog | null>(null);
  const [task, setTask] = useState("factual");
  const [level, setLevel] = useState("easy");
  const [provider, setProvider] = useState("");
  const [onlyAvailable, setOnlyAvailable] = useState(false);
  const [refresh, setRefresh] = useState(0);
  const [error, setError] = useState("");
  const [loading, setLoading] = useState(true);
  useEffect(() => {
    const controller = new AbortController();
    const query = new URLSearchParams({ task, complexity: level });
    setLoading(true);
    setError("");
    void request<Catalog>(`/models?${query}`, { signal: controller.signal })
      .then((value) => { if (!controller.signal.aborted) { setCatalog(value); setLoading(false); } })
      .catch((problem: Error) => {
        if (!controller.signal.aborted) { setError(problem.message); setLoading(false); }
      });
    return () => controller.abort();
  }, [task, level, refresh]);

  const models = catalog?.models.filter((model) => (!provider || model.provider === provider) &&
    (!onlyAvailable || model.available)) ?? [];
  const providers = new Map(catalog?.providers.map((item) => [item.provider, item]));
  const exportRows = models.map((model) => {
    const node = providers.get(model.provider);
    return {
      model_id: model.id, provider: model.provider, provider_model: model.provider_model, enabled: model.enabled,
      available: model.available, provider_health: node ? providerState(node) : null,
      context_tokens: model.context_window_tokens, maximum_output_tokens: model.max_output_tokens,
      input_usd_per_million_tokens: model.input_usd_per_million_tokens, output_usd_per_million_tokens: model.output_usd_per_million_tokens,
      latency_p95_ms: model.performance.p95_latency_ms.value, latency_source: model.performance.p95_latency_ms.source,
      latency_samples: model.performance.p95_latency_ms.sample_count, quality: model.performance.quality.value,
      quality_source: model.performance.quality.source, quality_samples: model.performance.quality.sample_count,
      learned_quality: model.learned_quality, positive_feedback: model.feedback.positive, negative_feedback: model.feedback.negative,
      catalog_capabilities: model.capabilities.join(", "), effective_capabilities: model.effective_capabilities.join(", "),
    };
  });

  return <>
    <header className="page-heading"><div><h1>Models &amp; providers</h1>
      <p>Inspect routing inputs, generation capabilities, and provider circuit health.</p></div>
      <button className="request-button secondary" type="button" onClick={() => setRefresh((value) => value + 1)}>Refresh</button>
    </header>
    {error && <p className="request-error" role="alert">{error}</p>}
    <div className="catalog-layout">
      <section className="trace-panel catalog-models">
        <div className="trace-panel-header"><div><h2>Model catalog</h2><p>USD rates are per million tokens.</p></div>
          {catalog && !loading && <ExportButtons name="fulcrum-models" rows={exportRows} data={{ task, complexity: level, models }} />}
        </div>
        <div className="request-filters">
          <label className="request-field">Task<select value={task} onChange={(event) => setTask(event.target.value)}>
            {tasks.map((item) => <option key={item} value={item}>{label(item)}</option>)}
          </select></label>
          <label className="request-field">Difficulty<select value={level} onChange={(event) => setLevel(event.target.value)}>
            {levels.map((item) => <option key={item} value={item}>{label(item)}</option>)}
          </select></label>
          <label className="request-field">Provider<select value={provider} onChange={(event) => setProvider(event.target.value)}>
            <option value="">All providers</option>{[...providers.keys()].map((item) => <option key={item} value={item}>{label(item)}</option>)}
          </select></label>
        </div>
        <label className="manage-check"><input type="checkbox" checked={onlyAvailable}
          onChange={(event) => setOnlyAvailable(event.target.checked)} /> Available for generation only</label>
        {loading ? <p className="request-empty" role="status">Loading models…</p> : models.length ? (
          <div className="manage-table-wrap"><table className="manage-table">
            <thead><tr><th scope="col">Model</th><th scope="col">Input / output</th><th scope="col">Context / max output</th>
              <th scope="col">p95 latency</th><th scope="col">Quality</th></tr></thead>
            <tbody>{models.map((model) => <tr key={model.id}>
              <th scope="row">{model.id}<small>{model.provider_model}</small>
                <small>{model.available ? "Available" : model.enabled ? "Adapter unavailable" : "Disabled"}</small></th>
              <td>{money(model.input_usd_per_million_tokens)} / {money(model.output_usd_per_million_tokens)}</td>
              <td>{count(model.context_window_tokens)} / {count(model.max_output_tokens)}</td>
              <td>{model.performance.p95_latency_ms.value == null ? "—" : `${count(model.performance.p95_latency_ms.value)} ms`}
                <small>{evidence(model.performance.p95_latency_ms)}</small></td>
              <td>{model.performance.quality.value == null ? "—" : pct(model.performance.quality.value)}
                <small>{evidence(model.performance.quality)}</small>
                {model.learned_quality != null && <small>Learned {pct(model.learned_quality)} · {model.feedback.positive + model.feedback.negative} ratings</small>}</td>
            </tr>)}</tbody>
          </table></div>
        ) : !error && <p className="request-empty">No matching models.</p>}
      </section>
      <section className="trace-panel catalog-topology">
        <div className="trace-panel-header"><div><h2>Provider health</h2><p>Observed generation attempts</p></div></div>
        <ProviderTopology providers={catalog?.providers} available={catalog?.provider_health_available} />
      </section>
    </div>
    {models.length > 0 && !loading && <section className="trace-panel manage-section">
      <div className="trace-panel-header"><div><h2>Capabilities</h2><p>Available capabilities require support from both the model and its generation adapter.</p></div></div>
      <div className="manage-table-wrap"><table className="manage-table capability-table">
        <thead><tr><th scope="col">Model</th>{capabilities.map((item) => <th scope="col" key={item}>{label(item)}</th>)}</tr></thead>
        <tbody>{models.map((model) => <tr key={model.id}><th scope="row">{model.id}</th>
          {capabilities.map((item) => <td key={item}>{model.effective_capabilities.includes(item)
            ? <span className="capability-yes">Available</span> : model.capabilities.includes(item) ? "Catalog only" : "—"}</td>)}
        </tr>)}</tbody>
      </table></div>
    </section>}
  </>;
}
