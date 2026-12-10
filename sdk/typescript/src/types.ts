export type Preference = "balanced" | "cost" | "speed" | "quality";
export type Complexity = "easy" | "medium" | "hard";
export type UnservedStatus = "no_eligible_models" | "needs_clarification";

export interface RoutingOptions {
  preference?: Preference;
  max_output_tokens?: number;
  expected_output_tokens?: number;
  input_tokens?: number;
  max_cost_usd?: string;
  min_quality?: number;
  required_capabilities?: string[];
  attachments?: ("image" | "audio" | "file")[];
  rule_set_id?: string;
}

export interface GenerationOptions extends RoutingOptions {
  billing_profile_id?: string;
  experiment_id?: string;
  experiment_subject_id?: string;
}

export interface Reason {
  code: string;
  message: string;
  rule_ids: string[];
}

export interface Candidate {
  model_id: string;
  provider: string;
  provider_model: string;
  status: "selected" | "fallback" | "rejected";
  reasons: Reason[];
  rank: number | null;
  expected_cost_usd: string;
  reserved_cost_usd: string;
  scores: Partial<Record<Complexity, Record<string, unknown>>>;
}

export interface Preview {
  analysis: {
    task_type: string;
    complexity: number;
    complexity_level: Complexity;
    uncertainty: number;
    required_capabilities: string[];
    reasons: string[];
    needs_clarification: boolean;
  };
  decision: {
    status: "selected" | UnservedStatus;
    selected_model_id: string | null;
    fallback_model_ids: string[];
    preference: Preference;
    reasons: Reason[];
    candidates: Candidate[];
    rule_trace: Record<string, unknown>[];
    considered_levels: Complexity[];
    ranking_level: Complexity | null;
    input_tokens: number;
    max_output_tokens: number;
  };
  input_tokens_source: "estimate" | "provided";
  measurements_available: boolean;
  rule_set_id: string | null;
}

export interface TokenUsage {
  input_tokens: number | null;
  output_tokens: number | null;
  total_tokens: number | null;
}

export interface ExecutionError {
  kind: string;
  message: string;
  retryable: boolean;
  retry_after_seconds: number | null;
  upstream_status: number | null;
}

export interface Attempt {
  model_id: string;
  provider: string;
  status: "completed" | "failed" | "skipped";
  attempt_number: number;
  elapsed_ms: number;
  usage: TokenUsage | null;
  estimated_cost_usd: string | null;
  error: ExecutionError | null;
}

export interface Generation {
  request_id: string;
  history_saved: boolean;
  routing: Preview;
  execution: {
    status: "completed" | "failed" | UnservedStatus;
    served_model_id: string | null;
    result: { text: string; finish_reason: string; usage: TokenUsage | null } | null;
    attempts: Attempt[];
    error: ExecutionError | null;
    estimated_total_cost_usd: string | null;
  };
  billing_profile_id: string | null;
  experiment: Record<string, unknown> | null;
}

export interface Health {
  status: "ok" | "unavailable";
  database: "ok" | "unavailable";
}

export interface Model {
  id: string;
  object: "model";
  created: number;
  owned_by: string;
}

export interface ProviderHealth {
  provider: string;
  circuit: "open" | "closed" | "half_open";
  successful_attempts: number;
  failed_attempts: number;
  consecutive_failures: number;
  last_error: string | null;
  retry_after_seconds: number | null;
  probe_in_flight: boolean;
}

export interface ChatMessage {
  role: "developer" | "system" | "user" | "assistant";
  content: string | { type: "text"; text: string }[];
}

export interface ChatOptions {
  model?: string;
  max_completion_tokens?: number;
  temperature?: number;
  top_p?: number;
}

export interface ChatUsage {
  prompt_tokens: number;
  completion_tokens: number;
  total_tokens: number;
}

export interface ChatCompletion {
  id: string;
  object: "chat.completion";
  model: string;
  created: number;
  choices: { index: number; message: ChatMessage; finish_reason: "stop" | "length" }[];
  usage?: ChatUsage;
}

export interface ChatChunk {
  id: string;
  object: "chat.completion.chunk";
  model: string;
  created: number;
  choices: {
    index: number;
    delta: { role?: "assistant"; content?: string };
    finish_reason: "stop" | "length" | null;
  }[];
  usage?: ChatUsage | null;
}

export type Diagnostic =
  | { name: "health"; ok: true; data: Health }
  | { name: "models"; ok: true; data: Model[] }
  | { name: "providers"; ok: true; data: ProviderHealth[] }
  | { name: "health" | "models" | "providers"; ok: false; error: string; status_code: number | null };
