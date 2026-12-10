import { checkReferenceConflict, parseReferenceHistory, type ReferenceHistory, type ReferenceHistoryDays } from "./realPortfolioApi.ts";

export const numericFields = [
  "sma5", "sma20", "sma60", "ema12", "ema26", "rsi14",
  "macd", "macd_signal9", "macd_histogram", "bollinger_middle20",
  "bollinger_upper20", "bollinger_lower20", "volume_sma20", "volume_ratio20",
] as const;
export type IndicatorField = typeof numericFields[number];
export type IndicatorPoint = Record<IndicatorField, string | null> & {
  session_date: string;
  sma5_20_cross: "UP" | "DOWN" | "NONE" | null;
};
export interface ReferenceAnalysis {
  history: ReferenceHistory;
  input_rows: number;
  input_start_date: string;
  points: IndicatorPoint[];
}
function record(v: unknown): v is Record<string, unknown> {
  return v !== null && typeof v === "object" && !Array.isArray(v);
}
function decimal(v: unknown): v is string {
  return typeof v === "string" && v.length <= 256 &&
    /^-?(0|[1-9]\d*)(?:\.\d+)?$/.test(v) && Number.isFinite(Number(v));
}
export function parseReferenceAnalysis(raw: unknown, id: string,
  currency: "KRW" | "USD", days: ReferenceHistoryDays): ReferenceAnalysis {
  const fail = (): never => { throw new Error("참고 기술적 지표 응답이 올바르지 않습니다."); };
  if (!record(raw) || Object.keys(raw).length !== 11 ||
      raw.policy_version !== "SIG01A_REFERENCE_V1" || raw.reference_only !== true ||
      raw.analysis_eligible !== false || raw.signal_eligible !== false ||
      raw.coverage_verified !== false || raw.finality_verified !== false ||
      raw.corporate_actions_verified !== false ||
      typeof raw.input_rows !== "number" || !Number.isInteger(raw.input_rows) ||
      raw.input_rows < 0 || raw.input_rows > 90 ||
      typeof raw.input_start_date !== "string" || !Array.isArray(raw.points)) return fail();
  const history = parseReferenceHistory(raw.history, id, currency, days);
  if (history.conflict_review_status === "REVIEW_REQUIRED") return fail();
  const start = new Date(Date.parse(history.end_date) - 89 * 86400000).toISOString().slice(0, 10);
  if (raw.input_start_date !== start || raw.input_rows < history.stored_rows ||
      (days === 90 && raw.input_rows !== history.stored_rows) ||
      raw.points.length !== history.bars.length) return fail();
  const points = raw.points.map((p, i) => {
    if (!record(p) || Object.keys(p).length !== numericFields.length + 2 ||
        p.session_date !== history.bars[i].session_date ||
        ![null, "UP", "DOWN", "NONE"].includes(p.sma5_20_cross as string | null)) return fail();
    for (const key of numericFields) {
      const v = p[key];
      if (v === null) continue;
      if (!decimal(v)) return fail();
      if (!["macd", "macd_signal9", "macd_histogram", "bollinger_lower20"].includes(key)
          && Number(v) < 0) return fail();
      if (key === "rsi14" && Number(v) > 100) return fail();
    }
    return p as unknown as IndicatorPoint;
  });
  return { history, input_rows: raw.input_rows, input_start_date: start, points };
}
async function get(path: string, signal?: AbortSignal): Promise<unknown> {
  const r = await fetch("/api/v1/" + path, {
    method: "GET", credentials: "same-origin", cache: "no-store",
    headers: { Accept: "application/json" }, signal,
  });
  if (!r.ok) await checkReferenceConflict(r);
  if (!r.ok) throw new Error(r.status === 401 ? "세션이 만료됐습니다. 다시 로그인하세요." :
    "참고 기술적 지표 조회 실패 (HTTP " + r.status + ")");
  return r.json();
}
export async function loadIndicatorCapability(signal?: AbortSignal): Promise<boolean> {
  const raw = await get("market-data/indicator-capabilities", signal);
  if (!record(raw) || Object.keys(raw).length !== 1 ||
      typeof raw.reference_indicators_enabled !== "boolean") throw new Error("지표 기능 상태 확인 실패");
  return raw.reference_indicators_enabled;
}
export async function loadReferenceAnalysis(id: string, currency: "KRW" | "USD",
  days: ReferenceHistoryDays, signal?: AbortSignal): Promise<ReferenceAnalysis> {
  return parseReferenceAnalysis(await get("tracked/" + encodeURIComponent(id) +
    "/reference-indicators?days=" + days, signal), id, currency, days);
}
// Plotting only: truncate at 8 fractional digits, preserving sign and exact integer part.
export function indicatorUnits(value: string): bigint {
  const negative = value.startsWith("-");
  const [whole, fraction = ""] = (negative ? value.slice(1) : value).split(".");
  const units = BigInt(whole) * 100000000n + BigInt(fraction.slice(0, 8).padEnd(8, "0"));
  return negative ? -units : units;
}
