import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { dirname, join } from "node:path";
import {
  formatRate, groupLabel, parseReferenceBacktest, readinessStatusLabel,
  sampleStatusLabel, shouldApplyBacktestResult, statsForHorizon,
} from "./referenceBacktest.ts";

const root = dirname(fileURLToPath(import.meta.url));
const fixture = (name) => JSON.parse(readFileSync(join(root, "testdata/sig03d", name), "utf8"));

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

test("backend DTO fixtures parse: empty/59/60/62/invalid/truncated", () => {
  for (const name of ["empty.json", "bars59.json", "bars60.json", "bars62.json",
    "invalid.json", "truncated.json"]) {
    const raw = fixture(name);
    // Parser rejects unless reference-only / trade-alert block flags match contract.
    assert.equal(raw.reference_only, true);
    assert.equal(raw.trade_signal, null);
    assert.equal(raw.alert_allowed, false);
    const data = parseReferenceBacktest(raw, raw.tracked_id);
    assert.equal(data.tracked_id, raw.tracked_id);
    assert.equal(data.readiness.actual_backtest_eligible_evaluation_points, 0);
    assert.equal(data.readiness.total_stored_count, data.replay_input_rows);
    if (data.backtest.status === "REFERENCE_BACKTEST_STATS_OK") {
      for (const code of [
        "FORWARD_RETURNS_NOT_COMPUTED",
        "FORWARD_RETURNS_DEFERRED_TO_SIG03C",
        "HISTORICAL_EVALUATION_ENGINE_PENDING",
      ]) {
        assert.equal(data.backtest.findings.includes(code), false, name + " " + code);
        assert.equal(data.readiness.blockers.includes(code), false, name + " " + code);
        assert.equal(data.backtest.blockers.includes(code), false, name + " blockers " + code);
        assert.equal(data.readiness.findings.includes(code), false, name + " findings " + code);
      }
    }
  }
  const trunc = parseReferenceBacktest(fixture("truncated.json"), fixture("truncated.json").tracked_id);
  assert.equal(trunc.input_truncated, true);
  assert.equal(trunc.stored_before_truncation, 121);
  assert.equal(trunc.replay_input_rows, 120);
  const invalid = parseReferenceBacktest(fixture("invalid.json"), fixture("invalid.json").tracked_id);
  assert.equal(invalid.backtest.status, "INVALID_SERIES");
  assert.equal(invalid.backtest.findings.includes("FORWARD_RETURNS_DEFERRED_TO_SIG03C"), true);
  assert.equal(invalid.backtest.blockers.includes("FORWARD_RETURNS_NOT_COMPUTED"), true);
});

test("Korean labels, 2dp percent, null dash, negative-zero blocked", () => {
  assert.equal(sampleStatusLabel("THRESHOLD_MET"), "최소 표본 임계 충족(참고)");
  assert.equal(groupLabel("ALL_SCORED"), "전체 채점 표본");
  assert.equal(readinessStatusLabel("INVALID_SERIES"), "시계열 구조 오류");
  assert.equal(formatRate(null), "—");
  assert.equal(formatRate("0.05"), "5.00%");
  assert.equal(formatRate("0.0125"), "1.25%");
  assert.equal(formatRate("0.01244"), "1.24%");
  assert.equal(formatRate("0"), "0.00%");
  assert.equal(formatRate("-0.001"), "-0.10%");
  assert.throws(() => parse(sample({
    stored_before_truncation: 62, replay_input_rows: 62,
    replay_input_start_date: "2026-09-01", replay_input_end_date: "2026-11-27",
    readiness: {
      ...sample().readiness, total_stored_count: 62, valid_observation_count: 62,
      observation_span_start: "2026-09-01", observation_span_end: "2026-11-27",
      latest_session_date: "2026-11-27", calendar_lag_days: 0,
      indicator_warmup_met: true, min_observations_met: true, indicators_computable: true,
    },
    backtest: {
      status: "REFERENCE_BACKTEST_STATS_OK", replay_status: "REFERENCE_REPLAY_OK",
      successful_scored_cutoff_count: 1, findings: [], blockers: ["REFERENCE_ONLY"],
      stats: allStats({
        "MIXED:1": {
          sample_count: 1, incomplete_count: 0, mean_return: "-0.0", median_return: "0.1",
          up_count: 1, sample_status: "LOW_SAMPLE", low_sample: true,
        },
        "ALL_SCORED:1": {
          sample_count: 1, incomplete_count: 0, mean_return: "-0.0", median_return: "0.1",
          up_count: 1, sample_status: "LOW_SAMPLE", low_sample: true,
        },
        "MIXED:5": { incomplete_count: 1 }, "ALL_SCORED:5": { incomplete_count: 1 },
        "MIXED:10": { incomplete_count: 1 }, "ALL_SCORED:10": { incomplete_count: 1 },
        "MIXED:20": { incomplete_count: 1 }, "ALL_SCORED:20": { incomplete_count: 1 },
      }),
    },
  })));
});

