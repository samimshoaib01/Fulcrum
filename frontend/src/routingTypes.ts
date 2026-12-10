export const preferences = ["balanced", "cost", "speed", "quality"] as const;
export type Preference = typeof preferences[number];
export const tasks = ["coding", "system_design", "data_analysis", "math", "summarization", "translation", "writing", "factual", "general"];
export const levels = ["easy", "medium", "hard"];
export const statuses = ["completed", "failed", "pending", "no_eligible_models", "needs_clarification"];

export type Rating = "positive" | "negative" | null;
type Reason = { code: string; message: string; rule_ids?: string[] };
export type Evidence = { value: number | null; source: string; sample_count: number; evaluation?: string | null };
export type Score = {
  total: number; affordability: number; speed: number; quality: number;
  expected_quality: Evidence; p95_latency_ms: Evidence; preference_boost?: number;
  quality_belief?: { feedback: { positive: number; negative: number } } | null;
};
export type Candidate = {
  model_id: string; provider: string; provider_model: string;
  expected_cost_usd: string; reserved_cost_usd: string;
  status: "selected" | "fallback" | "rejected"; rank: number | null;
  reasons: Reason[]; scores: Record<string, Score>; expected_output_tokens?: number | null;
  output_tokens_source?: string;
};
export type Plan = {
  analysis: {
    task_type: string; complexity: number; complexity_level: string; uncertainty: number;
    reasons: string[]; plausible_complexity_levels: string[];
  };
  input_tokens_source: string;
  decision: {
    status: string; selected_model_id: string | null; fallback_model_ids: string[];
    reasons: Reason[]; preference: Preference; weights: { cost: number; speed: number; quality: number };
    candidates: Candidate[]; ranking_level: string | null; considered_levels: string[];
    required_capabilities: string[]; input_tokens: number; max_output_tokens: number;
    effective_max_cost_usd?: string | null; min_quality?: number | null;
    rule_trace?: { rule_id: string; status: string; message: string }[];
    exploration?: { reason: string; baseline_model_id: string; chosen_model_id: string;
      draws?: { model_id: string; sampled_quality: number; sampled_score: number }[] } | null;
    normalization?: { cost_pivot_usd: string; latency_pivots_ms: Record<string, number> } | null;
  };
};
type Issue = { kind: string; message: string };
export type Attempt = {
  model_id: string; provider: string; status: "completed" | "failed" | "skipped";
  elapsed_ms: number; attempt_number?: number; backoff_seconds?: number;
  usage?: { input_tokens: number | null; output_tokens: number | null } | null;
  estimated_cost_usd?: string | number | null; error?: Issue | null;
  budget_limits?: { period: string; remaining_usd: string | number; resets_at: string }[];
};
export type Execution = {
  status: string; served_model_id: string | null; attempts: Attempt[];
  result?: { text: string } | null; error?: Issue | null;
  estimated_total_cost_usd?: string | number | null;
};
export type Generation = {
  request_id: string; history_saved: boolean; routing: Plan; execution: Execution;
};
export type RequestSummary = {
  id: string; created_at: string; status: string; task: string; complexity: string;
  served_model_id: string | null; feedback: Rating;
};
export type History = RequestSummary & { routing: Partial<Plan>; attempts: Attempt[]; error: Issue | null };
export type HistoryPage = { items: RequestSummary[]; next_cursor: string | null };

const currency = new Intl.NumberFormat("en-US", { style: "currency", currency: "USD", maximumSignificantDigits: 4 });
const percentage = new Intl.NumberFormat(undefined, { style: "percent", maximumFractionDigits: 0 });
const integer = new Intl.NumberFormat();

export const label = (value: string) => value.replaceAll("_", " ").replace(/^./, (letter) => letter.toUpperCase());
export const money = (value: string | number | null | undefined) => value == null ? "—" : currency.format(Number(value));
export const pct = (value: number) => percentage.format(value);
export const count = (value: number) => integer.format(value);
export const stamp = (value: string) => new Date(value).toLocaleString(undefined, { dateStyle: "medium", timeStyle: "short" });

export function evidenceLabel(evidence: Evidence) {
  const source = evidence.evaluation ? "Evaluation estimate" : label(evidence.source);
  return [source, evidence.evaluation, evidence.sample_count ? `${evidence.sample_count} samples` : null]
    .filter(Boolean).join(" · ");
}
