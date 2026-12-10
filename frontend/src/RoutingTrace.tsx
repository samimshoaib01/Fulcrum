import { useState } from "react";
import { count, evidenceLabel, label, money, pct, stamp, type Attempt, type Candidate, type Execution, type Plan, type Score } from "./routingTypes";

export function Status({ value }: { value: string }) {
  return <span className={`request-status status-${value}`}>{label(value)}</span>;
}

function ScoreBar({ name, value }: { name: string; value: number }) {
  return <div className="score-bar"><span>{name}</span><meter aria-label={name} min="0" max="1" value={value} /><b>{pct(value)}</b></div>;
}

function CandidateRow({ candidate, score, served, weights }: {
  candidate: Candidate; score?: Score; served?: string | null; weights: Plan["decision"]["weights"];
}) {
  const feedback = score?.quality_belief?.feedback;
  const hasFeedback = feedback && feedback.positive + feedback.negative > 0;
  const qualityLabel = score?.expected_quality.source === "unknown"
    ? (hasFeedback ? "Learned quality" : "Quality prior")
    : "Quality";

  return (
    <article className={`candidate-row ${candidate.status === "selected" ? "candidate-selected" : ""}`}>
      <header>
        <div><h4>{candidate.model_id}</h4><p>{candidate.provider_model}</p></div>
        <div className="candidate-outcome">
          <span>{candidate.status === "selected" ? "First choice" : `Fallback ${(candidate.rank ?? 2) - 1}`}</span>
          {served === candidate.model_id && <Status value="served" />}
        </div>
      </header>
      {score && <>
        <div className="candidate-grid">
          <div className="candidate-bars">
            <ScoreBar name="Affordability" value={score.affordability} />
            <ScoreBar name="Speed" value={score.speed} />
            <ScoreBar name={qualityLabel} value={score.quality} />
          </div>
          <dl className="candidate-metrics">
            <div><dt>Weighted score</dt><dd>{score.total.toFixed(3)}</dd></div>
            <div><dt>Est. cost</dt><dd>{money(candidate.expected_cost_usd)}</dd></div>
            <div><dt>p95 latency</dt><dd>{score.p95_latency_ms.value == null ? "—" : `${count(score.p95_latency_ms.value)} ms`}</dd></div>
          </dl>
        </div>
        <details className="trace-disclosure">
          <summary>Score inputs and reasoning</summary>
          <dl className="trace-definitions">
            <div><dt>Weighted contributions</dt><dd>
              Cost {(weights.cost * score.affordability).toFixed(3)} · Speed {(weights.speed * score.speed).toFixed(3)} · Quality {(weights.quality * score.quality).toFixed(3)}
              {score.preference_boost ? ` · Rule boost ${score.preference_boost.toFixed(3)}` : ""}
            </dd></div>
            <div><dt>Latency source</dt><dd>{label(score.p95_latency_ms.source)}{score.p95_latency_ms.sample_count > 0 && ` · ${score.p95_latency_ms.sample_count} samples`}</dd></div>
            <div><dt>Quality source</dt><dd>{evidenceLabel(score.expected_quality)}
              {hasFeedback && ` · ${feedback.positive} positive, ${feedback.negative} negative ratings`}</dd></div>
            <div><dt>Output estimate</dt><dd>{candidate.expected_output_tokens == null ? "—" : `${count(candidate.expected_output_tokens)} tokens · ${candidate.output_tokens_source ?? "estimate"}`}</dd></div>
            <div><dt>Reserved cost</dt><dd>{money(candidate.reserved_cost_usd)}</dd></div>
          </dl>
          <ul className="trace-reasons">{candidate.reasons.map((reason, index) => <li key={index}>{reason.message}</li>)}</ul>
        </details>
      </>}
    </article>
  );
}

