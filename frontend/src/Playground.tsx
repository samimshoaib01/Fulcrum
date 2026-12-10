import { useRef, useState } from "react";
import { useWorkspaceApi } from "./workspaceApi";
import { RoutingTrace } from "./RoutingTrace";
import { label, money, preferences, type Generation, type Plan, type Preference } from "./routingTypes";

const examples = {
  "Factual question": "What is the capital of France?",
  "Code review": "Review this Python function for edge cases and suggest a fix with tests:\n\ndef average(values):\n    return sum(values) / len(values)",
  "System design": "Design a multi-tenant event ingestion pipeline that supports 100,000 events per second. Explain backpressure, retries, and storage trade-offs.",
};

function isGeneration(value: unknown): value is Generation {
  return typeof value === "object" && value !== null && "request_id" in value && "routing" in value && "execution" in value;
}

export function Playground({ initialRuleSetId = "" }: { initialRuleSetId?: string }) {
  const { request } = useWorkspaceApi();
  const [prompt, setPrompt] = useState("");
  const [preference, setPreference] = useState<Preference>("balanced");
  const [maxTokens, setMaxTokens] = useState("512");
  const [budget, setBudget] = useState("");
  const [quality, setQuality] = useState("");
  const [rules, setRules] = useState(initialRuleSetId);
  const [billing, setBilling] = useState(() => window.localStorage.getItem("fulcrum.billing-profile") ?? "");
  const [plans, setPlans] = useState<Plan[]>([]);
  const [run, setRun] = useState<Generation | null>(null);
  const [resultView, setResultView] = useState<"comparison" | "execution">("comparison");
  const [working, setWorking] = useState<"compare" | "generate" | null>(null);
  const [error, setError] = useState("");
  const form = useRef<HTMLFormElement>(null);
  const activePlan = plans.find((plan) => plan.decision.preference === preference);

  function edit(update: (value: string) => void, value: string) {
    update(value);
    setPlans([]);
    setRun(null);
    setError("");
  }

  async function submit(action: "compare" | "generate") {
    if (!prompt.trim() || working || !form.current?.reportValidity()) return;
    setError("");
    setWorking(action);
    const payload = {
      prompt, preference, max_output_tokens: Number(maxTokens),
      ...(budget ? { max_cost_usd: budget } : {}),
      ...(quality ? { min_quality: Number(quality) / 100 } : {}),
      ...(rules.trim() ? { rule_set_id: rules.trim() } : {}),
      ...(action === "generate" && billing.trim() ? { billing_profile_id: billing.trim() } : {}),
    };
    const options = { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(payload) };
    try {
      if (action === "compare") {
        setPlans(await request<Plan[]>("/routing/compare", options));
        setResultView("comparison");
      } else {
        setRun(await request<Generation>("/routing/generate", options, isGeneration));
        setResultView("execution");
      }
    } catch (problem) {
      setError(problem instanceof Error ? problem.message : "The routing request failed.");
    } finally {
      setWorking(null);
    }
  }

  return (
    <>
      <header className="page-heading"><div><h1>Playground</h1>
        <p>Preview the same prompt across all four routing modes or run it with your selected preference.</p></div></header>
      <section className="trace-panel playground-panel" aria-label="Prompt settings">
        <form ref={form} onSubmit={(event) => { event.preventDefault(); void submit("compare"); }}>
          <fieldset disabled={working !== null} className="playground-fields">
            <label className="request-field prompt-field">Prompt
              <textarea rows={6} required value={prompt} placeholder="Enter a prompt to see how Fulcrum would route it…"
                onChange={(event) => edit(setPrompt, event.target.value)} />
            </label>
            <div className="playground-examples">
              {Object.entries(examples).map(([name, sample]) => <button type="button" key={name}
                className="request-chip" onClick={() => edit(setPrompt, sample)}>{name}</button>)}
            </div>
            <fieldset className="playground-preferences">
              <legend>Routing preference</legend>
              <div className="preference-options">{preferences.map((mode) => <label key={mode}>
                <input type="radio" name="routing-preference" value={mode} checked={preference === mode}
                  onChange={() => setPreference(mode)} /><span>{label(mode)}</span>
              </label>)}</div>
            </fieldset>
            <details className="trace-disclosure playground-options">
              <summary>Limits and saved settings</summary>
              <div className="request-filters">
                <label className="request-field">Max output tokens
                  <input type="number" min="1" required value={maxTokens} onChange={(event) => edit(setMaxTokens, event.target.value)} />
                </label>
                <label className="request-field">Request budget (USD)
                  <input type="number" min="0" step="any" value={budget} placeholder="No cap"
                    onChange={(event) => edit(setBudget, event.target.value)} />
                </label>
                <label className="request-field">Minimum quality (%)
                  <input type="number" min="0" max="100" step="any" value={quality} placeholder="Any"
                    onChange={(event) => edit(setQuality, event.target.value)} />
                </label>
                <label className="request-field">Rule set ID
                  <input value={rules} placeholder="Optional" onChange={(event) => edit(setRules, event.target.value)} />
                </label>
                <label className="request-field">Billing profile ID
                  <input value={billing} placeholder="Optional · generation only" onChange={(event) => setBilling(event.target.value)} />
                </label>
              </div>
            </details>
            <div className="request-actions playground-actions">
              <button type="submit" className="request-button primary" disabled={!prompt.trim()}>Compare routes</button>
              <button type="button" className="request-button secondary" disabled={!prompt.trim()}
                onClick={() => void submit("generate")}>Generate response</button>
              <span className="request-note" role="status">{working === "compare" ? "Comparing routes…" : working === "generate" ? "Waiting for the provider…" : ""}</span>
            </div>
          </fieldset>
        </form>
        {error && <p className="request-error" role="alert">{error}</p>}
      </section>
      {plans.length > 0 && run && <div className="request-actions playground-view" aria-label="Result views">
        <button type="button" className="request-button secondary" aria-pressed={resultView === "comparison"}
          onClick={() => setResultView("comparison")}>Route comparison</button>
        <button type="button" className="request-button secondary" aria-pressed={resultView === "execution"}
          onClick={() => setResultView("execution")}>Executed route</button>
      </div>}
      {resultView === "comparison" && activePlan && <>
        <section className="trace-panel comparison-panel">
          <div className="trace-panel-header"><div><h2>Routing comparison</h2><p>Preview uses the configured adapters and current scoring data. Execution can retry, fall back, or explore.</p></div></div>
          <div className="comparison-grid">
            {preferences.map((mode) => {
              const plan = plans.find((item) => item.decision.preference === mode);
              const chosen = plan?.decision.candidates.find((item) => item.model_id === plan.decision.selected_model_id);
              return <button key={mode} type="button" className="comparison-choice" aria-pressed={mode === preference}
                onClick={() => setPreference(mode)}>
                <span>{label(mode)}</span><strong>{chosen?.model_id ?? label(plan?.decision.status ?? "Unavailable")}</strong>
                {chosen && <small>{money(chosen.expected_cost_usd)} est. · {plan?.decision.fallback_model_ids.length ?? 0} fallbacks</small>}
              </button>;
            })}
          </div>
        </section>
        <RoutingTrace key={preference} plan={activePlan} />
      </>}
      {resultView === "execution" && run && <>
        <section className="trace-panel response-panel">
          <div className="trace-panel-header">
            <h2>{run.execution.result ? "Response" : "Generation outcome"}</h2>
            {run.history_saved && <a className="request-link" href={`#requests/${run.request_id}`}>View saved request ↗</a>}
          </div>
          {run.execution.result ? <pre>{run.execution.result.text}</pre> :
            <p>{run.execution.error?.message ?? label(run.execution.status)}</p>}
          {!run.history_saved && <p className="request-error">The provider outcome is available here. The request could not be finalized in history.</p>}
        </section>
        <RoutingTrace key={run.request_id} plan={run.routing} execution={run.execution} />
      </>}
    </>
  );
}
