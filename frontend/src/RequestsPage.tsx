import { useEffect, useState } from "react";
import { useWorkspaceApi } from "./workspaceApi";
import { ExportButtons } from "./exports";
import { RoutingTrace, Status } from "./RoutingTrace";
import { label, levels, stamp, statuses, tasks, type History, type HistoryPage, type Plan, type Rating } from "./routingTypes";

function RequestDetail({ id }: { id: string }) {
  const { request, workspace } = useWorkspaceApi();
  const [item, setItem] = useState<History | null>(null);
  const [error, setError] = useState("");
  const [refresh, setRefresh] = useState(0);
  const [saving, setSaving] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    void request<History>(`/routing/requests/${encodeURIComponent(id)}`, { signal: controller.signal })
      .then((row) => { if (!controller.signal.aborted) { setItem(row); setError(""); } })
      .catch((problem: Error) => { if (!controller.signal.aborted) setError(problem.message); });
    return () => controller.abort();
  }, [id, refresh]);

  async function rate(rating: Rating) {
    setSaving(true);
    setError("");
    try {
      const saved = await request<{ rating: Rating }>(`/routing/requests/${encodeURIComponent(id)}/feedback`, {
        method: "PUT", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ rating }),
      });
      setItem((current) => current && { ...current, feedback: saved.rating });
    } catch (problem) {
      setError(problem instanceof Error ? problem.message : "Could not save feedback.");
    } finally {
      setSaving(false);
    }
  }

  const plan = item?.routing.analysis && item.routing.decision ? item.routing as Plan : undefined;
  return (
    <>
      <header className="page-heading detail-heading">
        <div><a href="#requests" className="request-back">← All requests</a><h1>Request details</h1>
          <p className="request-id">{id}{item && <> · {stamp(item.created_at)}</>}</p>
        </div>
        <div className="request-actions">
          {item && <ExportButtons name={`fulcrum-request-${id}`} data={item} rows={item.attempts.map((attempt) => ({
            model_id: attempt.model_id, provider: attempt.provider, status: attempt.status, elapsed_ms: attempt.elapsed_ms,
            estimated_cost_usd: attempt.estimated_cost_usd, attempt_number: attempt.attempt_number,
            error: attempt.error?.message, input_tokens: attempt.usage?.input_tokens, output_tokens: attempt.usage?.output_tokens,
          }))} />}
          <button className="request-button secondary" type="button" onClick={() => setRefresh((value) => value + 1)}>Refresh</button>
        </div>
      </header>
      {error && <p className="request-error" role="alert">{error}</p>}
      {item ? <>
        <RoutingTrace plan={plan} execution={{ status: item.status, served_model_id: item.served_model_id,
          attempts: item.attempts, error: item.error }} />
        {item.status === "completed" && workspace.role !== "viewer" && <section className="trace-panel request-feedback">
          <h3>Was the answer helpful?</h3>
          <div className="request-actions">
            <button type="button" className="request-button secondary" aria-pressed={item.feedback === "positive"}
              disabled={saving} onClick={() => void rate("positive")}>Helpful</button>
            <button type="button" className="request-button secondary" aria-pressed={item.feedback === "negative"}
              disabled={saving} onClick={() => void rate("negative")}>Unhelpful</button>
            {item.feedback && <button type="button" className="request-button secondary" disabled={saving}
              onClick={() => void rate(null)}>Clear rating</button>}
            <span className="request-note" role="status">{item.feedback ? "Rating saved" : ""}</span>
          </div>
        </section>}
      </> : !error && <div className="request-empty" role="status">Loading request…</div>}
    </>
  );
}

function Filter({ title, value, options, change }: {
  title: string; value: string; options: readonly string[]; change: (value: string) => void;
}) {
  return <label className="request-field">{title}<select value={value} onChange={(event) => change(event.target.value)}>
    <option value="">Any {title.toLowerCase()}</option>
    {options.map((option) => <option key={option} value={option}>{label(option)}</option>)}
  </select></label>;
}

