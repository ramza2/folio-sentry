import { test } from "node:test";
import assert from "node:assert/strict";
import {
  formatRate, groupLabel, parseReferenceBacktest, readinessStatusLabel,
  sampleStatusLabel, statsForHorizon,
} from "./referenceBacktest.ts";

function statsRow(overrides = {}) {
  return {
    group: "ALL_SCORED",
    horizon: 1,
    sample_count: 0,
    incomplete_count: 0,
    mean_return: null,
    median_return: null,
    up_count: 0,
    down_count: 0,
    flat_count: 0,
    directional_hit_rate: null,
    sample_status: "NO_SAMPLES",
    low_sample: false,
    ...overrides,
  };
}

function allStats(customize = {}) {
  const rows = [];
  for (const horizon of [1, 5, 10, 20]) {
    for (const group of ["UPWARD_BIAS", "DOWNWARD_BIAS", "MIXED", "ALL_SCORED"]) {
      const key = group + ":" + horizon;
      rows.push(statsRow({ group, horizon, ...(customize[key] || {}) }));
    }
  }
  return rows;
}

function sample(overrides = {}) {
  return {
    tracked_id: "test-id",
    policy_version: "SIG03D_REFERENCE_BACKTEST_API_V1",
    stats_policy_version: "SIG03C_REFERENCE_BACKTEST_STATS_V1",
    readiness_policy_version: "SIG03A_REFERENCE_V1",
    reference_only: true,
    analysis_eligible: false,
    signal_eligible: false,
    trade_signal: null,
    alert_allowed: false,
    retrospective_replay_only: true,
    contemporaneous_availability_verified: false,
    trading_day_completeness_verified: false,
    fills_or_strategy_pnl: false,
    dividends_fees_slippage_included: false,
    overlapping_samples_independent: false,
    statistical_significance_claimed: false,
    strategy_validation_success_claimed: false,
    coverage_verified: false,
    finality_verified: false,
    corporate_actions_verified: false,
    latest_allowed_date: "2026-11-27",
    input_truncated: false,
    stored_before_truncation: 0,
    replay_input_rows: 0,
    replay_input_start_date: null,
    replay_input_end_date: null,
    evaluation_window_start: "2026-08-30",
    evaluation_window_end: "2026-11-27",
    change_rate_unit: "FRACTION",
    min_sample_threshold: 20,
    readiness: {
      status: "INSUFFICIENT_DATA",
      total_stored_count: 0,
      valid_observation_count: 0,
      out_of_window_excluded_count: 0,
      observation_span_start: null,
      observation_span_end: null,
      latest_session_date: null,
      calendar_lag_days: null,
      indicator_warmup_met: false,
      min_observations_met: false,
      indicators_computable: false,
      theoretical_evaluation_point_upper_bound: 0,
      actual_backtest_eligible_evaluation_points: 0,
      findings: ["EMPTY_INPUT"],
      blockers: ["REFERENCE_ONLY"],
    },
    backtest: {
      status: "REFERENCE_BACKTEST_STATS_OK",
      replay_status: "REFERENCE_REPLAY_OK",
      successful_scored_cutoff_count: 0,
      findings: ["EMPTY_INPUT", "NO_SCORED_CUTOFFS"],
      blockers: ["REFERENCE_ONLY"],
      stats: allStats(),
    },
    evaluations: null,
    ...overrides,
  };
}

const parse = (raw) => parseReferenceBacktest(raw, "test-id");

test("accept empty backtest research response and Korean labels", () => {
  const data = parse(sample());
  assert.equal(data.replay_input_rows, 0);
  assert.equal(sampleStatusLabel("NO_SAMPLES"), "표본 없음");
  assert.equal(sampleStatusLabel("LOW_SAMPLE"), "표본 부족(참고)");
  assert.equal(sampleStatusLabel("THRESHOLD_MET"), "표본 임계 충족(참고)");
  assert.equal(groupLabel("UPWARD_BIAS"), "상승 편향");
  assert.equal(readinessStatusLabel("INVALID_SERIES"), "시계열 구조 오류");
  assert.equal(formatRate(null), "—");
  assert.equal(formatRate("0.05"), "5%");
  assert.equal(formatRate("0.0125"), "1.25%");
});

