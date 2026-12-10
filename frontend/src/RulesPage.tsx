import { useEffect, useRef, useState, type FormEvent } from "react";
import { useWorkspaceApi } from "./workspaceApi";
import { ExportButtons } from "./exports";
import type { Catalog } from "./ModelsPage";
import { RoutingTrace } from "./RoutingTrace";
import { label, levels, preferences, tasks, type Plan, type Preference } from "./routingTypes";

type Action = { type: "prefer_model"; model_id: string; boost: number }
  | { type: "force_model" | "exclude_model"; model_id: string }
  | { type: "max_cost"; max_cost_usd: string };
type Rule = { id: string; when: { task_type: string | null; complexity: string | null }; action: Action };
type RuleSet = { id: string; rules: Rule[] };
type Preview = { baseline: Plan; draft: Plan };
const actions: Record<Action["type"], string> = {
  prefer_model: "Prefer a model", force_model: "Force a model", exclude_model: "Exclude a model", max_cost: "Cap request cost",
};

function actionDraft(type: Action["type"], model: string): Action {
  if (type === "max_cost") return { type, max_cost_usd: "0.001" };
  if (type === "prefer_model") return { type, model_id: model, boost: 0.1 };
  return { type, model_id: model };
}

function RuleEditor({ rule, index, length, models, change, move, remove }: {
  rule: Rule; index: number; length: number; models: string[];
  change: (rule: Rule) => void; move: (to: number) => void; remove: () => void;
}) {
  const { when, action } = rule;
  const model = "model_id" in action ? action.model_id : "";
  return <fieldset className="rule-card">
    <legend>Rule {index + 1}</legend>
    <div className="rule-fields">
      <label className="request-field">Task <select value={when.task_type ?? ""}
        onChange={(event) => change({ ...rule, when: { ...when, task_type: event.target.value || null } })}>
        <option value="">Any task</option>{tasks.map((item) => <option key={item} value={item}>{label(item)}</option>)}</select></label>
      <label className="request-field">Difficulty <select value={when.complexity ?? ""}
        onChange={(event) => change({ ...rule, when: { ...when, complexity: event.target.value || null } })}>
        <option value="">Any difficulty</option>{levels.map((item) => <option key={item} value={item}>{label(item)}</option>)}</select></label>
      <label className="request-field">Action <select value={action.type} onChange={(event) => change({
        ...rule, action: actionDraft(event.target.value as Action["type"], model || models[0] || ""),
      })}>{Object.entries(actions).map(([value, title]) => <option key={value} value={value}>{title}</option>)}</select></label>
      {action.type === "max_cost" ?
        <label className="request-field">Maximum cost (USD)
          <input required type="number" min="0" step="any" value={action.max_cost_usd}
            onChange={(event) => change({ ...rule, action: { ...action, max_cost_usd: event.target.value } })} />
        </label> :
        <label className="request-field">Model
          <select required value={model} onChange={(event) => change({ ...rule, action: { ...action, model_id: event.target.value } })}>
            <option value="">Select a model</option>
            {model && !models.includes(model) && <option value={model}>{model} (catalog entry missing)</option>}
            {models.map((item) => <option key={item}>{item}</option>)}
          </select>
        </label>}
      {action.type === "prefer_model" && <label className="request-field">Score boost
        <input required type="number" min="0.001" max="1" step="any" value={Number.isNaN(action.boost) ? "" : action.boost}
          onChange={(event) => change({ ...rule, action: { ...action, boost: event.target.valueAsNumber } })} />
      </label>}
    </div>
    <div className="request-actions">
      <button className="request-button secondary" type="button" disabled={index === 0} onClick={() => move(index - 1)} aria-label={`Move rule ${index + 1} up`}>↑</button>
      <button className="request-button secondary" type="button" disabled={index === length - 1} onClick={() => move(index + 1)} aria-label={`Move rule ${index + 1} down`}>↓</button>
      <button className="request-button secondary" type="button" onClick={remove} aria-label={`Remove rule ${index + 1}`}>Remove</button>
    </div>
  </fieldset>;
}

