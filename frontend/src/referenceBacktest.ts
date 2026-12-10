import { checkReferenceConflict } from "./realPortfolioApi.ts";

export type SampleStatus = "NO_SAMPLES" | "LOW_SAMPLE" | "THRESHOLD_MET";
export type StatsGroup = "UPWARD_BIAS" | "DOWNWARD_BIAS" | "MIXED" | "ALL_SCORED";
export type BacktestHorizon = 1 | 5 | 10 | 20;
export type ReadinessStatus =
  | "REFERENCE_DIAGNOSTIC_OK"
  | "INSUFFICIENT_DATA"
  | "STALE_REFERENCE"
  | "INVALID_SERIES";
export type BacktestStatus = "REFERENCE_BACKTEST_STATS_OK" | "INVALID_SERIES";

export interface BacktestHorizonStats {
  group: StatsGroup;
  horizon: BacktestHorizon;
  sample_count: number;
  incomplete_count: number;
  mean_return: string | null;
  median_return: string | null;
  up_count: number;
  down_count: number;
  flat_count: number;
  directional_hit_rate: string | null;
  sample_status: SampleStatus;
  low_sample: boolean;
}

export interface BacktestReadiness {
  status: ReadinessStatus;
  total_stored_count: number;
  valid_observation_count: number;
  out_of_window_excluded_count: number;
  observation_span_start: string | null;
  observation_span_end: string | null;
  latest_session_date: string | null;
  calendar_lag_days: number | null;
  indicator_warmup_met: boolean;
  min_observations_met: boolean;
  indicators_computable: boolean;
  theoretical_evaluation_point_upper_bound: number;
  actual_backtest_eligible_evaluation_points: number;
  findings: string[];
  blockers: string[];
}

export interface BacktestBody {
  status: BacktestStatus;
  replay_status: string;
  successful_scored_cutoff_count: number;
  findings: string[];
  blockers: string[];
  stats: BacktestHorizonStats[];
}

export interface BacktestEvaluation {
  evaluation_date: string;
  bias_status: "UPWARD_BIAS" | "DOWNWARD_BIAS" | "MIXED";
  up_score: number;
  down_score: number;
}

export interface ReferenceBacktest {
  tracked_id: string;
  latest_allowed_date: string;
  input_truncated: boolean;
  stored_before_truncation: number;
  replay_input_rows: number;
  replay_input_start_date: string | null;
  replay_input_end_date: string | null;
  evaluation_window_start: string;
  evaluation_window_end: string;
  change_rate_unit: "FRACTION";
  min_sample_threshold: number;
  readiness: BacktestReadiness;
  backtest: BacktestBody;
  evaluations: BacktestEvaluation[] | null;
}

const DATE = /^\d{4}-\d{2}-\d{2}$/;
const HORIZONS: BacktestHorizon[] = [1, 5, 10, 20];
const GROUPS: StatsGroup[] = ["UPWARD_BIAS", "DOWNWARD_BIAS", "MIXED", "ALL_SCORED"];
const PARTIAL_GROUPS: StatsGroup[] = ["UPWARD_BIAS", "DOWNWARD_BIAS", "MIXED"];
const SAMPLE = new Set<SampleStatus>(["NO_SAMPLES", "LOW_SAMPLE", "THRESHOLD_MET"]);
const READINESS = new Set<ReadinessStatus>([
  "REFERENCE_DIAGNOSTIC_OK", "INSUFFICIENT_DATA", "STALE_REFERENCE", "INVALID_SERIES",
]);
const BACKTEST = new Set<BacktestStatus>(["REFERENCE_BACKTEST_STATS_OK", "INVALID_SERIES"]);
const CONTRADICTIONS = new Set([
  "FORWARD_RETURNS_NOT_COMPUTED",
  "FORWARD_RETURNS_DEFERRED_TO_SIG03C",
  "HISTORICAL_EVALUATION_ENGINE_PENDING",
]);
const DECIMAL = /^-?(0|[1-9]\d*)(\.\d+)?$/;

function record(v: unknown): v is Record<string, unknown> {
  return v !== null && typeof v === "object" && !Array.isArray(v);
}
function isoDate(v: unknown): v is string {
  if (typeof v !== "string" || !DATE.test(v)) return false;
  const [year, month, day] = v.split("-").map(Number);
  const dt = new Date(Date.UTC(year, month - 1, day));
  return dt.getUTCFullYear() === year && dt.getUTCMonth() === month - 1 && dt.getUTCDate() === day;
}
function nonNegInt(v: unknown, max = 1_000_000): v is number {
  return typeof v === "number" && Number.isInteger(v) && v >= 0 && v <= max;
}
function bool(v: unknown): v is boolean {
  return typeof v === "boolean";
}
function strings(values: unknown[]): string[] {
  return values.map((value) => {
    if (typeof value !== "string" || value.length === 0 || value.length > 96) {
      throw new Error("fail");
    }
    return value;
  });
}