test("consistent low-sample aggregates and hit-rate checks", () => {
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
        "UPWARD_BIAS:1": {
          sample_count: 2, incomplete_count: 0,
          mean_return: "0.02", median_return: "0.02",
          up_count: 2, down_count: 0, flat_count: 0,
          directional_hit_rate: "1",
          sample_status: "LOW_SAMPLE", low_sample: true,
        },
        "DOWNWARD_BIAS:1": {
          sample_count: 0, incomplete_count: 0,
        },
        "MIXED:1": {
          sample_count: 1, incomplete_count: 0,
          mean_return: "0.01", median_return: "0.01",
          up_count: 1, down_count: 0, flat_count: 0,
          directional_hit_rate: null,
          sample_status: "LOW_SAMPLE", low_sample: true,
        },
        "ALL_SCORED:1": {
          sample_count: 3, incomplete_count: 0,
          mean_return: "0.01666666", median_return: "0.02",
          up_count: 3, down_count: 0, flat_count: 0,
          directional_hit_rate: null,
          sample_status: "LOW_SAMPLE", low_sample: true,
        },
        // other horizons: incomplete-only matching eval count 3
        "UPWARD_BIAS:5": { incomplete_count: 0 },
        "DOWNWARD_BIAS:5": { incomplete_count: 0 },
        "MIXED:5": { incomplete_count: 3 },
        "ALL_SCORED:5": { incomplete_count: 3 },
        "UPWARD_BIAS:10": { incomplete_count: 0 },
        "DOWNWARD_BIAS:10": { incomplete_count: 0 },
        "MIXED:10": { incomplete_count: 3 },
        "ALL_SCORED:10": { incomplete_count: 3 },
        "UPWARD_BIAS:20": { incomplete_count: 0 },
        "DOWNWARD_BIAS:20": { incomplete_count: 0 },
        "MIXED:20": { incomplete_count: 3 },
        "ALL_SCORED:20": { incomplete_count: 3 },
      }),
    },
  }));
  assert.equal(statsForHorizon(data.backtest.stats, 1, "ALL_SCORED").sample_count, 3);
  assert.equal(formatRate(statsForHorizon(data.backtest.stats, 1, "ALL_SCORED").mean_return), "1.67%");
});

