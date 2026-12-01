import { test } from "node:test";
import assert from "node:assert/strict";
import {
  cautionLabel, parseReferenceAssessment, reasonLabel, scoresVisible, statusLabel,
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
      { code: "MACD_ABOVE_SIGNAL", direction: "UP", weight: 1, family: "MOMENTUM" },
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
  assert.equal(statusLabel(data.status), "상승 편향(참고)");
  assert.equal(reasonLabel(data.reasons[0].code), "이동평균 정배열");
  assert.equal(cautionLabel(data.cautions[0]), "RSI 과열 구간");
  assert.equal(scoresVisible(data.status), true);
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

test("reject trade eligibility, probabilities disguised as scores, or stale mismatches", () => {
  for (const edit of [
    (v) => { v.signal_eligible = true; },
    (v) => { v.trade_signal = "BUY"; },
    (v) => { v.alert_allowed = true; },
    (v) => { v.analysis_eligible = true; },
    (v) => { v.up_score = 9; },
    (v) => { v.up_score = 0.75; },
    (v) => { v.status = "INSUFFICIENT_DATA"; },
    (v) => { v.status = "STALE_REFERENCE"; v.up_score = null; v.down_score = 1; v.reasons = []; },
    (v) => { v.tracked_id = "other"; },
    (v) => { v.policy_version = "SIG01A_REFERENCE_V1"; },
    (v) => { v.reasons[0].weight = 3; },
    (v) => { v.reasons[0].direction = "BUY"; },
    (v) => { v.session_date = "11/27/2026"; },
    (v) => { v.blockers = [""]; },
  ]) {
    const data = sample();
    edit(data);
    assert.throws(() => parse(data));
  }
});