/** Accept finite decimal strings; reject negative-zero forms. */
function decimalOrNull(v: unknown): string | null {
  if (v === null) return null;
  if (typeof v !== "string" || !DECIMAL.test(v)) throw new Error("fail");
  if (/^-0(\.0+)?$/.test(v)) throw new Error("fail");
  return v;
}

function scale8(value: string): bigint {
  const negative = value.startsWith("-");
  const body = negative ? value.slice(1) : value;
  const [whole, fraction = ""] = body.split(".");
  const digits = whole + fraction.padEnd(8, "0").slice(0, 8);
  const scaled = BigInt(digits);
  return negative ? -scaled : scaled;
}

function hitMatches(hit: string, hits: number, sample: number): boolean {
  if (sample <= 0) return false;
  // Compare at 8dp: hit ≈ hits/sample within 1e-8 absolute.
  const expected = (BigInt(hits) * 100000000n) / BigInt(sample);
  const actual = scale8(hit);
  const diff = actual > expected ? actual - expected : expected - actual;
  return diff <= 1n;
}

export function sampleStatusLabel(status: SampleStatus): string {
  switch (status) {
    case "NO_SAMPLES": return "표본 없음";
    case "LOW_SAMPLE": return "표본 부족(참고)";
    case "THRESHOLD_MET": return "최소 표본 임계 충족(참고)";
  }
}

export function groupLabel(group: StatsGroup): string {
  switch (group) {
    case "UPWARD_BIAS": return "상승 편향";
    case "DOWNWARD_BIAS": return "하락 편향";
    case "MIXED": return "혼재";
    case "ALL_SCORED": return "전체 채점 표본";
  }
}

export function readinessStatusLabel(status: ReadinessStatus): string {
  switch (status) {
    case "REFERENCE_DIAGNOSTIC_OK": return "진단 가능(참고)";
    case "INSUFFICIENT_DATA": return "데이터 부족";
    case "STALE_REFERENCE": return "참고 데이터 오래됨";
    case "INVALID_SERIES": return "시계열 구조 오류";
  }
}

/**
 * Fraction → display percent text rounded to 2dp, or em dash when null.
 * Never invents 0% for null. Suppresses negative-zero display.
 */
export function formatRate(value: string | null): string {
  if (value === null) return "—";
  const scaled = scale8(value) * 100n; // percent * 1e8
  // Round half away from zero to 2 decimal places (percent * 100 units).
  const sign = scaled < 0n ? -1n : 1n;
  const abs = scaled < 0n ? -scaled : scaled;
  const unit = 1000000n; // 1e8 / 100 = 1e6 → one hundredth of a percent
  const rounded = ((abs + unit / 2n) / unit) * unit;
  const asStr = rounded.toString().padStart(9, "0");
  const intPart = asStr.slice(0, -8) || "0";
  const fracPart = asStr.slice(-8, -6); // exactly 2dp
  const body = intPart + "." + fracPart;
  if (rounded === 0n) return "0.00%";
  return (sign < 0n ? "-" : "") + body + "%";
}

export function statsForHorizon(
  stats: BacktestHorizonStats[], horizon: BacktestHorizon, group: StatsGroup,
): BacktestHorizonStats | null {
  return stats.find((row) => row.horizon === horizon && row.group === group) ?? null;
}

/** Request-identity / abort guard used by the chart panel. */
export function shouldApplyBacktestResult(
  requestId: string, result: ReferenceBacktest, aborted: boolean,
): boolean {
  return !aborted && result.tracked_id === requestId;
}

