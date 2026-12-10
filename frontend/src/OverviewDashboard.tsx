import { useWorkspaceApi } from "./workspaceApi";
import { useEffect, useState } from "react";
import type { HealthStatus } from "./health";
import { ExportButtons } from "./exports";
import { Status } from "./RoutingTrace";
import { count, label, stamp, type RequestSummary } from "./routingTypes";
import { ModelMix, TrafficChart } from "./TrafficChart";
import { providerState, trafficTotals, type OverviewSnapshot, type ProviderNode, type TrafficHistory, type TrafficRange } from "./overviewTypes";
import "./overview.css";

const providerNames: Record<string, string> = {
  openai: "OpenAI", anthropic: "Anthropic", gemini: "Gemini", groq: "Groq", openrouter: "OpenRouter",
  deepseek: "DeepSeek", together: "Together AI", ollama: "Ollama", mock: "Mock",
};
const ranges: { key: TrafficRange; title: string }[] = [
  { key: "1h", title: "1 hour" }, { key: "24h", title: "24 hours" }, { key: "7d", title: "7 days" },
];

export function ProviderTopology({ providers, available }: { providers?: ProviderNode[]; available?: boolean }) {
  const [selected, setSelected] = useState("");
  const ordered = [...(providers ?? [])].sort((a, b) => Number(!!b.health) - Number(!!a.health));
  const provider = ordered.find((node) => node.provider === selected) ?? ordered[0];
  if (available === false) return <p className="overview-empty" role="status">Provider health is temporarily unavailable.</p>;
  if (!provider) return <p className="overview-empty">Loading providers…</p>;
  const health = provider.health;
  return <>
    <div className="topology-hub"><span className="topology-hub-dot" aria-hidden="true" />Fulcrum router</div>
    <div className="topology-branches">
      {ordered.map((node) => {
        const state = providerState(node);
        const tone = node.health?.circuit === "open" ? "error" :
          (node.health?.circuit === "half_open" || state === "Recent error") ? "warn" :
          state === "Healthy" ? "healthy" : "idle";
        return <button key={node.provider} type="button" className={`topology-provider tone-${tone}`}
          aria-pressed={node.provider === provider.provider} onClick={() => setSelected(node.provider)}>
          <span>{providerNames[node.provider] ?? label(node.provider)}</span>
          <small>{state}</small>
        </button>;
      })}
    </div>
    <div className="provider-detail">
      <strong>{providerNames[provider.provider] ?? label(provider.provider)} · {providerState(provider)}</strong>
      {health && <p>{count(health.successful_attempts)} successful · {count(health.failed_attempts)} failed attempts</p>}
      {health?.last_error && <p>Last error · {label(health.last_error)}</p>}
      {health?.retry_after_seconds ? <p>Retry in {health.retry_after_seconds} s</p> : null}
      {provider.enabled_models.length > 0
        ? <p>Enabled models · {provider.enabled_models.join(", ")}</p>
        : <p>{provider.catalog_models} catalog {provider.catalog_models === 1 ? "entry" : "entries"} · 0 enabled models</p>}
    </div>
  </>;
}