export function RequestsPage({ id }: { id?: string }) {
  const { request, url } = useWorkspaceApi();
  const [filters, setFilters] = useState({ task: "", complexity: "", status: "", served_model_id: "" });
  const [cursors, setCursors] = useState<string[]>([]);
  const [page, setPage] = useState<HistoryPage | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [refresh, setRefresh] = useState(0);
  const before = cursors.at(-1);

  useEffect(() => {
    if (id) return;
    const controller = new AbortController();
    const params = new URLSearchParams({ limit: "15" });
    for (const [name, value] of Object.entries(filters)) if (value.trim()) params.set(name, value.trim());
    if (before) params.set("before", before);
    setLoading(true);
    setError("");
    void request<HistoryPage>(`/routing/requests?${params}`, { signal: controller.signal })
      .then((results) => { if (!controller.signal.aborted) { setPage(results); setLoading(false); } })
      .catch((problem: Error) => {
        if (!controller.signal.aborted) { setError(problem.message); setPage(null); setLoading(false); }
      });
    return () => controller.abort();
  }, [id, filters, before, refresh]);

  function changeFilter(key: keyof typeof filters, value: string) {
    setFilters((current) => ({ ...current, [key]: value }));
    setCursors([]);
  }

  if (id) return <RequestDetail key={id} id={id} />;
  const filtered = Object.values(filters).some((value) => value.trim());
  const exportQuery = new URLSearchParams(Object.fromEntries(
    Object.entries(filters).filter(([, value]) => value.trim()).map(([key, value]) => [key, value.trim()]),
  ));
  return (
    <>
      <header className="page-heading">
        <div><h1>Requests</h1><p>Inspect model choices, fallbacks, and feedback for completed and in-flight requests.</p></div>
        <a className="request-button primary" href="#playground">Open Playground <span aria-hidden="true">↗</span></a>
      </header>
      <section className="trace-panel request-list" aria-label="Request history">
        <div className="trace-panel-header"><h2>Request history</h2>
          <div className="request-actions">
            {(["csv", "json"] as const).map((format) => <a className="request-button secondary" key={format}
              aria-label={`Export filtered requests as ${format.toUpperCase()}`}
              href={url(`/routing/requests/export?format=${format}&${exportQuery}`)} download>{format.toUpperCase()}</a>)}
            <button className="request-button secondary" type="button" onClick={() => setRefresh((value) => value + 1)}>Refresh</button>
          </div>
        </div>
        <div className="request-filters">
          <Filter title="Task" value={filters.task} options={tasks} change={(value) => changeFilter("task", value)} />
          <Filter title="Difficulty" value={filters.complexity} options={levels} change={(value) => changeFilter("complexity", value)} />
          <Filter title="Status" value={filters.status} options={statuses} change={(value) => changeFilter("status", value)} />
          <label className="request-field">Served model
            <input value={filters.served_model_id} maxLength={200} placeholder="e.g. mock:fast"
              onChange={(event) => changeFilter("served_model_id", event.target.value)} />
          </label>
        </div>
        {error && <p className="request-error" role="alert">{error}</p>}
        {loading ? <p className="request-empty" role="status">Loading requests…</p> : page?.items.length ? (
          <>
            <div className="request-table-wrap">
              <table className="request-table">
                <thead><tr><th scope="col">Request</th><th scope="col">Task</th><th scope="col">Difficulty</th>
                  <th scope="col">Served model</th><th scope="col">Status</th><th scope="col">Feedback</th></tr></thead>
                <tbody>{page.items.map((row) => <tr key={row.id}>
                  <td><a href={`#requests/${row.id}`} className="request-link" aria-label={`View request ${row.id}`}>
                    {row.id.slice(0, 8)} <span aria-hidden="true">↗</span></a><small>{stamp(row.created_at)}</small></td>
                  <td>{label(row.task)}</td><td>{label(row.complexity)}</td>
                  <td>{row.served_model_id ?? "—"}</td><td><Status value={row.status} /></td>
                  <td>{row.feedback === "positive" ? "Helpful" : row.feedback === "negative" ? "Unhelpful" : "—"}</td>
                </tr>)}</tbody>
              </table>
            </div>
            <footer className="request-pagination">
              <span>Page {cursors.length + 1}</span>
              <div>
                <button className="request-button secondary" type="button" disabled={!before}
                  onClick={() => setCursors((current) => current.slice(0, -1))}>Previous</button>
                <button className="request-button secondary" type="button" disabled={!page.next_cursor}
                  onClick={() => { if (page.next_cursor) setCursors([...cursors, page.next_cursor]); }}>Next</button>
              </div>
            </footer>
          </>
        ) : !error && <div className="request-empty">
          <h3>{filtered ? "No matching requests" : "No requests yet"}</h3>
          <p>{filtered ? "Change the filters to see other requests." : "Run a prompt in the Playground to see its route and execution here."}</p>
          {filtered && <button type="button" className="request-button secondary"
            onClick={() => { setFilters({ task: "", complexity: "", status: "", served_model_id: "" }); setCursors([]); }}>Clear filters</button>}
        </div>}
      </section>
    </>
  );
}
