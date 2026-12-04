import assert from "node:assert/strict";
import { describe, it } from "node:test";
import {
  canRunOwnerCommands,
  coverageLabel,
  formatInsertCounts,
  formatProgressPercent,
  formatWindowProgress,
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
  estimated_requests_are_planning_only: true,
  estimated_requests_note_ko: "예상 요청 수는 계획상 GET 횟수 추정이며 실제 수집 coverage를 보장하지 않습니다.",
  durable_job_created: false,
  coverage_verified: false,
  history_end_proven: false,
  reference_only: true,
  trade_signal: null,
  alert_allowed: false,
  policy_version: "MD08D_OWNER_MANAGEMENT_V1",
};

function instrument(overrides = {}) {
  return {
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
    last_pause_reason_ko: "소유자 일시정지",
    state_label_ko: "일시정지",
    ...overrides,
  };
}

const statusFixture = {
  has_job: true,
  progress_availability: "READY",
  job_id: "11111111-1111-1111-1111-111111111111",
  approval_id: "approve-1",
  approval_scope: "PILOT_1Y_005930_AAPL",
  target_depth: "1Y",
  state: "PAUSED",
  state_label_ko: "일시정지",
  pause_reason: "MD08_PAUSED",
  pause_reason_ko: "소유자 일시정지",
  processing_complete: false,
  coverage_verified: false,
  history_end_proven: false,
  progress_ratio: "0.250000",
  instruments: [
    instrument(),
    instrument({
      instrument_key: "US:AAPL",
      market: "US",
      symbol: "AAPL",
      windows_done: 1,
      progress_ratio: "0.250000",
      inserted_count: 8,
      unchanged_count: 1,
      current_attempt_id: "attempt-2",
    }),
  ],
  execution_allowed: false,
  live_https_runtime_activated: false,
  ops_live_https_authorized: false,
  estimated_requests_are_planning_only: true,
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
    assert.equal(canRunOwnerCommands(value), false);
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
    assert.equal(plan.estimated_requests_are_planning_only, true);
    assert.match(plan.estimated_requests_note_ko, /coverage/);
    assert.throws(
      () => parseLongHistoryPlan({ ...planFixture, total_estimated_request_count: 7 }),
      /예상 요청/,
    );
  });

  it("rejects plan missing a pilot instrument or duplicate keys", () => {
    assert.throws(
      () => parseLongHistoryPlan({
        ...planFixture,
        instrument_keys: ["KR:005930", "KR:005930"],
        instruments: [
          planFixture.instruments[0],
          { ...planFixture.instruments[0] },
        ],
      }),
      /파일럿|중복/,
    );
  });

  it("parses status and keeps coverage distinct from completion", () => {
    const status = parseLongHistoryStatus(statusFixture);
    assert.equal(status.coverage_verified, false);
    assert.equal(status.progress_availability, "READY");
    assert.equal(status.instruments[0].inserted_count, 10);
    assert.equal(status.instruments[0].unchanged_count, 2);
    assert.equal(coverageLabel(status.instruments[0]), "커버리지 미확정");
    assert.equal(formatProgressPercent(status.progress_ratio), "25.0%");
    assert.equal(formatProgressPercent(null), "—");
    assert.equal(formatWindowProgress(status.instruments[0]), "조회 구간(window) 1/4");
    assert.equal(formatInsertCounts(status.instruments[0]), "신규 저장 10 · 동일 유지 2");
  });

  it("validates empty and terminal status consistency", () => {
    const empty = parseLongHistoryStatus({
      ...statusFixture,
      has_job: false,
      progress_availability: "NO_JOB",
      job_id: null,
      approval_id: null,
      approval_scope: null,
      target_depth: null,
      state: null,
      state_label_ko: null,
      pause_reason: null,
      pause_reason_ko: null,
      progress_ratio: null,
      instruments: [],
    });
    assert.equal(empty.progress_availability, "NO_JOB");
    assert.throws(
      () => parseLongHistoryStatus({
        ...statusFixture,
        has_job: false,
        progress_availability: "NO_JOB",
      }),
      /빈 진행 상태/,
    );
    assert.throws(
      () => parseLongHistoryStatus({
        ...statusFixture,
        instruments: [instrument({ progress_ratio: "0.500000" }), statusFixture.instruments[1]],
      }),
      /진행률/,
    );
  });

  it("guards latest response races and blocks execution helper", () => {
    assert.equal(shouldApplyLongHistoryResult(3, 3, false), true);
    assert.equal(shouldApplyLongHistoryResult(2, 3, false), false);
    assert.equal(shouldApplyLongHistoryResult(3, 3, true), false);
    assert.equal(canRunOwnerCommands(null), false);
    assert.equal(canRunOwnerCommands({ execution_allowed: false }), false);
  });

  it("rejects status that claims coverage verified", () => {
    assert.throws(
      () => parseLongHistoryStatus({ ...statusFixture, coverage_verified: true }),
      /상태 형식/,
    );
  });

  it("requires next_window_index to equal windows_done", () => {
    assert.throws(
      () => parseLongHistoryStatus({
        ...statusFixture,
        instruments: [
          instrument({ next_window_index: 2, windows_done: 1 }),
          statusFixture.instruments[1],
        ],
      }),
      /다음 window/,
    );
  });

  it("rejects unknown instrument state enum", () => {
    assert.throws(
      () => parseLongHistoryStatus({
        ...statusFixture,
        instruments: [
          instrument({ state: "VALID" }),
          statusFixture.instruments[1],
        ],
      }),
      /진행 상태 값/,
    );
    assert.throws(
      () => parseLongHistoryStatus({
        ...statusFixture,
        state: "CURRENT",
      }),
      /진행 중 작업/,
    );
  });

  it("enforces processing_complete consistency with PROCESSING_COMPLETE", () => {
    assert.throws(
      () => parseLongHistoryStatus({
        ...statusFixture,
        state: "PROCESSING_COMPLETE",
        state_label_ko: "처리 완료",
        processing_complete: false,
        progress_ratio: "1.000000",
        instruments: [
          instrument({
            state: "PROCESSING_COMPLETE",
            state_label_ko: "처리 완료",
            windows_done: 4,
            next_window_index: 4,
            progress_ratio: "1.000000",
            processing_complete: true,
          }),
          instrument({
            instrument_key: "US:AAPL",
            market: "US",
            symbol: "AAPL",
            state: "PROCESSING_COMPLETE",
            state_label_ko: "처리 완료",
            windows_done: 4,
            next_window_index: 4,
            progress_ratio: "1.000000",
            processing_complete: true,
            current_attempt_id: "attempt-2",
          }),
        ],
      }),
      /처리 완료 플래그/,
    );
    assert.throws(
      () => parseLongHistoryStatus({
        ...statusFixture,
        instruments: [
          instrument({
            state: "PROCESSING_COMPLETE",
            state_label_ko: "처리 완료",
            windows_done: 4,
            next_window_index: 4,
            progress_ratio: "1.000000",
            processing_complete: false,
          }),
          statusFixture.instruments[1],
        ],
      }),
      /처리 완료 플래그/,
    );
    const complete = parseLongHistoryStatus({
      ...statusFixture,
      state: "PROCESSING_COMPLETE",
      state_label_ko: "처리 완료",
      pause_reason: null,
      pause_reason_ko: null,
      processing_complete: true,
      progress_ratio: "1.000000",
      instruments: [
        instrument({
          state: "PROCESSING_COMPLETE",
          state_label_ko: "처리 완료",
          windows_done: 4,
          next_window_index: 4,
          progress_ratio: "1.000000",
          processing_complete: true,
          last_pause_reason: null,
          last_pause_reason_ko: null,
        }),
        instrument({
          instrument_key: "US:AAPL",
          market: "US",
          symbol: "AAPL",
          state: "PROCESSING_COMPLETE",
          state_label_ko: "처리 완료",
          windows_done: 4,
          next_window_index: 4,
          progress_ratio: "1.000000",
          processing_complete: true,
          current_attempt_id: "attempt-2",
          last_pause_reason: null,
          last_pause_reason_ko: null,
        }),
      ],
    });
    assert.equal(complete.processing_complete, true);
    assert.equal(complete.instruments[0].next_window_index, 4);
  });
});
