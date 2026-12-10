export type Arm = {
  id: string;
  label: string;
  allocation: number;
  preference: string | null;
  fixed_model_id: string | null;
};

export type Experiment = {
  id: string;
  name: string;
  arms: Arm[];
  grading_sample_percent: number;
  strategy_version: string;
  stopped_at: string | null;
};

export type ArmResult = {
  arm_id: string;
  assigned_requests: number;
  assigned_subjects: number;
  pending_requests: number;
  completed_requests: number;
  failure_rate: number | null;
  priced_requests: number;
  known_cost_usd: string;
  cost_per_1000_usd: string | null;
  p95_latency_ms: number | null;
  sampled_requests: number;
  graded_requests: number;
  passed_requests: number;
  quality: number | null;
  quality_interval_95: [number, number] | null;
  positive_feedback: number;
  negative_feedback: number;
  frontier: "efficient" | "dominated" | "unavailable" | "latency_excluded";
  dominated_by: string[];
  incremental_cost_per_quality_point_usd: string | null;
  quality_delta_vs_control_pp: number | null;
  cost_delta_vs_control_per_1000_usd: string | null;
};

export type ExperimentReport = { experiment: Experiment; arms: ArmResult[]; frontier_arm_ids: string[] };

const money = new Intl.NumberFormat("en-US", {
  style: "currency", currency: "USD", maximumSignificantDigits: 4, minimumFractionDigits: 2,
});
const number = new Intl.NumberFormat();
const percentage = new Intl.NumberFormat(undefined, { style: "percent", maximumFractionDigits: 1 });

export const usd = (value: string | number | null) => value === null ? "—" : money.format(Number(value));
export const percent = (value: number | null) => value === null ? "—" : percentage.format(value);
export const count = (value: number) => number.format(value);
