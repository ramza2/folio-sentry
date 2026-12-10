import { checkReferenceConflict } from "./realPortfolioApi.ts";

export type AssessmentStatus =
  | "UPWARD_BIAS"
  | "DOWNWARD_BIAS"
  | "MIXED"
  | "INSUFFICIENT_DATA"
  | "STALE_REFERENCE";
export type ReasonDirection = "UP" | "DOWN" | "NEUTRAL";
export interface AssessmentReason {
  code: string;
  direction: ReasonDirection;
  weight: number;
  family: string;
}
export interface ReferenceAssessment {
  tracked_id: string;
  status: AssessmentStatus;
  session_date: string | null;
  end_date: string;
  input_rows: number;
  input_start_date: string;
  up_score: number | null;
  down_score: number | null;
  reasons: AssessmentReason[];
  cautions: string[];
  blockers: string[];
}

const STATUSES = new Set<AssessmentStatus>([
  "UPWARD_BIAS", "DOWNWARD_BIAS", "MIXED", "INSUFFICIENT_DATA", "STALE_REFERENCE",
]);
const DATE = /^\d{4}-\d{2}-\d{2}$/;
const THRESHOLD = 4;
const POLICY_REASONS: Record<string, Omit<AssessmentReason, "code">> = {
  MA_BULLISH_ALIGNMENT: { direction: "UP", weight: 2, family: "TREND" },
  MA_BEARISH_ALIGNMENT: { direction: "DOWN", weight: 2, family: "TREND" },
  MA_NO_STRICT_ALIGNMENT: { direction: "NEUTRAL", weight: 0, family: "TREND" },
  MA5_20_UP_CROSS: { direction: "UP", weight: 2, family: "TREND" },
  MA5_20_DOWN_CROSS: { direction: "DOWN", weight: 2, family: "TREND" },
  MACD_ABOVE_SIGNAL: { direction: "UP", weight: 1, family: "MOMENTUM" },
  MACD_BELOW_SIGNAL: { direction: "DOWN", weight: 1, family: "MOMENTUM" },
  RSI_UPPER_MID_RANGE: { direction: "UP", weight: 1, family: "MOMENTUM" },
  RSI_LOWER_MID_RANGE: { direction: "DOWN", weight: 1, family: "MOMENTUM" },
  CLOSE_ABOVE_BOLLINGER_MIDDLE: { direction: "UP", weight: 1, family: "PRICE_POSITION" },
  CLOSE_BELOW_BOLLINGER_MIDDLE: { direction: "DOWN", weight: 1, family: "PRICE_POSITION" },
  HIGH_VOLUME_UP_CLOSE: { direction: "UP", weight: 1, family: "VOLUME" },
  HIGH_VOLUME_DOWN_CLOSE: { direction: "DOWN", weight: 1, family: "VOLUME" },
};
const CAUTION_CODES = new Set(["RSI_HIGH", "RSI_LOW", "CLOSE_ABOVE_BOLLINGER", "CLOSE_BELOW_BOLLINGER"]);

function record(v: unknown): v is Record<string, unknown> {
  return v !== null && typeof v === "object" && !Array.isArray(v);
}
function nonNegInt(v: unknown, max: number): v is number {
  return typeof v === "number" && Number.isInteger(v) && v >= 0 && v <= max;
}
export function isoDate(v: unknown): v is string {
  if (typeof v !== "string" || !DATE.test(v)) return false;
  const [year, month, day] = v.split("-").map(Number);
  const dt = new Date(Date.UTC(year, month - 1, day));
  return dt.getUTCFullYear() === year && dt.getUTCMonth() === month - 1 && dt.getUTCDate() === day;
}

export function scoresVisible(status: AssessmentStatus): boolean {
  return status === "UPWARD_BIAS" || status === "DOWNWARD_BIAS" || status === "MIXED";
}