function parseStatsRow(raw: unknown): BacktestHorizonStats {
  if (!record(raw) || Object.keys(raw).length !== 12 ||
      typeof raw.group !== "string" || !(GROUPS as string[]).includes(raw.group) ||
      typeof raw.horizon !== "number" || !(HORIZONS as number[]).includes(raw.horizon) ||
      !nonNegInt(raw.sample_count, 120) || !nonNegInt(raw.incomplete_count, 120) ||
      !nonNegInt(raw.up_count, 120) || !nonNegInt(raw.down_count, 120) ||
      !nonNegInt(raw.flat_count, 120) ||
      typeof raw.sample_status !== "string" || !SAMPLE.has(raw.sample_status as SampleStatus) ||
      !bool(raw.low_sample)) {
    throw new Error("fail");
  }
  const sample_status = raw.sample_status as SampleStatus;
  if (raw.low_sample !== (sample_status === "LOW_SAMPLE")) throw new Error("fail");
  if (raw.up_count + raw.down_count + raw.flat_count !== raw.sample_count) throw new Error("fail");
  if (sample_status === "NO_SAMPLES" && raw.sample_count !== 0) throw new Error("fail");
  if (sample_status === "LOW_SAMPLE" && !(raw.sample_count > 0 && raw.sample_count < 20)) {
    throw new Error("fail");
  }
  if (sample_status === "THRESHOLD_MET" && raw.sample_count < 20) throw new Error("fail");
  const mean = decimalOrNull(raw.mean_return);
  const median = decimalOrNull(raw.median_return);
  const hit = decimalOrNull(raw.directional_hit_rate);
  if (raw.sample_count === 0) {
    if (mean !== null || median !== null || hit !== null) throw new Error("fail");
  } else if (mean === null || median === null) {
    throw new Error("fail");
  }
  if (raw.group === "MIXED" || raw.group === "ALL_SCORED") {
    if (hit !== null) throw new Error("fail");
  } else if (raw.sample_count > 0) {
    if (hit === null) throw new Error("fail");
    const rate = scale8(hit);
    if (rate < 0n || rate > 100000000n) throw new Error("fail");
    const expectedHits = raw.group === "UPWARD_BIAS" ? raw.up_count : raw.down_count;
    if (!hitMatches(hit, expectedHits, raw.sample_count)) throw new Error("fail");
  } else if (hit !== null) {
    throw new Error("fail");
  }
  return {
    group: raw.group as StatsGroup,
    horizon: raw.horizon as BacktestHorizon,
    sample_count: raw.sample_count,
    incomplete_count: raw.incomplete_count,
    mean_return: mean,
    median_return: median,
    up_count: raw.up_count,
    down_count: raw.down_count,
    flat_count: raw.flat_count,
    directional_hit_rate: hit,
    sample_status,
    low_sample: raw.low_sample,
  };
}

function assertGroupHorizonConsistency(
  stats: BacktestHorizonStats[], evalCount: number,
): void {
  for (const horizon of HORIZONS) {
    const byGroup = new Map<StatsGroup, BacktestHorizonStats>();
    for (const group of GROUPS) {
      const row = stats.find((item) => item.horizon === horizon && item.group === group);
      if (!row) throw new Error("fail");
      byGroup.set(group, row);
    }
    const all = byGroup.get("ALL_SCORED")!;
    let sampleSum = 0, incompleteSum = 0, upSum = 0, downSum = 0, flatSum = 0;
    for (const group of PARTIAL_GROUPS) {
      const row = byGroup.get(group)!;
      sampleSum += row.sample_count;
      incompleteSum += row.incomplete_count;
      upSum += row.up_count;
      downSum += row.down_count;
      flatSum += row.flat_count;
    }
    if (sampleSum !== all.sample_count || incompleteSum !== all.incomplete_count ||
        upSum !== all.up_count || downSum !== all.down_count || flatSum !== all.flat_count) {
      throw new Error("fail");
    }
    if (all.sample_count + all.incomplete_count !== evalCount) throw new Error("fail");
  }
}

