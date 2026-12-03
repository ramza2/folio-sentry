/** MD08D owner long-history management client — no KIS from browser. */

export type PilotInstrumentKey = "KR:005930" | "US:AAPL";
export type OwnerCommand =
  | "plan-create"
  | "start"
  | "pause"
  | "resume"
  | "recover"
  | "cancel";
export type ProgressAvailability = "READY" | "NO_JOB";

export interface LongHistoryCapability {
  long_history_management_enabled: boolean;
  collector_enabled: boolean;
  ops_live_https_authorized: boolean;
  live_https_runtime_activated: false;
  execution_allowed: false;
  pilot_scope: "PILOT_1Y_005930_AAPL";
  pilot_instruments: [PilotInstrumentKey, PilotInstrumentKey];
  planning_window_estimate_per_instrument: 4;
  block_reason: string | null;
  block_reason_ko: string | null;
  reference_only: true;
  trade_signal: null;
  alert_allowed: false;
  policy_version: "MD08D_OWNER_MANAGEMENT_V1";
}

export interface InstrumentPlanPreview {
  instrument_key: PilotInstrumentKey;
  window_count: number;
  estimated_request_count: number;
}

export interface LongHistoryPlanPreview {
  approval_id: string;
  scope: "PILOT_1Y_005930_AAPL";
  target_end: string;
  instrument_keys: [PilotInstrumentKey, PilotInstrumentKey];
  instruments: [InstrumentPlanPreview, InstrumentPlanPreview];
  total_estimated_request_count: number;
  planning_window_estimate_per_instrument: 4;
  estimated_requests_are_planning_only: true;
  estimated_requests_note_ko: string;
  durable_job_created: false;
  coverage_verified: false;
  history_end_proven: false;
  reference_only: true;
  trade_signal: null;
  alert_allowed: false;
  policy_version: "MD08D_OWNER_MANAGEMENT_V1";
}

export interface InstrumentProgress {
  instrument_key: PilotInstrumentKey;
  market: "KR" | "US";
  symbol: string;
  state: string;
  target_start: string;
  target_end: string;
  window_count: number;
  windows_done: number;
  next_window_index: number;
  progress_ratio: string;
  inserted_count: number;
  unchanged_count: number;
  conflict_count: number;
  unverified_coverage: boolean;
  coverage_verified: false;
  history_end_proven: false;
  processing_complete: boolean;
  current_attempt_id: string;
  last_pause_reason: string | null;
  last_pause_reason_ko: string | null;
  state_label_ko: string;
}

export interface LongHistoryStatus {
  has_job: boolean;
  progress_availability: ProgressAvailability;
  job_id: string | null;
  approval_id: string | null;
  approval_scope: string | null;
  target_depth: string | null;
  state: string | null;
  state_label_ko: string | null;
  pause_reason: string | null;
  pause_reason_ko: string | null;
  processing_complete: boolean;
  coverage_verified: false;
  history_end_proven: false;
  progress_ratio: string | null;
  instruments: InstrumentProgress[];
  execution_allowed: false;
  live_https_runtime_activated: false;
  ops_live_https_authorized: boolean;
  estimated_requests_are_planning_only: true;
  block_reason: string | null;
  block_reason_ko: string | null;
  reference_only: true;
  trade_signal: null;
  alert_allowed: false;
  policy_version: "MD08D_OWNER_MANAGEMENT_V1";
}

const DATE = /^\d{4}-\d{2}-\d{2}$/;
const RATIO = /^(0|1)(?:\.\d{1,6})?$/;
const PILOT_KEYS: PilotInstrumentKey[] = ["KR:005930", "US:AAPL"];
const JOB_STATES = new Set([
  "PENDING",
  "RUNNING",
  "PAUSED",
  "FAILED",
  "CANCELLED",
  "PROCESSING_COMPLETE",
  "COVERAGE_UNVERIFIED_STOP",
]);
const TERMINAL = new Set([
  "FAILED", "CANCELLED", "PROCESSING_COMPLETE", "COVERAGE_UNVERIFIED_STOP",
]);
const CAPABILITY_KEYS = [
  "long_history_management_enabled",
  "collector_enabled",
  "ops_live_https_authorized",
  "live_https_runtime_activated",
  "execution_allowed",
  "pilot_scope",
  "pilot_instruments",
  "planning_window_estimate_per_instrument",
  "block_reason",
  "block_reason_ko",
  "reference_only",
  "trade_signal",
  "alert_allowed",
  "policy_version",
] as const;