test("null rates stay dash and low-sample triad validates", () => {
  const data = parse(sample({
    stored_before_truncation: 62,
    replay_input_rows: 62,
    replay_input_start_date: "2026-09-01",
    replay_input_end_date: "2026-11-27",
    readiness: {
      ...sample().readiness,
      status: "REFERENCE_DIAGNOSTIC_OK",
      total_stored_count: 62,
      valid_observation_count: 62,
      latest_session_date: "2026-11-27",
      observation_span_start: "2026-09-01",
      observation_span_end: "2026-11-27",
      calendar_lag_days: 0,
      indicator_warmup_met: true,
      min_observations_met: true,
      indicators_computable: true,
      theoretical_evaluation_point_upper_bound: 3,
      findings: [],
      blockers: ["REFERENCE_ONLY", "BACKTEST_PERMISSION_NOT_GRANTED"],
    },
    backtest: {
      status: "REFERENCE_BACKTEST_STATS_OK",
      replay_status: "REFERENCE_REPLAY_OK",
      successful_scored_cutoff_count: 3,
      findings: ["LOW_SAMPLE"],
      blockers: ["REFERENCE_ONLY"],
      stats: allStats({
        "ALL_SCORED:1": {
          sample_count: 3, incomplete_count: 0,
          mean_return: "0.01", median_return: "0.01",
          up_count: 3, down_count: 0, flat_count: 0,
          directional_hit_rate: null,
          sample_status: "LOW_SAMPLE", low_sample: true,
        },
        "UPWARD_BIAS:1": {
          sample_count: 2, incomplete_count: 0,
          mean_return: "0.02", median_return: "0.02",
          up_count: 2, down_count: 0, flat_count: 0,
          directional_hit_rate: "1",
          sample_status: "LOW_SAMPLE", low_sample: true,
        },
      }),
    },
  }));
  const all = statsForHorizon(data.backtest.stats, 1, "ALL_SCORED");
  assert.equal(all.sample_status, "LOW_SAMPLE");
  assert.equal(formatRate(all.mean_return), "1%");
  assert.equal(formatRate(null), "—");
});

test("reject stale DTO with trade flags or contradiction codes", () => {
  assert.throws(() => parse(sample({ trade_signal: "BUY" })));
  assert.throws(() => parse(sample({ alert_allowed: true })));
  assert.throws(() => parse(sample({ reference_only: false })));
  assert.throws(() => parse(sample({
    backtest: {
      ...sample().backtest,
      findings: ["FORWARD_RETURNS_DEFERRED_TO_SIG03C"],
    },
  })));
  assert.throws(() => parse(sample({
    readiness: {
      ...sample().readiness,
      actual_backtest_eligible_evaluation_points: 1,
    },
  })));
  assert.throws(() => parse(sample({
    backtest: {
      ...sample().backtest,
      stats: allStats().slice(0, 15),
    },
  })));
});

test("truncation and evaluation identity checks", () => {
  const data = parse(sample({
    input_truncated: true,
    stored_before_truncation: 121,
    replay_input_rows: 120,
    replay_input_start_date: "2026-06-01",
    replay_input_end_date: "2026-11-27",
    evaluations: [
      { evaluation_date: "2026-11-27", bias_status: "MIXED", up_score: 0, down_score: 0 },
    ],
    backtest: {
      ...sample().backtest,
      successful_scored_cutoff_count: 1,
    },
    readiness: {
      ...sample().readiness,
      total_stored_count: 120,
      valid_observation_count: 90,
      out_of_window_excluded_count: 30,
    },
  }));
  assert.equal(data.input_truncated, true);
  assert.equal(data.evaluations.length, 1);
  assert.throws(() => parse(sample({
    input_truncated: true,
    stored_before_truncation: 120,
    replay_input_rows: 120,
  })));
});
