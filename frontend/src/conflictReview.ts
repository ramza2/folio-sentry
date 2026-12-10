/** MD06 owner conflict review. No price input, provider calls or implicit retry. */
import { priceUnits } from "./realPortfolioApi.ts";

export const FIELDS = ["open", "high", "low", "close", "volume"] as const;
export type PriceField = typeof FIELDS[number];
export type Decision = "KEEP_EXISTING" | "CORRECTED";
export type ReviewState = "PENDING" | Decision;
export type Prices = Record<PriceField, string>;
export interface Capability {
  conflict_review_enabled: boolean;
  resolution_allowed: boolean;
  live_resolution_activated: boolean;
  approval_ttl_seconds: number;
  reference_only: true;
}
export interface Conflict {
  conflict_id: string; price_bar_id: string; instrument_id: string;
  tracked_id: string | null; market: "KR" | "US"; symbol: string;
  currency: "KRW" | "USD"; session_date: string; state: ReviewState; active: boolean;
  old: Prices; incoming: Prices; current: Prices;
  old_fetched_at: string; incoming_fetched_at: string; current_fetched_at: string;
  detected_at: string; different_fields: string[]; baseline_matches: boolean;
  review_candidate: boolean; snapshot_sha256: string;
  resolution: null | { approval_id: string; decision: Decision; evidence_sha256: string; resolved_at: string };
  reference_only: true; quality_status: "PARTIAL"; is_final: false;
  trade_signal: null; alert_allowed: false;
}
export interface Filters { instrument_id: string; session_date: string; state: "" | ReviewState }
export interface Summary { counts: Record<ReviewState, number>; total: number; reference_only: true }
export interface Page { items: Conflict[]; limit: number; offset: number; has_more: boolean; reference_only: true }
export interface Approval {
  approval_id: string; conflict_id: string; decision: Decision; snapshot_sha256: string;
  evidence_sha256: string; expires_in_seconds: number; reference_only: true;
}
export interface Receipt {
  conflict_id: string; state: Decision; approval_id: string; evidence_sha256: string;
  reference_only: true; trade_signal: null; alert_allowed: false;
}
const ROOT = "/api/v1/market-data/";
export const PAGE_SIZE = 20;
export const MAX_OFFSET = 10000;
const fail = (): never => { throw new Error("시세 충돌 응답 검증에 실패했습니다."); };
function record(v: unknown): v is Record<string, unknown> {
  return v !== null && typeof v === "object" && !Array.isArray(v);
}
function exact(v: unknown, keys: readonly string[]): v is Record<string, unknown> {
  return record(v) && Object.keys(v).length === keys.length && keys.every(k => Object.hasOwn(v,k));
}
function uuid(v: unknown): v is string {
  return typeof v === "string" && /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/.test(v)
    && v !== "00000000-0000-0000-0000-000000000000";
}
function digest(v: unknown): v is string {
  return typeof v === "string" && /^[0-9a-f]{64}$/.test(v) && v !== "0".repeat(64);
}
function date(v: unknown): v is string {
  return typeof v === "string" && /^\d{4}-\d{2}-\d{2}$/.test(v)
    && Number.isFinite(Date.parse(v)) && new Date(v).toISOString().slice(0,10) === v;
}
function stamp(v: unknown): v is string {
  return typeof v === "string" && /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?\+00:00$/.test(v)
    && date(v.slice(0,10)) && Number.isFinite(Date.parse(v));
}
// Server serializes all timestamps in UTC with microsecond precision.
function micros(v: string): bigint {
  const base = v.slice(0,19) + "+00:00";
  const fraction = v.slice(19,-6).replace(/^\./,"").padEnd(6,"0");
  return BigInt(Date.parse(base))*1000n + BigInt(fraction || "0");
}
function count(v: unknown): v is number {
  return typeof v === "number" && Number.isSafeInteger(v) && v >= 0;
}
function decision(v: unknown): v is Decision { return v === "KEEP_EXISTING" || v === "CORRECTED"; }
function state(v: unknown): v is ReviewState { return v === "PENDING" || decision(v); }
function prices(v: unknown): Prices {
  if (!exact(v,FIELDS)) return fail();
  for (const k of FIELDS) {
    const n=v[k];
    if (typeof n !== "string" || !(k === "volume" ? /^(0|[1-9]\d{0,27})$/ : /^(0|[1-9]\d{0,15})(?:\.\d{1,8})?$/).test(n)) return fail();
    if (k !== "volume" && priceUnits(n) <= 0n) return fail();
  }
  const p=v as unknown as Prices;
  const [o,h,l,c]=[p.open,p.high,p.low,p.close].map(priceUnits);
  if (l>o || l>c || h<o || h<c || l>h) return fail();
  return p;
}
function equalPrice(a: Prices,b: Prices,k: PriceField): boolean {
  return k === "volume" ? BigInt(a[k])===BigInt(b[k]) : priceUnits(a[k])===priceUnits(b[k]);
}
export function parseCapability(v: unknown): Capability {
  if (!exact(v,["conflict_review_enabled","resolution_allowed","live_resolution_activated","approval_ttl_seconds","reference_only"])
      || typeof v.conflict_review_enabled !== "boolean" || typeof v.resolution_allowed !== "boolean"
      || typeof v.live_resolution_activated !== "boolean" || v.approval_ttl_seconds !== 300
      || v.reference_only !== true || (v.resolution_allowed && (!v.conflict_review_enabled || !v.live_resolution_activated))) return fail();
  return v as unknown as Capability;
}
export function parseConflict(v: unknown, expectedId?: string): Conflict {
  if (!exact(v,["conflict_id","price_bar_id","instrument_id","tracked_id","market","symbol","currency","session_date",
    "state","active","old","incoming","current","old_fetched_at","incoming_fetched_at","current_fetched_at",
    "detected_at","different_fields","baseline_matches","review_candidate","resolution","reference_only",
    "quality_status","is_final","trade_signal","alert_allowed","snapshot_sha256"])
    || !uuid(v.conflict_id) || (expectedId !== undefined && expectedId !== v.conflict_id)
    || !uuid(v.price_bar_id) || !uuid(v.instrument_id) || !(v.tracked_id===null || uuid(v.tracked_id))
    || !(v.market==="KR" && v.currency==="KRW" || v.market==="US" && v.currency==="USD")
    || typeof v.symbol!=="string" || !/^[A-Z0-9.-]{1,32}$/.test(v.symbol)
    || (v.market==="KR" && !/^\d{6}$/.test(v.symbol))
    || !date(v.session_date) || !state(v.state) || typeof v.active!=="boolean"
    || !stamp(v.old_fetched_at) || !stamp(v.incoming_fetched_at) || !stamp(v.current_fetched_at) || !stamp(v.detected_at)
    || micros(v.incoming_fetched_at)<micros(v.old_fetched_at) || micros(v.detected_at)<micros(v.incoming_fetched_at)
    || !digest(v.snapshot_sha256) || v.reference_only!==true || v.quality_status!=="PARTIAL"
    || v.is_final!==false || v.trade_signal!==null || v.alert_allowed!==false) return fail();
  const old=prices(v.old), incoming=prices(v.incoming), current=prices(v.current);
  const differences=FIELDS.filter(k=>!equalPrice(old,incoming,k)).map(k=>k.toUpperCase());
  if (!differences.length || !Array.isArray(v.different_fields)
      || differences.length!==v.different_fields.length || differences.some((k,i)=>k!==(v.different_fields as unknown[])[i])) return fail();
  const matches=FIELDS.every(k=>equalPrice(old,current,k)) && micros(v.old_fetched_at)===micros(v.current_fetched_at);
  if (v.baseline_matches!==matches || v.review_candidate!==(v.state==="PENDING" && matches && v.active && v.tracked_id!==null)) return fail();
  if (v.state==="PENDING") { if (v.resolution!==null) return fail(); }
  else if (!exact(v.resolution,["approval_id","decision","evidence_sha256","resolved_at"])
    || !uuid(v.resolution.approval_id) || v.resolution.decision!==v.state
    || !digest(v.resolution.evidence_sha256) || !stamp(v.resolution.resolved_at)
    || micros(v.resolution.resolved_at)<micros(v.detected_at)) return fail();
  return v as unknown as Conflict;
}
export function parseSummary(v: unknown): Summary {
  if (!exact(v,["counts","total","reference_only"]) || v.reference_only!==true || !count(v.total)
      || !exact(v.counts,["PENDING","KEEP_EXISTING","CORRECTED"])
      || !count(v.counts.PENDING) || !count(v.counts.KEEP_EXISTING) || !count(v.counts.CORRECTED)
      || v.total!==v.counts.PENDING+v.counts.KEEP_EXISTING+v.counts.CORRECTED) return fail();
  return v as unknown as Summary;
}
export function parsePage(v: unknown, filters: Filters, offset: number): Page {
  if (!exact(v,["items","limit","offset","has_more","reference_only"]) || v.reference_only!==true
    || v.limit!==PAGE_SIZE || v.offset!==offset || typeof v.has_more!=="boolean"
    || !Array.isArray(v.items) || v.items.length>PAGE_SIZE || (v.has_more && v.items.length!==PAGE_SIZE)) return fail();
  const items=v.items.map(x=>parseConflict(x));
  const seen=new Set<string>();
  for (let i=0;i<items.length;i++) {
    const item=items[i], prior=items[i-1];
    if (seen.has(item.conflict_id) || (filters.instrument_id && item.instrument_id!==filters.instrument_id)
      || (filters.session_date && item.session_date!==filters.session_date) || (filters.state && item.state!==filters.state)
      || (prior && (micros(prior.detected_at)<micros(item.detected_at)
        || (micros(prior.detected_at)===micros(item.detected_at) && prior.conflict_id<=item.conflict_id)))) return fail();
    seen.add(item.conflict_id);
  }
  return {...v,items} as unknown as Page;
}
export function canResolve(cap: Capability | null, row: Conflict | null): boolean {
  return !!(cap?.conflict_review_enabled && cap.resolution_allowed && cap.live_resolution_activated
    && row?.review_candidate && row.state==="PENDING" && row.baseline_matches && row.active && row.tracked_id);
}
export function canConfirm(cap: Capability | null,row: Conflict | null,approval: Approval | null,
  deadline: number,now: number,confirmed: boolean): boolean {
  return canResolve(cap,row) && !!row && !!approval && approval.conflict_id===row.conflict_id
    && approval.snapshot_sha256===row.snapshot_sha256 && confirmed
    && Number.isFinite(deadline) && Number.isFinite(now) && now<deadline;
}
export function parseApproval(v: unknown,row: Conflict, choice: Decision, evidenceHash: string): Approval {
  if (!exact(v,["approval_id","conflict_id","decision","snapshot_sha256","evidence_sha256","expires_in_seconds","reference_only"])
    || !uuid(v.approval_id) || v.conflict_id!==row.conflict_id || v.decision!==choice
    || v.snapshot_sha256!==row.snapshot_sha256 || !digest(v.evidence_sha256) || v.evidence_sha256!==evidenceHash
    || v.expires_in_seconds!==300 || v.reference_only!==true) return fail();
  return v as unknown as Approval;
}
export function parseReceipt(v: unknown,a: Approval): Receipt {
  if (!exact(v,["conflict_id","state","approval_id","evidence_sha256","reference_only","trade_signal","alert_allowed"])
    || v.conflict_id!==a.conflict_id || v.state!==a.decision || v.approval_id!==a.approval_id
    || v.evidence_sha256!==a.evidence_sha256 || v.reference_only!==true
    || v.trade_signal!==null || v.alert_allowed!==false) return fail();
  return v as unknown as Receipt;
}
const ERROR_TEXT: Record<string,string> = {
  MD06_REVIEW_DISABLED:"시세 충돌 관리가 비활성화되어 있습니다.",
  MD06_REVIEW_SCHEMA_REQUIRED:"충돌 저장소가 준비되지 않았습니다.",
  MD06_REVIEW_LIVE_ACTIVATION_REQUIRED:"운영 정정은 아직 허용되지 않습니다.",
  MD06_REVIEW_APPROVAL_INVALID:"승인이 만료되었거나 사용할 수 없습니다. 상세를 다시 조회하세요.",
  MD06_REVIEW_SNAPSHOT_STALE:"시세 또는 충돌 상태가 변경되었습니다. 상세를 다시 조회하세요.",
  MD06_REVIEW_RESOLUTION_REJECTED:"정정 조건을 충족하지 않습니다. 상세를 다시 조회하세요.",
  MD06_REVIEW_APPROVAL_CAPACITY:"승인 대기 한도에 도달했습니다. 잠시 후 다시 검토하세요.",
};
async function request(path:string, signal?:AbortSignal, csrf?:string, body?:object):Promise<unknown> {
  if (body && (!csrf || csrf.length<32)) throw new Error("유효한 인증 세션이 필요합니다.");
  let response:Response;
  try { response=await fetch(ROOT+path,{
    method:body?"POST":"GET",credentials:"same-origin",cache:"no-store",signal,
    headers:{Accept:"application/json",...(body?{"X-CSRF-Token":csrf!,"Content-Type":"application/json"}:{})},
    ...(body?{body:JSON.stringify(body)}:{}),
  }); } catch { throw new Error("시세 충돌 서버에 연결할 수 없습니다."); }
  if (!response.ok) {
    if (response.status===401) throw new Error("세션이 만료됐습니다. 다시 로그인하세요.");
    if (response.status===403) throw new Error("요청 인증이 거부됐습니다.");
    let raw:unknown;
    try { raw=await response.json(); } catch { /* static fallback */ }
    const code=record(raw)&&record(raw.error)?raw.error.code:null;
    if (typeof code==="string" && Object.hasOwn(ERROR_TEXT,code)) throw new Error(ERROR_TEXT[code]);
    throw new Error("시세 충돌 요청 실패 (HTTP "+response.status+").");
  }
  try { return await response.json(); } catch { return fail(); }
}
function query(f:Filters,offset?:number):string {
  if ((f.instrument_id&&!uuid(f.instrument_id)) || (f.session_date&&!date(f.session_date))
    || (f.state&&!state(f.state))) return fail();
  const params=new URLSearchParams();
  if (f.instrument_id) params.set("instrument_id",f.instrument_id);
  if (f.session_date) params.set("session_date",f.session_date);
  if (offset!==undefined) {
    if (!count(offset)||offset>MAX_OFFSET) return fail();
    if (f.state) params.set("state",f.state);
    params.set("limit",String(PAGE_SIZE));params.set("offset",String(offset));
  }
  return params.toString();
}
export async function loadCapability(signal?:AbortSignal) { return parseCapability(await request("conflict-capabilities",signal)); }
export async function loadSummary(f:Filters,signal?:AbortSignal) { return parseSummary(await request("conflicts/summary?"+query(f),signal)); }
export async function loadPage(f:Filters,offset:number,signal?:AbortSignal) { return parsePage(await request("conflicts?"+query(f,offset),signal),f,offset); }
export async function loadDetail(id:string,signal?:AbortSignal) {
  if (!uuid(id)) return fail();
  return parseConflict(await request("conflicts/"+encodeURIComponent(id),signal),id);
}
export async function issueApproval(cap:Capability,row:Conflict,choice:Decision,evidence:string,confirmed:boolean,csrf:string,signal?:AbortSignal) {
  if (!canResolve(cap,row)||!decision(choice)||!confirmed||!evidence.trim()||[...evidence].length>2048) throw new Error("정정 승인 조건을 확인하세요.");
  // Hash the exact UTF-8 content locally to validate the server's receipt;
  // server independently hashes it. Do not retain the raw evidence.
  const bytes=new TextEncoder().encode(evidence);
  const hash=Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256",bytes)),x=>x.toString(16).padStart(2,"0")).join("");
  return parseApproval(await request("conflicts/"+row.conflict_id+"/approval",signal,csrf,{
    decision:choice,snapshot_sha256:row.snapshot_sha256,evidence_text:evidence,confirm_review:true,
  }),row,choice,hash);
}
export async function resolveApproval(cap:Capability,row:Conflict,a:Approval,deadline:number,confirmed:boolean,csrf:string,signal?:AbortSignal) {
  if (!canConfirm(cap,row,a,deadline,performance.now(),confirmed)) throw new Error("유효한 최종 승인이 필요합니다.");
  return parseReceipt(await request("conflicts/"+row.conflict_id+"/resolve",signal,csrf,{
    approval_id:a.approval_id,confirm_resolution:true,
  }),a);
}
