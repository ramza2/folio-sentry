import { test } from "node:test";
import assert from "node:assert/strict";
import {
  cautionLabel, isoDate, parseReferenceAssessment, reasonLabel, scoresVisible, statusLabel,
} from "./referenceAssessment.ts";

function sample(overrides = {}) {
  return {
    tracked_id: "test-id",
    policy_version: "SIG02A_REFERENCE_V1",
    reference_only: true,
    analysis_eligible: false,
    signal_eligible: false,
    trade_signal: null,
    alert_allowed: false,
    coverage_verified: false,
    finality_verified: false,
    corporate_actions_verified: false,
    status: "UPWARD_BIAS",
    session_date: "2026-11-27",
    end_date: "2026-11-28",
    input_rows: 65,
    input_start_date: "2026-08-31",
    up_score: 6,
    down_score: 1,
    reasons: [
      { code: "MA_BULLISH_ALIGNMENT", direction: "UP", weight: 2, family: "TREND" },
      { code: "MA5_20_UP_CROSS", direction: "UP", weight: 2, family: "TREND" },
      { code: "MACD_ABOVE_SIGNAL", direction: "UP", weight: 1, family: "MOMENTUM" },
      { code: "HIGH_VOLUME_UP_CLOSE", direction: "UP", weight: 1, family: "VOLUME" },
      { code: "CLOSE_BELOW_BOLLINGER_MIDDLE", direction: "DOWN", weight: 1, family: "PRICE_POSITION" },
    ],
    cautions: ["RSI_HIGH"],
    blockers: ["REFERENCE_ONLY", "FINALITY_UNVERIFIED"],
    ...overrides,
  };
}

const parse = (raw) => parseReferenceAssessment(raw, "test-id");

test("accept scored reference assessment and Korean labels", () => {
  const data = parse(sample());
  assert.equal(data.status, "UPWARD_BIAS");
  assert.equal(data.up_score, 6);
  assert.equal(data.down_score, 1);
  assert.equal(statusLabel(data.status), "상승 편향(참고)");
  assert.equal(reasonLabel(data.reasons[0].code), "이동평균 정배열");
  assert.equal(cautionLabel(data.cautions[0]), "RSI 과열 구간");
  assert.equal(scoresVisible(data.status), true);
});

test("accept mixed zero-score assessment with neutral alignment reason", () => {
  const data = parse(sample({
    status: "MIXED",
    up_score: 0,
    down_score: 0,
    reasons: [
      { code: "MA_NO_STRICT_ALIGNMENT", direction: "NEUTRAL", weight: 0, family: "TREND" },
    ],
    cautions: [],
  }));
  assert.equal(data.status, "MIXED");
  assert.equal(data.up_score, 0);
  assert.equal(data.down_score, 0);
});

test("insufficient and stale keep scores hidden", () => {
  for (const status of ["INSUFFICIENT_DATA", "STALE_REFERENCE"]) {
    const data = parse(sample({
      status, up_score: null, down_score: null, reasons: [], cautions: [],
    }));
    assert.equal(data.up_score, null);
    assert.equal(data.down_score, null);
    assert.equal(data.reasons.length, 0);
    assert.equal(scoresVisible(data.status), false);
  }
});

test("isoDate accepts real calendar days only", () => {
  assert.equal(isoDate("2026-11-27"), true);
  assert.equal(isoDate("2026-02-29"), false);
  assert.equal(isoDate("2026-13-01"), false);
  assert.equal(isoDate("11/27/2026"), false);
});

test("reject trade eligibility, score mismatches, policy drift and threshold lies", () => {
  for (const edit of [
    (v) => { v.signal_eligible = true; },
    (v) => { v.trade_signal = "BUY"; },
    (v) => { v.alert_allowed = true; },
    (v) => { v.analysis_eligible = true; },
    (v) => { v.up_score = 9; },
    (v) => { v.up_score = 0.75; },
    (v) => { v.up_score = 5; },
    (v) => { v.status = "INSUFFICIENT_DATA"; },
    (v) => { v.status = "STALE_REFERENCE"; v.up_score = null; v.down_score = 1; v.reasons = []; },
    (v) => { v.tracked_id = "other"; },
    (v) => { v.policy_version = "SIG01A_REFERENCE_V1"; },
    (v) => { v.reasons[0].weight = 1; },
    (v) => { v.reasons[0].direction = "DOWN"; },
    (v) => { v.reasons[0].family = "MOMENTUM"; },
    (v) => { v.reasons.push({ ...v.reasons[0] }); },
    (v) => { v.reasons[0].code = "NOT_A_POLICY_CODE"; },
    (v) => { v.session_date = "11/27/2026"; },
    (v) => { v.session_date = "2026-02-29"; },
    (v) => { v.session_date = null; },
    (v) => { v.input_rows = 59; },
    (v) => { v.session_date = "2026-08-30"; },
    (v) => { v.session_date = "2026-11-29"; },
    (v) => { v.input_start_date = "2026-11-30"; },
    (v) => { v.status = "MIXED"; },
    (v) => {
      Object.assign(v, {
        status: "UPWARD_BIAS",
        up_score: 3,
        down_score: 0,
        reasons: [
          { code: "MA_BULLISH_ALIGNMENT", direction: "UP", weight: 2, family: "TREND" },
          { code: "MACD_ABOVE_SIGNAL", direction: "UP", weight: 1, family: "MOMENTUM" },
        ],
        cautions: [],
      });
    },
    (v) => {
      Object.assign(v, {
        status: "UPWARD_BIAS",
        up_score: 5,
        down_score: 4,
        reasons: [
          { code: "MA_BULLISH_ALIGNMENT", direction: "UP", weight: 2, family: "TREND" },
          { code: "MA5_20_UP_CROSS", direction: "UP", weight: 2, family: "TREND" },
          { code: "MACD_ABOVE_SIGNAL", direction: "UP", weight: 1, family: "MOMENTUM" },
          { code: "MA_BEARISH_ALIGNMENT", direction: "DOWN", weight: 2, family: "TREND" },
          { code: "MACD_BELOW_SIGNAL", direction: "DOWN", weight: 1, family: "MOMENTUM" },
          { code: "CLOSE_BELOW_BOLLINGER_MIDDLE", direction: "DOWN", weight: 1, family: "PRICE_POSITION" },
        ],
        cautions: [],
      });
    },
    (v) => { v.blockers = [""]; },
    (v) => { v.cautions = ["NOT_A_CAUTION"]; },
  ]) {
    const data = sample();
    edit(data);
    assert.throws(() => parse(data));
  }
});