function LiveRequests({ rows }: { rows: RequestSummary[] | null }) {
  if (!rows) return <p className="overview-empty">Loading recent requests…</p>;
  if (rows.length === 0) return <div className="overview-empty"><p>No requests yet.</p>
    <a className="request-link" href="#playground">Try a prompt in Playground ↗</a></div>;
  return <div className="overview-feed">
    {rows.map((row) => <a key={row.id} href={`#requests/${row.id}`} className="overview-feed-row"
      aria-label={`View ${row.status.replaceAll("_", " ")} request ${row.id}`}>
      <div><strong>{label(row.task)}</strong><small>{row.id.slice(0, 8)} · {label(row.complexity)}</small></div>
      <div className="overview-feed-model">{row.served_model_id ?? "—"}</div>
      <Status value={row.status} />
      <time dateTime={row.created_at} title={stamp(row.created_at)}>
        {new Date(row.created_at).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" })}
      </time>
    </a>)}
  </div>;
}

export function OverviewDashboard({ onHealth }: { onHealth: (status: HealthStatus) => void }) {
  const { url } = useWorkspaceApi();
  const [period, setPeriod] = useState<TrafficRange>("24h");
  const [connection, setConnection] = useState<"connecting" | "live" | "reconnecting">("connecting");
  const [snapshot, setSnapshot] = useState<OverviewSnapshot | null>(null);
  const [rows, setRows] = useState<RequestSummary[] | null>(null);
  const [traffic, setTraffic] = useState<TrafficHistory | null>(null);
  const [trafficError, setTrafficError] = useState(false);

  useEffect(() => {
    const events = new EventSource(url(`/overview/live?range=${period}`));
    setConnection("connecting");
    setTraffic(null);
    setTrafficError(false);
    events.onopen = () => setConnection("live");
    events.onerror = () => setConnection("reconnecting");
    events.addEventListener("snapshot", (event: MessageEvent<string>) => {
      const next = JSON.parse(event.data) as OverviewSnapshot;
      setSnapshot(next);
      onHealth(next.database_available ? "healthy" : "unavailable");
      if (next.recent_requests !== null) setRows(next.recent_requests);
    });
    events.addEventListener("traffic", (event: MessageEvent<string>) => {
      const next = JSON.parse(event.data) as TrafficHistory;
      setTraffic(next);
      setTrafficError(false);
    });
    events.addEventListener("traffic-unavailable", () => setTrafficError(true));
    return () => events.close();
  }, [period, onHealth, url]);

  const totals = trafficTotals(traffic?.buckets ?? []);
  const requestCount = totals.completed + totals.failed + totals.unserved + totals.pending;
  const providers = snapshot?.provider_health_available === false ? undefined : snapshot?.providers.filter((node) => node.health !== null && node.enabled_models.length > 0).length;
  const stats = [
    { label: "Requests", value: traffic ? count(requestCount) : "—", description: "In selected range", tone: "neutral" },
    { label: "Completed", value: traffic ? count(totals.completed) : "—", description: "Responses served", tone: "good" },
    { label: "Failed", value: traffic ? count(totals.failed) : "—", description: "Execution errors", tone: "bad" },
    { label: "Configured adapters", value: providers == null ? "—" : count(providers), description: "With enabled models", tone: "neutral" },
  ];
  const badge = { connecting: "Connecting", live: "Live", reconnecting: "Reconnecting" };

  return (
    <>
      <header className="page-heading overview-heading">
        <div><h1>Overview</h1><p>Request activity, traffic trends, and provider health.</p></div>
        <div className={`overview-stream stream-${connection}`} role="status">{badge[connection]}</div>
      </header>
      {snapshot && !snapshot.database_available && <p className="request-error" role="status">
        The database is unavailable. Request history may be stale.
      </p>}
      <div className="overview-stats" aria-label="Routing activity">
        {stats.map((item) => <div className={`overview-stat stat-${item.tone}`} key={item.label}>
          <span>{item.label}</span><strong>{item.value}</strong><small>{item.description}</small>
        </div>)}
      </div>
      <div className="overview-grid">
        <section className="trace-panel overview-traffic">
          <div className="trace-panel-header overview-panel-header"><div><h2>Request traffic</h2><p>Volume by outcome</p></div>
            <div className="request-actions">
              {traffic && <ExportButtons name={`fulcrum-traffic-${period}`} rows={traffic.buckets} data={traffic} />}
              <label className="request-field overview-range"><span className="overview-visually-hidden">Traffic range</span>
                <select value={period} onChange={(event) => setPeriod(event.target.value as TrafficRange)}>
                  {ranges.map((option) => <option key={option.key} value={option.key}>{option.title}</option>)}
                </select>
              </label>
            </div>
          </div>
          {trafficError && <p className="request-error" role="status">Traffic history is unavailable.</p>}
          {traffic ? <TrafficChart traffic={traffic} /> : !trafficError && <p className="overview-empty">Loading traffic…</p>}
        </section>
        <section className="trace-panel overview-topology">
          <div className="trace-panel-header"><div><h2>Provider topology</h2><p>Adapters, enabled models, and circuit health</p></div></div>
          <ProviderTopology providers={snapshot?.providers} available={snapshot?.provider_health_available} />
        </section>
        <section className="trace-panel overview-recent">
          <div className="trace-panel-header"><div><h2>Live requests</h2><p>Latest routing activity</p></div><a className="request-link" href="#requests">All requests ↗</a></div>
          <LiveRequests rows={rows} />
        </section>
        <section className="trace-panel overview-mix">
          <div className="trace-panel-header"><div><h2>Served models</h2><p>Completed requests in the selected range</p></div></div>
          <ModelMix traffic={traffic} />
        </section>
      </div>
    </>
  );
}