function CandidateScores({ plan, served }: { plan: Plan; served?: string | null }) {
  const { decision } = plan;
  const initialLevel = decision.ranking_level || plan.analysis.complexity_level;
  const [selectedLevel, setSelectedLevel] = useState(initialLevel);
  const level = decision.considered_levels.includes(selectedLevel) ? selectedLevel : initialLevel;
  const eligible = decision.candidates.filter((candidate) => candidate.status !== "rejected")
    .sort((first, second) => (first.rank ?? Infinity) - (second.rank ?? Infinity));
  const rejected = decision.candidates.filter((candidate) => candidate.status === "rejected");
  const normalization = decision.normalization;

  return (
    <section className="trace-panel">
      <div className="trace-panel-header">
        <div><h3>Candidate scores</h3><p>{eligible.length} eligible · {rejected.length} rejected</p></div>
        {decision.considered_levels.length > 1 && <label className="request-field">Score at difficulty
          <select value={level} onChange={(event) => setSelectedLevel(event.target.value)}>
            {decision.considered_levels.map((item) => <option key={item} value={item}>{label(item)}</option>)}
          </select>
        </label>}
      </div>
      {eligible.length > 0 && <div className="candidate-weight-line">
        <span>Weights</span><b>Cost {pct(decision.weights.cost)}</b><b>Speed {pct(decision.weights.speed)}</b>
        <b>Quality {pct(decision.weights.quality)}</b>
        {decision.ranking_level && <span>Ranked at {decision.ranking_level} difficulty</span>}
      </div>}
      {normalization && <p className="trace-context">Normalization medians · {money(normalization.cost_pivot_usd)} positive cost
        {normalization.latency_pivots_ms[level] != null && ` · ${count(normalization.latency_pivots_ms[level])} ms p95 latency`}</p>}
      {eligible.map((candidate) => <CandidateRow key={candidate.model_id} candidate={candidate}
        score={candidate.scores[level]} weights={decision.weights} served={served} />)}
      {rejected.length > 0 && <details className="trace-disclosure rejected-models" open={eligible.length === 0 || undefined}>
        <summary>Rejected models ({rejected.length})</summary>
        <div className="rejected-list">
          {rejected.map((candidate) => <div key={candidate.model_id}>
            <h4>{candidate.model_id}</h4>
            <ul className="trace-reasons">{candidate.reasons.map((reason, index) => <li key={index}>{reason.message}</li>)}</ul>
          </div>)}
        </div>
      </details>}
    </section>
  );
}

function AttemptTimeline({ attempts }: { attempts: Attempt[] }) {
  const longest = Math.max(1, ...attempts.map((attempt) => attempt.elapsed_ms));
  return (
    <ol className="attempt-timeline">
      {attempts.map((attempt, index) => {
        const previous = attempts[index - 1];
        const phase = index === 0 ? "Initial attempt" : previous.model_id !== attempt.model_id
          ? "Fallback" : (attempt.attempt_number ?? 1) > 1 ? "Retry" : "Next attempt";
        const duration = attempt.elapsed_ms === 0 && attempt.status !== "skipped" ? "<1 ms" : `${count(attempt.elapsed_ms)} ms`;
        return <li key={index}>
          <div className="attempt-node" aria-hidden="true">{index + 1}</div>
          <div className="attempt-body">
            <div className="attempt-heading"><div><p>{phase}</p><h4>{attempt.model_id}</h4></div><Status value={attempt.status} /></div>
            {attempt.error && <p className="attempt-error">{attempt.error.message}</p>}
            {(attempt.budget_limits ?? []).map((limit) => <p key={limit.period}>{label(limit.period)} budget · {money(limit.remaining_usd)} left · resets {stamp(limit.resets_at)}</p>)}
            <div className="attempt-meta">
              <span>{attempt.status === "skipped" ? "No provider call" : duration}</span>
              {attempt.backoff_seconds ? <span>{attempt.backoff_seconds.toFixed(2)} s backoff</span> : null}
              {attempt.usage && <span>{attempt.usage.input_tokens ?? "—"} in / {attempt.usage.output_tokens ?? "—"} out tokens</span>}
              {attempt.status !== "skipped" && <span>{attempt.estimated_cost_usd == null ? "Cost unavailable" : money(attempt.estimated_cost_usd)}</span>}
            </div>
            {attempt.status !== "skipped" && <div className="attempt-duration" aria-hidden="true"><span
              style={{ width: `${Math.max(1, 100 * attempt.elapsed_ms / longest)}%` }} /></div>}
          </div>
        </li>;
      })}
    </ol>
  );
}

function ExecutionTimeline({ execution }: { execution: Execution }) {
  return <section className="trace-panel">
    <div className="trace-panel-header"><div><h3>Fallback timeline</h3><p>Provider calls in execution order</p></div></div>
    {execution.attempts.length > 0 ? <AttemptTimeline attempts={execution.attempts} /> : <p>No provider calls were recorded.</p>}
  </section>;
}