export function parseReferenceBacktest(raw: unknown, id: string): ReferenceBacktest {
  const fail = (): never => { throw new Error("참고 백테스트 연구 응답이 올바르지 않습니다."); };
  if (!record(raw) ||
      raw.tracked_id !== id ||
      raw.policy_version !== "SIG03D_REFERENCE_BACKTEST_API_V1" ||
      raw.stats_policy_version !== "SIG03C_REFERENCE_BACKTEST_STATS_V1" ||
      raw.readiness_policy_version !== "SIG03A_REFERENCE_V1" ||
      raw.reference_only !== true ||
      raw.analysis_eligible !== false ||
      raw.signal_eligible !== false ||
      raw.trade_signal !== null ||
      raw.alert_allowed !== false ||
      raw.retrospective_replay_only !== true ||
      raw.contemporaneous_availability_verified !== false ||
      raw.trading_day_completeness_verified !== false ||
      raw.fills_or_strategy_pnl !== false ||
      raw.dividends_fees_slippage_included !== false ||
      raw.overlapping_samples_independent !== false ||
      raw.statistical_significance_claimed !== false ||
      raw.strategy_validation_success_claimed !== false ||
      raw.coverage_verified !== false ||
      raw.finality_verified !== false ||
      raw.corporate_actions_verified !== false ||
      raw.change_rate_unit !== "FRACTION" ||
      !isoDate(raw.latest_allowed_date) ||
      !bool(raw.input_truncated) ||
      !nonNegInt(raw.stored_before_truncation, 10_000) ||
      !nonNegInt(raw.replay_input_rows, 120) ||
      !(raw.replay_input_start_date === null || isoDate(raw.replay_input_start_date)) ||
      !(raw.replay_input_end_date === null || isoDate(raw.replay_input_end_date)) ||
      !isoDate(raw.evaluation_window_start) || !isoDate(raw.evaluation_window_end) ||
      !nonNegInt(raw.min_sample_threshold, 100) ||
      raw.min_sample_threshold !== 20 ||
      !record(raw.readiness) || !record(raw.backtest) ||
      !(raw.evaluations === null || Array.isArray(raw.evaluations))) {
    return fail();
  }
  if (raw.evaluation_window_start > raw.evaluation_window_end) return fail();
  if (raw.replay_input_rows === 0) {
    if (raw.replay_input_start_date !== null || raw.replay_input_end_date !== null) return fail();
  } else if (raw.replay_input_start_date === null || raw.replay_input_end_date === null ||
             raw.replay_input_start_date > raw.replay_input_end_date) {
    return fail();
  }
  if (raw.input_truncated) {
    if (raw.stored_before_truncation <= raw.replay_input_rows) return fail();
    if (raw.replay_input_rows !== 120) return fail();
  } else if (raw.stored_before_truncation !== raw.replay_input_rows) {
    return fail();
  }

  const readinessRaw = raw.readiness;
  if (typeof readinessRaw.status !== "string" ||
      !READINESS.has(readinessRaw.status as ReadinessStatus) ||
      !nonNegInt(readinessRaw.total_stored_count, 120) ||
      !nonNegInt(readinessRaw.valid_observation_count, 120) ||
      !nonNegInt(readinessRaw.out_of_window_excluded_count, 120) ||
      readinessRaw.total_stored_count !== raw.replay_input_rows ||
      readinessRaw.valid_observation_count + readinessRaw.out_of_window_excluded_count >
        readinessRaw.total_stored_count ||
      !(readinessRaw.observation_span_start === null || isoDate(readinessRaw.observation_span_start)) ||
      !(readinessRaw.observation_span_end === null || isoDate(readinessRaw.observation_span_end)) ||
      !(readinessRaw.latest_session_date === null || isoDate(readinessRaw.latest_session_date)) ||
      !(readinessRaw.calendar_lag_days === null || nonNegInt(readinessRaw.calendar_lag_days, 3660)) ||
      !bool(readinessRaw.indicator_warmup_met) ||
      !bool(readinessRaw.min_observations_met) ||
      !bool(readinessRaw.indicators_computable) ||
      !nonNegInt(readinessRaw.theoretical_evaluation_point_upper_bound, 120) ||
      readinessRaw.actual_backtest_eligible_evaluation_points !== 0 ||
      !Array.isArray(readinessRaw.findings) || !Array.isArray(readinessRaw.blockers)) {
    return fail();
  }
  if (readinessRaw.observation_span_start !== null && readinessRaw.observation_span_end !== null &&
      readinessRaw.observation_span_start > readinessRaw.observation_span_end) {
    return fail();
  }
  if ((readinessRaw.observation_span_start === null) !==
      (readinessRaw.observation_span_end === null)) {
    return fail();
  }

  const backtestRaw = raw.backtest;
  if (typeof backtestRaw.status !== "string" ||
      !BACKTEST.has(backtestRaw.status as BacktestStatus) ||
      typeof backtestRaw.replay_status !== "string" || backtestRaw.replay_status.length === 0 ||
      !nonNegInt(backtestRaw.successful_scored_cutoff_count, 120) ||
      !Array.isArray(backtestRaw.findings) || !Array.isArray(backtestRaw.blockers) ||
      !Array.isArray(backtestRaw.stats) || backtestRaw.stats.length !== 16) {
    return fail();
  }
  if (backtestRaw.status === "INVALID_SERIES" &&
      backtestRaw.successful_scored_cutoff_count !== 0) {
    return fail();
  }

  let findings: string[];
  let blockers: string[];
  let readinessFindings: string[];
  let readinessBlockers: string[];
  try {
    findings = strings(backtestRaw.findings);
    blockers = strings(backtestRaw.blockers);
    readinessFindings = strings(readinessRaw.findings);
    readinessBlockers = strings(readinessRaw.blockers);
  } catch {
    return fail();
  }

  if (backtestRaw.status === "REFERENCE_BACKTEST_STATS_OK") {
    for (const code of CONTRADICTIONS) {
      if (findings.includes(code) || blockers.includes(code) ||
          readinessFindings.includes(code) || readinessBlockers.includes(code)) {
        return fail();
      }
    }
  }

  let stats: BacktestHorizonStats[];
  try {
    stats = backtestRaw.stats.map(parseStatsRow);
    assertGroupHorizonConsistency(stats, backtestRaw.successful_scored_cutoff_count);
  } catch {
    return fail();
  }
  const seen = new Set<string>();
  for (const row of stats) {
    const key = row.group + ":" + row.horizon;
    if (seen.has(key)) return fail();
    seen.add(key);
  }

  let evaluations: BacktestEvaluation[] | null = null;
  if (raw.evaluations !== null) {
    evaluations = raw.evaluations.map((item) => {
      if (!record(item) || Object.keys(item).length !== 4 ||
          !isoDate(item.evaluation_date) ||
          (item.bias_status !== "UPWARD_BIAS" && item.bias_status !== "DOWNWARD_BIAS" &&
           item.bias_status !== "MIXED") ||
          !nonNegInt(item.up_score, 8) || !nonNegInt(item.down_score, 8)) {
        return fail();
      }
      return {
        evaluation_date: item.evaluation_date,
        bias_status: item.bias_status,
        up_score: item.up_score,
        down_score: item.down_score,
      };
    });
    if (evaluations.length !== backtestRaw.successful_scored_cutoff_count) return fail();
  }

  return {
    tracked_id: id,
    latest_allowed_date: raw.latest_allowed_date,
    input_truncated: raw.input_truncated,
    stored_before_truncation: raw.stored_before_truncation,
    replay_input_rows: raw.replay_input_rows,
    replay_input_start_date: raw.replay_input_start_date as string | null,
    replay_input_end_date: raw.replay_input_end_date as string | null,
    evaluation_window_start: raw.evaluation_window_start,
    evaluation_window_end: raw.evaluation_window_end,
    change_rate_unit: "FRACTION",
    min_sample_threshold: raw.min_sample_threshold,
    readiness: {
      status: readinessRaw.status as ReadinessStatus,
      total_stored_count: readinessRaw.total_stored_count,
      valid_observation_count: readinessRaw.valid_observation_count,
      out_of_window_excluded_count: readinessRaw.out_of_window_excluded_count,
      observation_span_start: readinessRaw.observation_span_start as string | null,
      observation_span_end: readinessRaw.observation_span_end as string | null,
      latest_session_date: readinessRaw.latest_session_date as string | null,
      calendar_lag_days: readinessRaw.calendar_lag_days as number | null,
      indicator_warmup_met: readinessRaw.indicator_warmup_met,
      min_observations_met: readinessRaw.min_observations_met,
      indicators_computable: readinessRaw.indicators_computable,
      theoretical_evaluation_point_upper_bound:
        readinessRaw.theoretical_evaluation_point_upper_bound,
      actual_backtest_eligible_evaluation_points: 0,
      findings: readinessFindings,
      blockers: readinessBlockers,
    },
    backtest: {
      status: backtestRaw.status as BacktestStatus,
      replay_status: backtestRaw.replay_status,
      successful_scored_cutoff_count: backtestRaw.successful_scored_cutoff_count,
      findings,
      blockers,
      stats,
    },
    evaluations,
  };
}