export function statusLabel(status: AssessmentStatus): string {
  switch (status) {
    case "UPWARD_BIAS": return "상승 편향(참고)";
    case "DOWNWARD_BIAS": return "하락 편향(참고)";
    case "MIXED": return "혼재(참고)";
    case "INSUFFICIENT_DATA": return "데이터 부족";
    case "STALE_REFERENCE": return "참고 데이터 오래됨";
  }
}

export function reasonLabel(code: string): string {
  switch (code) {
    case "MA_BULLISH_ALIGNMENT": return "이동평균 정배열";
    case "MA_BEARISH_ALIGNMENT": return "이동평균 역배열";
    case "MA_NO_STRICT_ALIGNMENT": return "이동평균 정렬 없음";
    case "MA5_20_UP_CROSS": return "MA5/20 상향 교차";
    case "MA5_20_DOWN_CROSS": return "MA5/20 하향 교차";
    case "MACD_ABOVE_SIGNAL": return "MACD 시그널 상회";
    case "MACD_BELOW_SIGNAL": return "MACD 시그널 하회";
    case "RSI_UPPER_MID_RANGE": return "RSI 중상단";
    case "RSI_LOWER_MID_RANGE": return "RSI 중단하";
    case "CLOSE_ABOVE_BOLLINGER_MIDDLE": return "종가 볼린저 중앙 상회";
    case "CLOSE_BELOW_BOLLINGER_MIDDLE": return "종가 볼린저 중앙 하회";
    case "HIGH_VOLUME_UP_CLOSE": return "고거래량 상승 종가";
    case "HIGH_VOLUME_DOWN_CLOSE": return "고거래량 하락 종가";
    default: return code;
  }
}

export function cautionLabel(code: string): string {
  switch (code) {
    case "RSI_HIGH": return "RSI 과열 구간";
    case "RSI_LOW": return "RSI 과매도 구간";
    case "CLOSE_ABOVE_BOLLINGER": return "종가 볼린저 상단 이탈";
    case "CLOSE_BELOW_BOLLINGER": return "종가 볼린저 하단 이탈";
    default: return code;
  }
}

function directionalBias(
  up: number, down: number, reasons: AssessmentReason[], direction: "UP" | "DOWN",
): boolean {
  const lead = direction === "UP" ? up - down : down - up;
  const score = direction === "UP" ? up : down;
  const families = new Set(
    reasons.filter((reason) => reason.direction === direction && reason.weight > 0)
      .map((reason) => reason.family),
  );
  return score >= THRESHOLD && lead >= 2 && families.size >= 2;
}