export function RulesPage() {
  const { request, workspace } = useWorkspaceApi();
  const canManage = workspace.role === "owner" || workspace.role === "admin";
  const [saved, setSaved] = useState<RuleSet[]>([]);
  const [models, setModels] = useState<string[]>([]);
  const [selected, setSelected] = useState("");
  const [rules, setRules] = useState<Rule[]>([]);
  const [prompt, setPrompt] = useState("");
  const [preference, setPreference] = useState<Preference>("balanced");
  const [preview, setPreview] = useState<Preview | null>(null);
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const [working, setWorking] = useState(false);
  const form = useRef<HTMLFormElement>(null);
  const counter = useRef(0);

  useEffect(() => {
    const controller = new AbortController();
    const options = { signal: controller.signal };
    void Promise.all([request<RuleSet[]>("/routing/rule-sets", options), request<Catalog>("/models", options)])
      .then(([sets, catalog]) => {
        if (!controller.signal.aborted) {
          setSaved(sets);
          setModels([...catalog.models].sort((first, second) => Number(second.available) - Number(first.available)).map((model) => model.id));
        }
      }).catch((problem: Error) => { if (!controller.signal.aborted) setError(problem.message); });
    return () => controller.abort();
  }, []);

  function edit(next: Rule[]) {
    setRules(next);
    setPreview(null);
    setMessage("");
  }

  function open(id: string) {
    setSelected(id);
    setError("");
    edit(saved.find((item) => item.id === id)?.rules ?? []);
  }

  async function save(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    setWorking(true);
    setError("");
    setMessage("");
    try {
      const result = await request<RuleSet>(selected ? `/routing/rule-sets/${selected}` : "/routing/rule-sets", {
        method: selected ? "PUT" : "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ rules }),
      });
      setSelected(result.id);
      setRules(result.rules);
      setSaved((current) => [result, ...current.filter((item) => item.id !== result.id)]);
      setMessage("Rule set saved");
    } catch (problem) {
      setError(problem instanceof Error ? problem.message : "Could not save the rule set.");
    } finally {
      setWorking(false);
    }
  }

  async function testDraft() {
    if (!form.current?.reportValidity() || !prompt.trim()) return;
    setWorking(true);
    setError("");
    try {
      setPreview(await request<Preview>("/routing/rule-sets/preview", {
        method: "POST", headers: { "content-type": "application/json" },
        body: JSON.stringify({ prompt, preference, rules }),
      }));
    } catch (problem) {
      setError(problem instanceof Error ? problem.message : "Could not test the rule set.");
    } finally {
      setWorking(false);
    }
  }

  const exportRows = rules.map((rule, index) => ({
    order: index + 1, id: rule.id, task: rule.when.task_type, difficulty: rule.when.complexity, ...rule.action,
  }));
  return <>
    <header className="page-heading"><div><h1>Rules</h1><p>Build ordered routing policies and preview their effect on a prompt.</p></div></header>
    {error && <p className="request-error" role="alert">{error}</p>}
    <section className="trace-panel">
      <div className="trace-panel-header">
        <div><h2>Rule set</h2><p>Order matters when multiple model preferences or force rules match.</p></div>
        <ExportButtons name="fulcrum-rules" rows={exportRows} data={{ rules }} />
      </div>
      <label className="request-field manage-compact">Saved rule sets
        <select value={selected} disabled={working} onChange={(event) => open(event.target.value)}>
          <option value="">New rule set</option>
          {saved.map((set) => <option key={set.id} value={set.id}>{set.id.slice(0, 8)} · {set.rules.length} rules</option>)}
        </select>
      </label>
      {selected && <div className="request-actions rules-links">
        <span className="request-id">{selected}</span><a className="request-link" href={`#playground/${selected}`}>Open in Playground ↗</a>
      </div>}
      <form ref={form} onSubmit={(event) => void save(event)}>
        <fieldset className="playground-fields" disabled={working}>
          {rules.length === 0 && <p className="manage-empty">Add a rule to customize model selection.</p>}
          {rules.map((rule, index) => <RuleEditor key={rule.id} rule={rule} index={index} length={rules.length} models={models}
            change={(next) => edit(rules.map((item) => item.id === rule.id ? next : item))}
            remove={() => edit(rules.filter((item) => item.id !== rule.id))}
            move={(to) => { const next = [...rules]; [next[index], next[to]] = [next[to], next[index]]; edit(next); }} />)}
          <div className="request-actions rules-links">
            <button className="request-button secondary" type="button" onClick={() => edit([...rules, {
              id: `rule-${Date.now().toString(36)}-${counter.current++}`, when: { task_type: null, complexity: null },
              action: actionDraft("prefer_model", models[0] ?? ""),
            }])}>Add rule</button>
            <button className="request-button primary" type="submit" disabled={!canManage}>Save rule set</button>
            <span className="request-note" role="status">{message}</span>
          </div>
        </fieldset>
      </form>
    </section>
    <section className="trace-panel manage-section">
      <div className="trace-panel-header"><h2>Test draft rules</h2></div>
      <div className="rule-test-fields">
        <label className="request-field">Test prompt<textarea rows={3} value={prompt} disabled={working} placeholder="What is the capital of France?"
          onChange={(event) => { setPrompt(event.target.value); setPreview(null); }} /></label>
        <label className="request-field">Preference<select value={preference} disabled={working}
          onChange={(event) => { setPreference(event.target.value as Preference); setPreview(null); }}>
          {preferences.map((mode) => <option key={mode} value={mode}>{label(mode)}</option>)}</select></label>
      </div>
      <button className="request-button secondary" type="button" disabled={working || !prompt.trim() || workspace.role === "viewer"}
        onClick={() => void testDraft()}>Compare with draft</button>
      {preview && <div className="rules-comparison">
        <div><small>Without rules</small><strong>{preview.baseline.decision.selected_model_id ?? label(preview.baseline.decision.status)}</strong></div>
        <div><small>With draft rules</small><strong>{preview.draft.decision.selected_model_id ?? label(preview.draft.decision.status)}</strong></div>
      </div>}
    </section>
    {preview && <div className="manage-section"><RoutingTrace plan={preview.draft} /></div>}
  </>;
}