async function get(path: string, signal?: AbortSignal): Promise<unknown> {
  const r = await fetch("/api/v1/" + path, {
    method: "GET", credentials: "same-origin", cache: "no-store",
    headers: { Accept: "application/json" }, signal,
  });
  if (!r.ok) await checkReferenceConflict(r);
  if (!r.ok) throw new Error(r.status === 401 ? "세션이 만료됐습니다. 다시 로그인하세요." :
    "참고 백테스트 연구 조회 실패 (HTTP " + r.status + ")");
  return r.json();
}

export async function loadBacktestCapability(signal?: AbortSignal): Promise<boolean> {
  const raw = await get("market-data/backtest-capabilities", signal);
  if (!record(raw) || Object.keys(raw).length !== 1 ||
      typeof raw.reference_backtest_enabled !== "boolean") {
    throw new Error("백테스트 연구 기능 상태 확인 실패");
  }
  return raw.reference_backtest_enabled;
}

export async function loadReferenceBacktest(
  id: string, signal?: AbortSignal, includeEvaluations = false,
): Promise<ReferenceBacktest> {
  const query = includeEvaluations ? "?include_evaluations=true" : "";
  return parseReferenceBacktest(
    await get("tracked/" + encodeURIComponent(id) + "/reference-backtest" + query, signal),
    id,
  );
}