export function parseReferenceAssessment(raw: unknown, id: string): ReferenceAssessment {
  const fail = (): never => { throw new Error("참고 추세 평가 응답이 올바르지 않습니다."); };
  if (!record(raw) || Object.keys(raw).length !== 20 ||
      raw.tracked_id !== id ||
      raw.policy_version !== "SIG02A_REFERENCE_V1" ||
      raw.reference_only !== true ||
      raw.analysis_eligible !== false ||
      raw.signal_eligible !== false ||
      raw.trade_signal !== null ||
      raw.alert_allowed !== false ||
      raw.coverage_verified !== false ||
      raw.finality_verified !== false ||
      raw.corporate_actions_verified !== false ||
      typeof raw.status !== "string" || !STATUSES.has(raw.status as AssessmentStatus) ||
      !(raw.session_date === null || isoDate(raw.session_date)) ||
      !isoDate(raw.end_date) || !isoDate(raw.input_start_date) ||
      typeof raw.input_rows !== "number" || !Number.isInteger(raw.input_rows) ||
      raw.input_rows < 0 || raw.input_rows > 90 ||
      !Array.isArray(raw.reasons) || !Array.isArray(raw.cautions) ||
      !Array.isArray(raw.blockers)) return fail();

  if (raw.input_start_date > raw.end_date) return fail();
  if (raw.session_date !== null &&
      (raw.session_date < raw.input_start_date || raw.session_date > raw.end_date)) {
    return fail();
  }

  const status = raw.status as AssessmentStatus;
  const showScores = scoresVisible(status);
  if (showScores) {
    if (!nonNegInt(raw.up_score, 8) || !nonNegInt(raw.down_score, 8)) return fail();
    if (raw.session_date === null || raw.input_rows < 60) return fail();
  } else if (raw.up_score !== null || raw.down_score !== null || raw.reasons.length !== 0) {
    return fail();
  }

  const seen = new Set<string>();
  const reasons: AssessmentReason[] = raw.reasons.map((item) => {
    if (!record(item) || Object.keys(item).length !== 4 ||
        typeof item.code !== "string" || !(item.code in POLICY_REASONS) ||
        seen.has(item.code) ||
        typeof item.direction !== "string" ||
        typeof item.weight !== "number" || !Number.isInteger(item.weight) ||
        typeof item.family !== "string") {
      return fail();
    }
    const expected = POLICY_REASONS[item.code];
    if (item.direction !== expected.direction || item.weight !== expected.weight ||
        item.family !== expected.family) {
      return fail();
    }
    seen.add(item.code);
    return {
      code: item.code,
      direction: item.direction as ReasonDirection,
      weight: item.weight,
      family: item.family,
    };
  });

  if (showScores) {
    const up = reasons.filter((reason) => reason.direction === "UP")
      .reduce((sum, reason) => sum + reason.weight, 0);
    const down = reasons.filter((reason) => reason.direction === "DOWN")
      .reduce((sum, reason) => sum + reason.weight, 0);
    if (raw.up_score !== up || raw.down_score !== down) return fail();
    const upward = directionalBias(up, down, reasons, "UP");
    const downward = directionalBias(up, down, reasons, "DOWN");
    if (status === "UPWARD_BIAS" && !upward) return fail();
    if (status === "DOWNWARD_BIAS" && !downward) return fail();
    if (status === "MIXED" && (upward || downward)) return fail();
  }

  const strings = (values: unknown[], allowed?: Set<string>): string[] => values.map((value) => {
    if (typeof value !== "string" || value.length === 0 || value.length > 64) return fail();
    if (allowed && !allowed.has(value)) return fail();
    return value;
  });

  return {
    tracked_id: id,
    status,
    session_date: raw.session_date as string | null,
    end_date: raw.end_date,
    input_rows: raw.input_rows,
    input_start_date: raw.input_start_date,
    up_score: showScores ? raw.up_score as number : null,
    down_score: showScores ? raw.down_score as number : null,
    reasons,
    cautions: strings(raw.cautions, CAUTION_CODES),
    blockers: strings(raw.blockers),
  };
}

async function get(path: string, signal?: AbortSignal): Promise<unknown> {
  const r = await fetch("/api/v1/" + path, {
    method: "GET", credentials: "same-origin", cache: "no-store",
    headers: { Accept: "application/json" }, signal,
  });
  if (!r.ok) await checkReferenceConflict(r);
  if (!r.ok) throw new Error(r.status === 401 ? "세션이 만료됐습니다. 다시 로그인하세요." :
    "참고 추세 평가 조회 실패 (HTTP " + r.status + ")");
  return r.json();
}

export async function loadAssessmentCapability(signal?: AbortSignal): Promise<boolean> {
  const raw = await get("market-data/assessment-capabilities", signal);
  if (!record(raw) || Object.keys(raw).length !== 1 ||
      typeof raw.reference_assessment_enabled !== "boolean") {
    throw new Error("추세 평가 기능 상태 확인 실패");
  }
  return raw.reference_assessment_enabled;
}

export async function loadReferenceAssessment(
  id: string, signal?: AbortSignal,
): Promise<ReferenceAssessment> {
  return parseReferenceAssessment(
    await get("tracked/" + encodeURIComponent(id) + "/reference-assessment", signal),
    id,
  );
}