function isRecord(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

function exactKeys(raw: Record<string, unknown>, keys: readonly string[]): boolean {
  return Object.keys(raw).length === keys.length &&
    keys.every((key) => Object.hasOwn(raw, key));
}

function nonNegInt(value: unknown): value is number {
  return typeof value === "number" && Number.isInteger(value) && value >= 0;
}

function parsePilotKey(value: unknown): PilotInstrumentKey {
  if (value === "KR:005930" || value === "US:AAPL") return value;
  throw new Error("파일럿 종목 키가 올바르지 않습니다.");
}

function ratioMatches(done: number, total: number, ratio: string): boolean {
  const expected = total <= 0 ? 0 : Math.min(done, total) / total;
  const actual = Number(ratio);
  return Number.isFinite(actual) && Math.abs(actual - expected) < 1e-9;
}

async function apiRequest(
  path: string,
  init: RequestInit = {},
): Promise<unknown> {
  const headers = new Headers(init.headers);
  headers.set("Accept", "application/json");
  if (init.body && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  const response = await fetch("/api/v1/" + path, {
    ...init,
    headers,
    credentials: "same-origin",
    cache: "no-store",
  });
  const raw = await response.json().catch(() => null);
  if (!response.ok) {
    const message = isRecord(raw) && isRecord(raw.error) &&
      typeof raw.error.message === "string"
      ? raw.error.message
      : "장기 일봉 수집 관리 요청에 실패했습니다.";
    throw new Error(message);
  }
  return raw;
}

export function parseLongHistoryCapability(raw: unknown): LongHistoryCapability {
  if (!isRecord(raw) || !exactKeys(raw, CAPABILITY_KEYS) ||
      typeof raw.long_history_management_enabled !== "boolean" ||
      typeof raw.collector_enabled !== "boolean" ||
      typeof raw.ops_live_https_authorized !== "boolean" ||
      raw.live_https_runtime_activated !== false ||
      raw.execution_allowed !== false ||
      raw.pilot_scope !== "PILOT_1Y_005930_AAPL" ||
      !Array.isArray(raw.pilot_instruments) ||
      raw.pilot_instruments.length !== 2 ||
      raw.pilot_instruments[0] !== "KR:005930" ||
      raw.pilot_instruments[1] !== "US:AAPL" ||
      raw.planning_window_estimate_per_instrument !== 4 ||
      (raw.block_reason !== null && typeof raw.block_reason !== "string") ||
      (raw.block_reason_ko !== null && typeof raw.block_reason_ko !== "string") ||
      raw.reference_only !== true ||
      raw.trade_signal !== null ||
      raw.alert_allowed !== false ||
      raw.policy_version !== "MD08D_OWNER_MANAGEMENT_V1") {
    throw new Error("장기 일봉 수집 기능 상태 형식이 올바르지 않습니다.");
  }
  return raw as unknown as LongHistoryCapability;
}

function parseInstrumentPlan(raw: unknown): InstrumentPlanPreview {
  if (!isRecord(raw) ||
      Object.keys(raw).length !== 3 ||
      !nonNegInt(raw.window_count) ||
      !nonNegInt(raw.estimated_request_count) ||
      raw.estimated_request_count !== raw.window_count) {
    throw new Error("계획 미리보기 종목 형식이 올바르지 않습니다.");
  }
  return {
    instrument_key: parsePilotKey(raw.instrument_key),
    window_count: raw.window_count,
    estimated_request_count: raw.estimated_request_count,
  };
}

export function parseLongHistoryPlan(raw: unknown): LongHistoryPlanPreview {
  if (!isRecord(raw) ||
      typeof raw.approval_id !== "string" ||
      raw.scope !== "PILOT_1Y_005930_AAPL" ||
      typeof raw.target_end !== "string" ||
      !DATE.test(raw.target_end) ||
      !Array.isArray(raw.instrument_keys) ||
      raw.instrument_keys.length !== 2 ||
      !Array.isArray(raw.instruments) ||
      raw.instruments.length !== 2 ||
      !nonNegInt(raw.total_estimated_request_count) ||
      raw.planning_window_estimate_per_instrument !== 4 ||
      raw.estimated_requests_are_planning_only !== true ||
      typeof raw.estimated_requests_note_ko !== "string" ||
      raw.durable_job_created !== false ||
      raw.coverage_verified !== false ||
      raw.history_end_proven !== false ||
      raw.reference_only !== true ||
      raw.trade_signal !== null ||
      raw.alert_allowed !== false ||
      raw.policy_version !== "MD08D_OWNER_MANAGEMENT_V1") {
    throw new Error("계획 미리보기 응답 형식이 올바르지 않습니다.");
  }
  const keys = raw.instrument_keys.map(parsePilotKey) as [
    PilotInstrumentKey,
    PilotInstrumentKey,
  ];
  if (new Set(keys).size !== 2 ||
      !PILOT_KEYS.every((key) => keys.includes(key))) {
    throw new Error("계획 미리보기에 파일럿 두 종목이 모두 필요합니다.");
  }
  const instruments = raw.instruments.map(parseInstrumentPlan) as [
    InstrumentPlanPreview,
    InstrumentPlanPreview,
  ];
  if (new Set(instruments.map((row) => row.instrument_key)).size !== 2) {
    throw new Error("계획 미리보기 종목 키가 중복되었습니다.");
  }
  if (!PILOT_KEYS.every((key) =>
    instruments.some((row) => row.instrument_key === key))) {
    throw new Error("계획 미리보기에 파일럿 두 종목이 모두 필요합니다.");
  }
  const total = instruments.reduce((sum, row) => sum + row.estimated_request_count, 0);
  if (total !== raw.total_estimated_request_count) {
    throw new Error("예상 요청 수 합계가 일치하지 않습니다.");
  }
  return {
    ...(raw as unknown as LongHistoryPlanPreview),
    instrument_keys: keys,
    instruments,
  };
}

function parseInstrumentProgress(raw: unknown): InstrumentProgress {
  if (!isRecord(raw) ||
      typeof raw.state !== "string" ||
      typeof raw.target_start !== "string" ||
      !DATE.test(raw.target_start) ||
      typeof raw.target_end !== "string" ||
      !DATE.test(raw.target_end) ||
      !nonNegInt(raw.window_count) ||
      !nonNegInt(raw.windows_done) ||
      !nonNegInt(raw.next_window_index) ||
      typeof raw.progress_ratio !== "string" ||
      !RATIO.test(raw.progress_ratio) ||
      !nonNegInt(raw.inserted_count) ||
      !nonNegInt(raw.unchanged_count) ||
      !nonNegInt(raw.conflict_count) ||
      typeof raw.unverified_coverage !== "boolean" ||
      raw.coverage_verified !== false ||
      raw.history_end_proven !== false ||
      typeof raw.processing_complete !== "boolean" ||
      typeof raw.current_attempt_id !== "string" ||
      (raw.last_pause_reason !== null && typeof raw.last_pause_reason !== "string") ||
      (raw.last_pause_reason_ko !== null && typeof raw.last_pause_reason_ko !== "string") ||
      typeof raw.state_label_ko !== "string") {
    throw new Error("진행 상태 종목 형식이 올바르지 않습니다.");
  }
  const key = parsePilotKey(raw.instrument_key);
  const market = key.startsWith("KR:") ? "KR" : "US";
  const symbol = key.slice(3);
  if (raw.market !== market || raw.symbol !== symbol) {
    throw new Error("진행 상태 종목 식별자가 일치하지 않습니다.");
  }
  if (raw.target_start > raw.target_end) {
    throw new Error("진행 상태 날짜 범위가 올바르지 않습니다.");
  }
  if (!JOB_STATES.has(raw.state)) {
    throw new Error("진행 상태 값이 올바르지 않습니다.");
  }
  if (raw.windows_done > raw.window_count) {
    throw new Error("완료 window 수가 전체 window 수를 초과합니다.");
  }
  if (raw.next_window_index !== raw.windows_done) {
    throw new Error("다음 window 인덱스와 완료 window 수가 일치하지 않습니다.");
  }
  if (raw.next_window_index > raw.window_count) {
    throw new Error("다음 window 인덱스가 올바르지 않습니다.");
  }
  if (raw.processing_complete !== (raw.state === "PROCESSING_COMPLETE")) {
    throw new Error("처리 완료 플래그가 상태와 일치하지 않습니다.");
  }
  if (raw.state === "PROCESSING_COMPLETE" &&
      (raw.windows_done !== raw.window_count || raw.next_window_index !== raw.window_count)) {
    throw new Error("처리 완료 상태의 window 진행이 일치하지 않습니다.");
  }
  if (TERMINAL.has(raw.state) && raw.state !== "PROCESSING_COMPLETE" && raw.processing_complete) {
    throw new Error("종료 상태의 처리 완료 플래그가 올바르지 않습니다.");
  }
  if (!ratioMatches(raw.windows_done, raw.window_count, raw.progress_ratio)) {
    throw new Error("진행률과 window 수가 일치하지 않습니다.");
  }
  return {
    instrument_key: key,
    market,
    symbol,
    state: raw.state,
    target_start: raw.target_start,
    target_end: raw.target_end,
    window_count: raw.window_count,
    windows_done: raw.windows_done,
    next_window_index: raw.next_window_index,
    progress_ratio: raw.progress_ratio,
    inserted_count: raw.inserted_count,
    unchanged_count: raw.unchanged_count,
    conflict_count: raw.conflict_count,
    unverified_coverage: raw.unverified_coverage,
    coverage_verified: false,
    history_end_proven: false,
    processing_complete: raw.processing_complete,
    current_attempt_id: raw.current_attempt_id,
    last_pause_reason: raw.last_pause_reason,
    last_pause_reason_ko: raw.last_pause_reason_ko,
    state_label_ko: raw.state_label_ko,
  };
}

export function parseLongHistoryStatus(raw: unknown): LongHistoryStatus {
  if (!isRecord(raw) ||
      typeof raw.has_job !== "boolean" ||
      (raw.progress_availability !== "READY" && raw.progress_availability !== "NO_JOB") ||
      (raw.job_id !== null && typeof raw.job_id !== "string") ||
      (raw.approval_id !== null && typeof raw.approval_id !== "string") ||
      (raw.approval_scope !== null && typeof raw.approval_scope !== "string") ||
      (raw.target_depth !== null && typeof raw.target_depth !== "string") ||
      (raw.state !== null && typeof raw.state !== "string") ||
      (raw.state_label_ko !== null && typeof raw.state_label_ko !== "string") ||
      (raw.pause_reason !== null && typeof raw.pause_reason !== "string") ||
      (raw.pause_reason_ko !== null && typeof raw.pause_reason_ko !== "string") ||
      typeof raw.processing_complete !== "boolean" ||
      raw.coverage_verified !== false ||
      raw.history_end_proven !== false ||
      (raw.progress_ratio !== null &&
        (typeof raw.progress_ratio !== "string" || !RATIO.test(raw.progress_ratio))) ||
      !Array.isArray(raw.instruments) ||
      raw.execution_allowed !== false ||
      raw.live_https_runtime_activated !== false ||
      typeof raw.ops_live_https_authorized !== "boolean" ||
      raw.estimated_requests_are_planning_only !== true ||
      (raw.block_reason !== null && typeof raw.block_reason !== "string") ||
      (raw.block_reason_ko !== null && typeof raw.block_reason_ko !== "string") ||
      raw.reference_only !== true ||
      raw.trade_signal !== null ||
      raw.alert_allowed !== false ||
      raw.policy_version !== "MD08D_OWNER_MANAGEMENT_V1") {
    throw new Error("장기 일봉 수집 상태 형식이 올바르지 않습니다.");
  }

  if (raw.progress_availability === "NO_JOB") {
    if (raw.has_job !== false ||
        raw.job_id !== null ||
        raw.instruments.length !== 0 ||
        raw.progress_ratio !== null ||
        raw.state !== null) {
      throw new Error("빈 진행 상태 응답이 일관되지 않습니다.");
    }
    return raw as unknown as LongHistoryStatus;
  }

  if (raw.has_job !== true ||
      typeof raw.job_id !== "string" ||
      typeof raw.approval_id !== "string" ||
      typeof raw.state !== "string" ||
      !JOB_STATES.has(raw.state) ||
      raw.instruments.length !== 2) {
    throw new Error("진행 중 작업 응답이 일관되지 않습니다.");
  }
  if (raw.processing_complete !== (raw.state === "PROCESSING_COMPLETE")) {
    throw new Error("작업 처리 완료 플래그가 상태와 일치하지 않습니다.");
  }
  const instruments = raw.instruments.map(parseInstrumentProgress);
  if (new Set(instruments.map((row) => row.instrument_key)).size !== 2) {
    throw new Error("진행 상태 종목 키가 중복되었습니다.");
  }
  if (!PILOT_KEYS.every((key) =>
    instruments.some((row) => row.instrument_key === key))) {
    throw new Error("진행 상태에 파일럿 두 종목이 모두 필요합니다.");
  }
  const totalWindows = instruments.reduce((sum, row) => sum + row.window_count, 0);
  const doneWindows = instruments.reduce((sum, row) => sum + row.windows_done, 0);
  if (typeof raw.progress_ratio !== "string" ||
      !ratioMatches(doneWindows, totalWindows, raw.progress_ratio)) {
    throw new Error("전체 진행률과 window 수가 일치하지 않습니다.");
  }
  return {
    ...(raw as unknown as LongHistoryStatus),
    instruments,
  };
}

export async function loadLongHistoryCapability(
  signal?: AbortSignal,
): Promise<LongHistoryCapability> {
  const raw = await apiRequest("market-data/long-history-capabilities", { signal });
  return parseLongHistoryCapability(raw);
}

export async function loadLongHistoryPlan(
  approvalId: string,
  targetEnd: string,
  signal?: AbortSignal,
): Promise<LongHistoryPlanPreview> {
  if (!approvalId || !DATE.test(targetEnd)) {
    throw new Error("승인 ID 또는 목표 종료일이 올바르지 않습니다.");
  }
  const query = new URLSearchParams({
    approval_id: approvalId,
    target_end: targetEnd,
  });
  const raw = await apiRequest(
    "market-data/long-history-plan?" + query.toString(),
    { signal },
  );
  return parseLongHistoryPlan(raw);
}

export async function loadLongHistoryStatus(
  signal?: AbortSignal,
): Promise<LongHistoryStatus> {
  const raw = await apiRequest("market-data/long-history-status", { signal });
  return parseLongHistoryStatus(raw);
}

export function canRunOwnerCommands(
  capability: { execution_allowed: boolean } | null,
): boolean {
  return capability !== null && capability.execution_allowed === true;
}

export async function postLongHistoryCommand(
  csrf: string,
  body: {
    command: OwnerCommand;
    confirm_owner_command: true;
    approval_id: string;
    job_id?: string | null;
    attempt_id?: string | null;
    instrument_key?: string | null;
    target_end?: string | null;
    reason?: string | null;
  },
  options: { executionAllowed: boolean },
): Promise<never> {
  if (!options.executionAllowed) {
    throw new Error("실행이 허용되지 않아 명령을 보내지 않았습니다.");
  }
  if (!csrf || csrf.length < 32) throw new Error("유효한 인증 세션이 필요합니다.");
  await apiRequest("market-data/long-history/commands", {
    method: "POST",
    headers: { "X-CSRF-Token": csrf },
    body: JSON.stringify(body),
  });
  throw new Error("서버가 실행 명령을 수락했습니다. 활성화 전 차단 계약 위반입니다.");
}

/** Latest-response race guard for status/plan loads. */
export function shouldApplyLongHistoryResult(
  requestId: number,
  latestId: number,
  aborted: boolean,
): boolean {
  return !aborted && requestId === latestId;
}

export function formatProgressPercent(ratio: string | null): string {
  if (ratio === null) return "—";
  const value = Number(ratio);
  if (!Number.isFinite(value) || value < 0) return "—";
  return `${(Math.min(value, 1) * 100).toFixed(1)}%`;
}

export function coverageLabel(row: {
  unverified_coverage: boolean;
  coverage_verified: false;
  processing_complete: boolean;
}): string {
  if (row.coverage_verified !== false) return "커버리지 표시 오류";
  if (row.unverified_coverage) return "커버리지 미확정";
  if (row.processing_complete) return "처리 완료 · 커버리지 미확정";
  return "커버리지 미확정(진행 중)";
}

export function formatWindowProgress(row: InstrumentProgress): string {
  return `조회 구간(window) ${row.windows_done}/${row.window_count}`;
}

export function formatInsertCounts(row: InstrumentProgress): string {
  return `신규 저장 ${row.inserted_count} · 동일 유지 ${row.unchanged_count}` +
    (row.conflict_count > 0 ? ` · 충돌 ${row.conflict_count}` : "");
}