export function RoutingTrace({ plan, execution }: { plan?: Plan; execution?: Execution }) {
  if (!plan) return <div className="trace-stack">
    <p className="request-empty">This record has no saved routing decision.</p>
    {execution && <ExecutionTimeline execution={execution} />}
  </div>;
  const { analysis, decision } = plan;
  const selected = decision.candidates.find((candidate) => candidate.model_id === decision.selected_model_id);
  const actual = execution?.served_model_id;
  const summary = decision.reasons[0]?.message ?? selected?.reasons[0]?.message;
  const cost = execution?.estimated_total_cost_usd;
  const attemptCosts = (execution?.attempts ?? []).filter((attempt) => attempt.status !== "skipped");
  const completeCost = attemptCosts.length > 0 && attemptCosts.every((attempt) => attempt.estimated_cost_usd != null)
    ? attemptCosts.reduce((total, attempt) => total + Number(attempt.estimated_cost_usd), 0)
    : null;
  const totalCost = cost ?? completeCost;

  return (
    <div className="trace-stack">
      <section className="trace-panel route-summary">
        <div className="trace-panel-header">
          <div>
            <p className="route-model-label">{actual ? "Served by" : execution ? "First choice" : "Recommended model"}</p>
            <h3>{actual ?? decision.selected_model_id ?? "No model selected"}</h3>
            {actual && actual !== decision.selected_model_id && <p>First choice {decision.selected_model_id ?? "—"} · fallback served this request</p>}
          </div>
          <Status value={execution?.status ?? decision.status} />
        </div>
        {summary && <p className="route-summary-reason">{summary}</p>}
        {execution?.error && <p className="attempt-error">{execution.error.message}</p>}
        <dl className="route-facts">
          <div><dt>Preference</dt><dd>{label(decision.preference)}</dd></div>
          <div><dt>Task</dt><dd>{label(analysis.task_type)}</dd></div>
          <div><dt>Difficulty</dt><dd>{label(analysis.complexity_level)}</dd></div>
          {execution && <div><dt>Generation cost</dt><dd>{money(totalCost)}</dd></div>}
        </dl>
        {!execution && decision.fallback_model_ids.length > 0 && <p className="trace-context">Fallback order · {decision.fallback_model_ids.join(" → ")}</p>}
      </section>
      {execution && <ExecutionTimeline execution={execution} />}
      <section className="trace-panel">
        <div className="trace-panel-header"><h3>How Fulcrum routed the request</h3></div>
        <dl className="trace-definitions">
          <div><dt>Complexity score</dt><dd>{analysis.complexity.toFixed(2)} / 1</dd></div>
          <div><dt>Uncertainty</dt><dd>{pct(analysis.uncertainty)}</dd></div>
          <div><dt>Plausible levels</dt><dd>{decision.considered_levels.map(label).join(", ") || "—"}</dd></div>
          <div><dt>Token budget</dt><dd>{count(decision.input_tokens)} input ({plan.input_tokens_source}) · {count(decision.max_output_tokens)} maximum output</dd></div>
          {decision.effective_max_cost_usd != null && <div><dt>Cost cap</dt><dd>{money(decision.effective_max_cost_usd)}</dd></div>}
          {decision.min_quality != null && <div><dt>Minimum quality</dt><dd>{pct(decision.min_quality)}</dd></div>}
          {decision.required_capabilities.length > 0 && <div><dt>Required capabilities</dt><dd>{decision.required_capabilities.map(label).join(", ")}</dd></div>}
        </dl>
        {analysis.reasons.length > 0 && <details className="trace-disclosure"><summary>Prompt analysis signals</summary>
          <ul className="trace-reasons">{analysis.reasons.map((reason, index) => <li key={index}>{reason}</li>)}</ul>
        </details>}
        {decision.reasons.length > 0 && <ul className="trace-reasons">
          {decision.reasons.map((reason, index) => <li key={index}>{reason.message}</li>)}
        </ul>}
        {(decision.rule_trace?.length ?? 0) > 0 && <details className="trace-disclosure" open><summary>Rule effects</summary>
          <ul className="trace-reasons">{decision.rule_trace?.map((rule) => <li key={rule.rule_id}>
            <strong>{rule.rule_id}</strong> · {label(rule.status)} · {rule.message}
          </li>)}</ul>
        </details>}
        {decision.exploration && decision.exploration.reason === "sampled" && <details className="trace-disclosure" open><summary>Exploration decision</summary>
          <p>{decision.exploration.baseline_model_id} was the baseline. The sample selected {decision.exploration.chosen_model_id}.</p>
          <ul className="trace-reasons">{decision.exploration.draws?.map((draw) => <li key={draw.model_id}>
            {draw.model_id} · sampled quality {pct(draw.sampled_quality)} · score {draw.sampled_score.toFixed(3)}
          </li>)}</ul>
        </details>}
      </section>
      <CandidateScores key={`${decision.preference}:${decision.ranking_level}`} plan={plan} served={actual} />
    </div>
  );
}