test("reject malformed DTO, trade flags, contradictions, inconsistent aggregates", () => {
  assert.throws(() => parse(sample({ trade_signal: "BUY" })));
  assert.throws(() => parse(sample({ alert_allowed: true })));
  assert.throws(() => parse(sample({ reference_only: false })));
  assert.throws(() => parse(sample({
    backtest: { ...sample().backtest, findings: ["FORWARD_RETURNS_DEFERRED_TO_SIG03C"] },
  })));
  assert.throws(() => parse(sample({
    readiness: { ...sample().readiness, actual_backtest_eligible_evaluation_points: 1 },
  })));
  assert.throws(() => parse(sample({
    backtest: { ...sample().backtest, stats: allStats().slice(0, 15) },
  })));
  // group sums != ALL_SCORED
  assert.throws(() => parse(sample({
    stored_before_truncation: 62, replay_input_rows: 62,
    replay_input_start_date: "2026-09-01", replay_input_end_date: "2026-11-27",
    readiness: { ...sample().readiness, total_stored_count: 62, valid_observation_count: 62,
      observation_span_start: "2026-09-01", observation_span_end: "2026-11-27",
      latest_session_date: "2026-11-27", calendar_lag_days: 0,
      indicator_warmup_met: true, min_observations_met: true, indicators_computable: true },
    backtest: {
      status: "REFERENCE_BACKTEST_STATS_OK", replay_status: "REFERENCE_REPLAY_OK",
      successful_scored_cutoff_count: 3, findings: [], blockers: ["REFERENCE_ONLY"],
      stats: allStats({
        "UPWARD_BIAS:1": { sample_count: 2, incomplete_count: 0, mean_return: "0.01",
          median_return: "0.01", up_count: 2, directional_hit_rate: "1",
          sample_status: "LOW_SAMPLE", low_sample: true },
        "ALL_SCORED:1": { sample_count: 3, incomplete_count: 0, mean_return: "0.01",
          median_return: "0.01", up_count: 3, sample_status: "LOW_SAMPLE", low_sample: true },
        "MIXED:5": { incomplete_count: 3 }, "ALL_SCORED:5": { incomplete_count: 3 },
        "MIXED:10": { incomplete_count: 3 }, "ALL_SCORED:10": { incomplete_count: 3 },
        "MIXED:20": { incomplete_count: 3 }, "ALL_SCORED:20": { incomplete_count: 3 },
      }),
    },
  })));
  // nonzero samples without mean/median
  assert.throws(() => parse(sample({
    stored_before_truncation: 62, replay_input_rows: 62,
    replay_input_start_date: "2026-09-01", replay_input_end_date: "2026-11-27",
    readiness: {
      ...sample().readiness, total_stored_count: 62, valid_observation_count: 62,
      observation_span_start: "2026-09-01", observation_span_end: "2026-11-27",
      latest_session_date: "2026-11-27", calendar_lag_days: 0,
      indicator_warmup_met: true, min_observations_met: true, indicators_computable: true,
    },
    backtest: {
      status: "REFERENCE_BACKTEST_STATS_OK", replay_status: "REFERENCE_REPLAY_OK",
      successful_scored_cutoff_count: 1, findings: [], blockers: ["REFERENCE_ONLY"],
      stats: allStats({
        "MIXED:1": { sample_count: 1, incomplete_count: 0, sample_status: "LOW_SAMPLE",
          low_sample: true, up_count: 1 },
        "ALL_SCORED:1": { sample_count: 1, incomplete_count: 0, sample_status: "LOW_SAMPLE",
          low_sample: true, up_count: 1 },
        "MIXED:5": { incomplete_count: 1 }, "ALL_SCORED:5": { incomplete_count: 1 },
        "MIXED:10": { incomplete_count: 1 }, "ALL_SCORED:10": { incomplete_count: 1 },
        "MIXED:20": { incomplete_count: 1 }, "ALL_SCORED:20": { incomplete_count: 1 },
      }),
    },
  })));
  // truncation identity
  assert.throws(() => parse(sample({
    input_truncated: true, stored_before_truncation: 120, replay_input_rows: 120,
  })));
});

test("instrument switch/abort/refresh identity guard", () => {
  const ok = parseReferenceBacktest(fixture("empty.json"), fixture("empty.json").tracked_id);
  assert.equal(shouldApplyBacktestResult(ok.tracked_id, ok, false), true);
  assert.equal(shouldApplyBacktestResult(ok.tracked_id, ok, true), false);
  assert.equal(shouldApplyBacktestResult("other-id", ok, false), false);
});

test("loadReferenceBacktest rejects aborted fetch and malformed JSON", async () => {
  const { loadReferenceBacktest } = await import("./referenceBacktest.ts");
  const original = globalThis.fetch;
  globalThis.fetch = async () => {
    const err = new Error("aborted");
    err.name = "AbortError";
    throw err;
  };
  try {
    await assert.rejects(() => loadReferenceBacktest("id", AbortSignal.abort()));
  } finally {
    globalThis.fetch = original;
  }
  globalThis.fetch = async () => ({
    ok: true,
    json: async () => ({ tracked_id: "id", trade_signal: "BUY" }),
  });
  try {
    await assert.rejects(() => loadReferenceBacktest("id"), /올바르지 않습니다/);
  } finally {
    globalThis.fetch = original;
  }
});
