import { test } from "node:test";
import assert from "node:assert/strict";
import { numericFields, parseReferenceAnalysis, indicatorUnits } from "./referenceAnalysis.ts";

function sample() {
  const bar = { session_date: "2026-11-27", open: "10", high: "12", low: "9", close: "11",
    volume: "123", fetched_at: "2026-11-28T00:00:00Z", is_final: false };
  return {
    history: { tracked_id: "test-id", currency: "KRW", source: "KIS", price_basis: "RAW",
      quality_status: "PARTIAL", status: "STORED_REFERENCE", days: 30,
      start_date: "2026-10-30", end_date: "2026-11-28", stored_rows: 1,
      latest_session_date: bar.session_date, latest_receipt: bar.fetched_at, bars: [bar] },
    policy_version: "SIG01A_REFERENCE_V1", reference_only: true, analysis_eligible: false,
    signal_eligible: false, coverage_verified: false, finality_verified: false,
    corporate_actions_verified: false, input_rows: 61, input_start_date: "2026-08-31",
    points: [{ ...Object.fromEntries(numericFields.map(k=>[k,null])),
      session_date: bar.session_date, sma5: "11", macd: "-0.123456789",
      rsi14: "50", sma5_20_cross: "NONE" }],
  };
}
const parse = raw => parseReferenceAnalysis(raw, "test-id", "KRW", 30);

test("reference-only aligned data, nullable warmup and signed MACD", () => {
  const data = parse(sample());
  assert.equal(data.points[0].sma60, null);
  assert.equal(data.points[0].macd, "-0.123456789");
  assert.equal(data.input_rows, 61);
});
test("reject signal eligibility, mismatched dates, malformed values or input window", () => {
  for (const edit of [
    v => { v.signal_eligible = true; },
    v => { v.points[0].session_date = "2026-11-26"; },
    v => { v.points[0].rsi14 = "101"; },
    v => { v.points[0].sma5 = "NaN"; },
    v => { v.points[0].sma5 = "-1"; },
    v => { delete v.points[0].sma60; },
    v => { v.input_start_date = "2026-09-01"; },
    v => { v.input_rows = 0; },
    v => { v.points = []; },
    v => { v.history.tracked_id = "other"; },
    v => { v.history.bars[0].is_final = true; },
  ]) {
    const data = sample();
    edit(data);
    assert.throws(()=>parse(data));
  }
});
test("signed plotting conversion avoids floating-point price rounding", () => {
  assert.equal(indicatorUnits("-0.123456789"), -12345678n);
  assert.equal(indicatorUnits("1234567890123456.12345678"), 123456789012345612345678n);
  assert.equal(indicatorUnits("0"), 0n);
});

test("reject successful indicator payload with pending chart conflict", () => {
  const value=sample();
  value.history.conflict_review_status="REVIEW_REQUIRED";
  value.history.conflict_dates=[value.history.bars[0].session_date];
  assert.throws(()=>parse(value));
});
