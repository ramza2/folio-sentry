import assert from "node:assert/strict";
import { describe, it } from "node:test";
import {
  coverageLabel,
  formatProgressPercent,
  parseLongHistoryCapability,
  parseLongHistoryPlan,
  parseLongHistoryStatus,
  shouldApplyLongHistoryResult,
} from "./longHistoryManagement.ts";

const capabilityFixture = {
  long_history_management_enabled: true,
  collector_enabled: false,
  ops_live_https_authorized: false,
  live_https_runtime_activated: false,
  execution_allowed: false,
  pilot_scope: "PILOT_1Y_005930_AAPL",
  pilot_instruments: ["KR:005930", "US:AAPL"],
  planning_window_estimate_per_instrument: 4,
  block_reason: "MD08_C3_LIVE_HTTPS_ACTIVATION_REQUIRED",
  block_reason_ko: "실제 장기 일봉 수집은 서버에서 차단됩니다.",
  reference_only: true,
  trade_signal: null,
  alert_allowed: false,
  policy_version: "MD08D_OWNER_MANAGEMENT_V1",
};

const planFixture = {
  approval_id: "approve-1",
  scope: "PILOT_1Y_005930_AAPL",
  target_end: "2026-11-28",
  instrument_keys: ["KR:005930", "US:AAPL"],
  instruments: [
    { instrument_key: "KR:005930", window_count: 4, estimated_request_count: 4 },
    { instrument_key: "US:AAPL", window_count: 4, estimated_request_count: 4 },
  ],
  total_estimated_request_count: 8,
  planning_window_estimate_per_instrument: 4,
  durable_job_created: false,
  coverage_verified: false,
  history_end_proven: false,
  reference_only: true,
  trade_signal: null,
  alert_allowed: false,
  policy_version: "MD08D_OWNER_MANAGEMENT_V1",
};

const statusFixture = {
  has_job: true,
  job_id: "11111111-1111-1111-1111-111111111111",
  approval_id: "approve-1",
  approval_scope: "PILOT_1Y_005930_AAPL",
  target_depth: "1Y",
  state: "PAUSED",
  state_label_ko: "일시정지",
  pause_reason: "MD08_PAUSED",
  processing_complete: false,
  coverage_verified: false,
  history_end_proven: false,
  progress_ratio: "0.250000",
  instruments: [{
    instrument_key: "KR:005930",
    market: "KR",
    symbol: "005930",
    state: "PAUSED",
    target_start: "2025-11-29",
    target_end: "2026-11-28",
    window_count: 4,
    windows_done: 1,
    next_window_index: 1,
    progress_ratio: "0.250000",
    inserted_count: 10,
    unchanged_count: 2,
    conflict_count: 0,
    unverified_coverage: true,
    coverage_verified: false,
    history_end_proven: false,
    processing_complete: false,
    current_attempt_id: "attempt-1",
    last_pause_reason: "MD08_PAUSED",
    state_label_ko: "일시정지",
  }],
  execution_allowed: false,
  live_https_runtime_activated: false,
  ops_live_https_authorized: false,
  block_reason: "MD08_C3_LIVE_HTTPS_ACTIVATION_REQUIRED",
  block_reason_ko: "서버에서 차단됩니다.",
  reference_only: true,
  trade_signal: null,
  alert_allowed: false,
  policy_version: "MD08D_OWNER_MANAGEMENT_V1",
};

describe("MD08D long history management parsers", () => {
  it("parses capability with fixed pilot and blocked execution", () => {
    const value = parseLongHistoryCapability(capabilityFixture);
    assert.equal(value.execution_allowed, false);
    assert.equal(value.live_https_runtime_activated, false);
    assert.deepEqual(value.pilot_instruments, ["KR:005930", "US:AAPL"]);
  });

  it("rejects capability that claims execution allowed", () => {
    assert.throws(
      () => parseLongHistoryCapability({ ...capabilityFixture, execution_allowed: true }),
      /기능 상태/,
    );
  });

  it("parses plan preview and rejects request-count mismatch", () => {
    const plan = parseLongHistoryPlan(planFixture);
    assert.equal(plan.durable_job_created, false);
    assert.equal(plan.total_estimated_request_count, 8);
    assert.throws(
      () => parseLongHistoryPlan({ ...planFixture, total_estimated_request_count: 7 }),
      /예상 요청/,
    );
  });

  it("parses status and keeps coverage distinct from completion", () => {
    const status = parseLongHistoryStatus(statusFixture);
    assert.equal(status.coverage_verified, false);
    assert.equal(status.instruments[0].inserted_count, 10);
    assert.equal(status.instruments[0].unchanged_count, 2);
    assert.equal(
      coverageLabel(status.instruments[0]),
      "커버리지 미확정",
    );
    assert.equal(formatProgressPercent(status.progress_ratio), "25.0%");
    assert.equal(formatProgressPercent(null), "—");
  });

  it("guards latest response races", () => {
    assert.equal(shouldApplyLongHistoryResult(3, 3, false), true);
    assert.equal(shouldApplyLongHistoryResult(2, 3, false), false);
    assert.equal(shouldApplyLongHistoryResult(3, 3, true), false);
  });

  it("rejects status that claims coverage verified", () => {
    assert.throws(
      () => parseLongHistoryStatus({ ...statusFixture, coverage_verified: true }),
      /상태 형식/,
    );
  });
});
