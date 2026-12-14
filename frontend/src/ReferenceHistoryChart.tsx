import { useEffect, useState } from "react";
import { loadReferenceHistory, priceUnits, ReferenceConflictError, type RealTracked, type ReferenceHistory,
  type ReferenceHistoryDays } from "./realPortfolioApi";
import { indicatorUnits, loadIndicatorCapability, loadReferenceAnalysis, type IndicatorField,
  type IndicatorPoint, type ReferenceAnalysis } from "./referenceAnalysis";
import {
  cautionLabel, loadAssessmentCapability, loadReferenceAssessment, reasonLabel,
  scoresVisible, statusLabel, type ReferenceAssessment,
} from "./referenceAssessment";
import {
  formatRate, groupLabel, loadBacktestCapability, loadReferenceBacktest,
  readinessStatusLabel, sampleStatusLabel, shouldApplyBacktestResult, statsForHorizon,
  type BacktestHorizon, type ReferenceBacktest, type StatsGroup,
} from "./referenceBacktest";

const BACKTEST_HORIZONS: BacktestHorizon[] = [1, 5, 10, 20];
const BACKTEST_GROUPS: StatsGroup[] = ["UPWARD_BIAS", "DOWNWARD_BIAS", "MIXED", "ALL_SCORED"];

const PRICE_LINES: { key: IndicatorField; label: string; color: string }[] = [
  { key: "sma5", label: "MA 5", color: "#ca8a04" },
  { key: "sma20", label: "MA 20", color: "#a855f7" },
  { key: "sma60", label: "MA 60", color: "#059669" },
  { key: "ema12", label: "EMA 12", color: "#0891b2" },
  { key: "ema26", label: "EMA 26", color: "#db2777" },
  { key: "bollinger_upper20", label: "BB 상단", color: "#64748b" },
  { key: "bollinger_lower20", label: "BB 하단", color: "#64748b" },
];
function displayIndicator(value: string | null) {
  if (value === null) return "데이터 부족";
  const [whole, fraction = ""] = value.split(".");
  const tail = fraction.slice(0, 6).replace(/0+$/, "");
  return whole + (tail ? "." + tail : "");
}
function segments(points: IndicatorPoint[], key: IndicatorField, x: (i: number) => number,
  y: (value: string) => number): string[] {
  const result: string[] = [];
  let path = "";
  points.forEach((p,i) => {
    const v = p[key];
    if (v === null) { if (path) result.push(path); path = ""; return; }
    path += (path ? " L" : "M") + x(i) + "," + y(v);
  });
  if (path) result.push(path);
  return result;
}

function format(value: string) {
  const [whole, fraction = ""] = value.split(".");
  const tail = fraction.replace(/0+$/, "");
  return whole.replace(/\B(?=(\d{3})+(?!\d))/g, ",") + (tail ? "." + tail : "");
}
function receipt(value: string) {
  return new Date(value).toLocaleString("ko-KR", { timeZone: "Asia/Seoul", hour12: false }) + " KST";
}

function Candles({ history, selected, select, points, lines, volumeAverage }: {
  history: ReferenceHistory; selected: number; select: (index: number) => void;
  points: IndicatorPoint[]; lines: IndicatorField[]; volumeAverage: boolean;
}) {
  const bars = history.bars;
  const candleLow = bars.reduce((a, b) => priceUnits(b.low) < a ? priceUnits(b.low) : a, priceUnits(bars[0].low));
  const candleHigh = bars.reduce((a, b) => priceUnits(b.high) > a ? priceUnits(b.high) : a, priceUnits(bars[0].high));
  let low = candleLow, high = candleHigh;
  let maxVolume = bars.reduce((a, b) => BigInt(b.volume) > a ? BigInt(b.volume) : a, 0n) * 100000000n;
  for (const p of points) {
    for (const key of lines) {
      const value = p[key];
      if (value !== null) {
        const v = indicatorUnits(value);
        if (v < low) low = v;
        if (v > high) high = v;
      }
    }
    if (volumeAverage && p.volume_sma20 !== null) {
      const v = indicatorUnits(p.volume_sma20);
      if (v > maxVolume) maxVolume = v;
    }
  }
  const ratio = (value: bigint, span: bigint) => span === 0n ? 0.5 : Number(value * 1000000n / span) / 1000000;
  const y = (price: string) => 195 - 175 * ratio(indicatorUnits(price) - low, high - low);
  const dx = 700 / bars.length;
  const width = Math.min(22, Math.max(2, dx * 0.63));
  return (
    <svg viewBox="0 0 760 280" role="img"
      aria-label="저장된 참고 일봉 캔들 및 거래량 차트"
      style={{ display: "block", width: "100%", minWidth: 0, height: "auto" }}>
      <text x="20" y="11" fill="currentColor" fontSize="11">캔들 최고 {format(bars.find(b => priceUnits(b.high) === candleHigh)!.high)} {history.currency}</text>
      <text x="720" y="207" textAnchor="end" fill="currentColor" fontSize="11">캔들 최저 {format(bars.find(b => priceUnits(b.low) === candleLow)!.low)}</text>
      <text x="20" y="207" fill="currentColor" fontSize="10">거래량</text>
      {[20, 64, 108, 152, 195, 258].map(v =>
        <line key={v} x1="20" x2="720" y1={v} y2={v} stroke="currentColor" opacity={0.15}/>)}
      {bars.map((bar, i) => {
        const x = 20 + dx * (i + 0.5);
        const color = priceUnits(bar.close) >= priceUnits(bar.open) ? "#d34b59" : "#3c83d6";
        const top = Math.min(y(bar.open), y(bar.close));
        const h = Math.max(1.4, Math.abs(y(bar.open) - y(bar.close)));
        const volume = maxVolume === 0n ? 0 : 46 * ratio(BigInt(bar.volume) * 100000000n, maxVolume);
        const pending = history.conflict_dates?.includes(bar.session_date) === true;
        return <g key={bar.session_date} onClick={() => select(i)} style={{ cursor: "pointer" }}>
          <title>{bar.session_date + " 종가 " + format(bar.close) + " " + history.currency + (pending ? " · 미해결 충돌" : "")}</title>
          {pending && <rect x={x-dx/2+0.5} y="13" width={Math.max(1,dx-1)} height="246"
            fill="none" stroke="#d97706" strokeWidth="1.5" strokeDasharray="3 2"/>}
          {i === selected && <rect x={x-dx/2} y="12" width={dx} height="248" rx="2"
            fill="currentColor" opacity={0.09}/>}
          <line x1={x} x2={x} y1={y(bar.high)} y2={y(bar.low)} stroke={color} strokeWidth="1.3"/>
          <rect x={x-width/2} y={top} width={width} height={h} fill={color}/>
          <rect x={x-width/2} y={258-volume} width={width} height={volume} fill={color} opacity={0.55}/>
          <rect x={x-dx/2} y="12" width={dx} height="248" fill="transparent"/>
        </g>;
      })}
      <g pointerEvents="none">
        {PRICE_LINES.filter(line => lines.includes(line.key)).flatMap(line =>
          segments(points, line.key, i => 20 + dx*(i+0.5), y).map((d,i) =>
            <path key={line.key+i} d={d} fill="none" stroke={line.color} strokeWidth="1.8"/>))}
        {volumeAverage && segments(points, "volume_sma20", i => 20 + dx*(i+0.5),
          v => 258 - 46 * ratio(indicatorUnits(v), maxVolume)).map((d,i) =>
            <path key={i} d={d} fill="none" stroke="#ca8a04" strokeWidth="1.6"/>)}
      </g>
      <text x="20" y="273" fill="currentColor" fontSize="11">{bars[0].session_date}</text>
      {bars.length > 1 && <text x="720" y="273" textAnchor="end" fill="currentColor" fontSize="11">{bars[bars.length-1].session_date}</text>}
    </svg>
  );
}

function Oscillator({ points, kind, selected }: {
  points: IndicatorPoint[]; kind: "RSI" | "MACD"; selected: number;
}) {
  const keys: IndicatorField[] = kind === "RSI" ? ["rsi14"] : ["macd", "macd_signal9", "macd_histogram"];
  const values = points.flatMap(p => keys.flatMap(k => p[k] === null ? [] : [Number(p[k])]));
  if (!values.length) return <p className="real-muted">{kind} · 데이터 부족</p>;
  const lo = kind === "RSI" ? 0 : Math.min(0, ...values);
  const hi = kind === "RSI" ? 100 : Math.max(0, ...values);
  const dx = 700 / points.length;
  const x = (i: number) => 20 + dx*(i+0.5);
  const y = (v: string) => hi === lo ? 65 : 110 - 90 * (Number(v)-lo)/(hi-lo);
  const colors = kind === "RSI" ? ["#a855f7"] : ["#0891b2", "#ca8a04", "#64748b"];
  return <svg viewBox="0 0 760 130" role="img" aria-label={kind + " 참고 지표 차트"}
    style={{display:"block",width:"100%",height:"auto"}}>
    <text x="20" y="12" fontSize="11" fill="currentColor">{kind === "RSI" ? "RSI 14 · 30 / 70" : "MACD · Signal · Histogram"}</text>
    {(kind === "RSI" ? [30,70] : [0]).map(v => <line key={v} x1="20" x2="720"
      y1={y(String(v))} y2={y(String(v))} stroke="currentColor" opacity=".3" strokeDasharray="4 3"/>)}
    <line x1={x(selected)} x2={x(selected)} y1="20" y2="110" stroke="currentColor" opacity=".25"/>
    {kind === "MACD" && points.map((p,i) => p.macd_histogram === null ? null :
      <rect key={p.session_date} x={x(i)-Math.min(dx*.3,8)}
        y={Math.min(y("0"), y(p.macd_histogram))}
        width={Math.min(dx*.6,16)} height={Math.abs(y("0")-y(p.macd_histogram))}
        fill={Number(p.macd_histogram)>=0 ? "#d34b59" : "#3c83d6"} opacity=".5"/>)}
    {keys.filter(k=>k!=="macd_histogram").flatMap((key,i) =>
      segments(points,key,x,y).map((d,j)=><path key={key+j} d={d} fill="none" stroke={colors[i]} strokeWidth="1.8"/>))}
    <text x="744" y="24" textAnchor="end" fill="currentColor" fontSize="10">{Number(hi.toPrecision(5))}</text>
    <text x="744" y="111" textAnchor="end" fill="currentColor" fontSize="10">{Number(lo.toPrecision(5))}</text>
  </svg>;
}

const DETAIL_FIELDS: [IndicatorField, string][] = [
  ["sma5","MA 5"], ["sma20","MA 20"], ["sma60","MA 60"], ["ema12","EMA 12"], ["ema26","EMA 26"],
  ["rsi14","RSI 14"], ["macd","MACD"], ["macd_signal9","MACD Signal"], ["macd_histogram","MACD Histogram"],
  ["bollinger_middle20","볼린저 중앙"], ["bollinger_upper20","볼린저 상단"], ["bollinger_lower20","볼린저 하단"],
  ["volume_sma20","거래량 MA 20"], ["volume_ratio20","거래량 비율"],
];

export default function ReferenceHistoryChart({ item, close, onReview }: {
  item: RealTracked; close: () => void; onReview?: (day:string)=>void;
}) {
  const [days, setDays] = useState<ReferenceHistoryDays>(90);
  const [history, setHistory] = useState<ReferenceHistory | null>(null);
  const [selected, setSelected] = useState(0);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [analysisConflict, setAnalysisConflict] = useState("");
  const [refresh, setRefresh] = useState(0);
  const [capability, setCapability] = useState(false);
  const [analysisMode, setAnalysisMode] = useState(false);
  const [analysis, setAnalysis] = useState<ReferenceAnalysis | null>(null);
  const [assessmentCapability, setAssessmentCapability] = useState(false);
  const [assessmentMode, setAssessmentMode] = useState(false);
  const [assessment, setAssessment] = useState<ReferenceAssessment | null>(null);
  const [assessmentLoading, setAssessmentLoading] = useState(false);
  const [assessmentError, setAssessmentError] = useState("");
  const [backtestCapability, setBacktestCapability] = useState(false);
  const [backtestMode, setBacktestMode] = useState(false);
  const [backtest, setBacktest] = useState<ReferenceBacktest | null>(null);
  const [backtestLoading, setBacktestLoading] = useState(false);
  const [backtestError, setBacktestError] = useState("");
  const [backtestHorizon, setBacktestHorizon] = useState<BacktestHorizon>(1);
  const [lines, setLines] = useState<IndicatorField[]>(["sma5","sma20"]);
  const [volumeAverage, setVolumeAverage] = useState(false);
  const [rsi, setRsi] = useState(true);
  const [macd, setMacd] = useState(true);
  useEffect(() => {
    const controller = new AbortController();
    setCapability(false);
    setAnalysisMode(false);
    setAssessmentCapability(false);
    setAssessmentMode(false);
    setAssessment(null);
    setAssessmentError("");
    setBacktestCapability(false);
    setBacktestMode(false);
    setBacktest(null);
    setBacktestError("");
    void loadIndicatorCapability(controller.signal).then(value => {
      if (!controller.signal.aborted) setCapability(value);
    }).catch(() => { /* Older or disabled backend: keep existing history usable. */ });
    void loadAssessmentCapability(controller.signal).then(value => {
      if (!controller.signal.aborted) setAssessmentCapability(value);
    }).catch(() => { /* Older or disabled backend: keep existing history usable. */ });
    void loadBacktestCapability(controller.signal).then(value => {
      if (!controller.signal.aborted) setBacktestCapability(value);
    }).catch(() => { /* Older or disabled backend: keep existing history usable. */ });
    return () => controller.abort();
  }, [item.id]);
  useEffect(() => {
    const controller = new AbortController();
    setLoading(true);
    setHistory(null);
    setAnalysis(null);
    setError("");
    setAnalysisConflict("");
    const request = analysisMode && capability
      ? loadReferenceAnalysis(item.id, item.instrument.currency, days, controller.signal)
          .then(result => ({ data: result.history, result, conflict: "" }))
          .catch(async reason => {
            if (!(reason instanceof ReferenceConflictError) || controller.signal.aborted) throw reason;
            // The chart is still available as marked reference-only data.
            const data = await loadReferenceHistory(item.id, item.instrument.currency, days, controller.signal);
            return { data, result: null, conflict: reason.message };
          })
      : loadReferenceHistory(item.id, item.instrument.currency, days, controller.signal)
          .then(data => ({ data, result: null, conflict: "" }));
    void request
      .then(({data,result,conflict}) => {
        if (controller.signal.aborted) return;
        setHistory(data);
        setAnalysis(result);
        setAnalysisConflict(conflict);
        setSelected(Math.max(0, data.bars.length-1));
      })
      .catch(reason => {
        if (!controller.signal.aborted) setError(reason instanceof Error ? reason.message : "참고 일봉 조회 실패");
      })
      .finally(() => { if (!controller.signal.aborted) setLoading(false); });
    return () => controller.abort();
  }, [item.id, item.instrument.currency, days, refresh, capability, analysisMode]);
  useEffect(() => {
    if (!assessmentMode || !assessmentCapability) {
      setAssessment(null);
      setAssessmentError("");
      setAssessmentLoading(false);
      return;
    }
    const controller = new AbortController();
    setAssessmentLoading(true);
    setAssessment(null);
    setAssessmentError("");
    void loadReferenceAssessment(item.id, controller.signal)
      .then(result => {
        if (controller.signal.aborted) return;
        setAssessment(result);
      })
      .catch(reason => {
        if (!controller.signal.aborted) {
          setAssessmentError(reason instanceof Error ? reason.message : "참고 추세 평가 조회 실패");
        }
      })
      .finally(() => {
        if (!controller.signal.aborted) setAssessmentLoading(false);
      });
    return () => controller.abort();
  }, [item.id, assessmentMode, assessmentCapability, refresh]);
  useEffect(() => {
    // Instrument switch / mode off / refresh: clear prior research result immediately.
    setBacktest(null);
    setBacktestError("");
    if (!backtestMode || !backtestCapability) {
      setBacktestLoading(false);
      return;
    }
    const requestId = item.id;
    const controller = new AbortController();
    setBacktestLoading(true);
    void loadReferenceBacktest(requestId, controller.signal)
      .then(result => {
        if (!shouldApplyBacktestResult(requestId, result, controller.signal.aborted)) return;
        setBacktest(result);
      })
      .catch(reason => {
        if (!controller.signal.aborted) {
          setBacktestError(reason instanceof Error ? reason.message : "참고 백테스트 연구 조회 실패");
        }
      })
      .finally(() => {
        if (!controller.signal.aborted) setBacktestLoading(false);
      });
    return () => controller.abort();
  }, [item.id, backtestMode, backtestCapability, refresh]);
  const data = history?.days === days && history.tracked_id === item.id ? history : null;
  const bar = data?.bars[selected];
  const conflictVisible = data?.conflict_review_status === "REVIEW_REQUIRED";
  const activeAnalysis = !conflictVisible && analysisMode && capability && analysis?.history === data ? analysis : null;
  const point = activeAnalysis?.points[selected];
  const activeAssessment = !conflictVisible && !analysisConflict && assessmentMode && assessmentCapability &&
    assessment?.tracked_id === item.id ? assessment : null;
  const activeBacktest = !conflictVisible && !analysisConflict && backtestMode && backtestCapability &&
    backtest?.tracked_id === item.id ? backtest : null;
  return (
    <section className="card real-card" aria-label="저장된 참고 일봉 차트">
      <div className="real-section-title">
        <h3>{item.instrument.name} · 참고 일봉 차트</h3>
        <button className="button secondary" onClick={close}>닫기</button>
      </div>
      <p className="real-muted">KIS 저장 이력 · 원주가(RAW) · 최종 확정 미검증 · 실시간 아님. 누락 거래일 및 기업행사 반영 여부는 확인되지 않았습니다. 가로축은 저장된 거래일을 같은 간격으로 배치하며 누락 날짜를 채우지 않습니다.</p>
      <div className="real-filter" role="group" aria-label="차트 기간">
        {([30,90] as const).map(d => <button type="button" key={d} aria-pressed={days === d}
          className={days === d ? "active" : ""} onClick={() => setDays(d)}>{d}일</button>)}
        <button type="button" disabled={loading} onClick={() => setRefresh(n => n+1)}>저장 이력 새로고침</button>
        {capability && <button type="button" aria-pressed={analysisMode} onClick={() => setAnalysisMode(v=>!v)}>{analysisMode ? "기술적 지표 닫기" : "기술적 지표"}</button>}
        {assessmentCapability && <button type="button" aria-pressed={assessmentMode}
          onClick={() => setAssessmentMode(v => !v)}>
          {assessmentMode ? "추세 평가 닫기" : "참고 추세 평가"}
        </button>}
        {backtestCapability && <button type="button" aria-pressed={backtestMode}
          onClick={() => setBacktestMode(v => !v)}>
          {backtestMode ? "백테스트 연구 닫기" : "참고 백테스트 연구"}
        </button>}
      </div>
      {loading && <p role="status">저장된 일봉을 확인 중입니다.</p>}
      {!loading && error && <p className="real-error" role="alert">{error}</p>}
      {!loading && analysisConflict && <p className="real-error" role="alert">{analysisConflict}</p>}
      {!loading && conflictVisible && <p className="real-error" role="alert">미해결 시세 충돌 거래일: {data?.conflict_dates?.join(", ")}. 차트는 기존 저장값을 참고용으로 표시하며 분석 결과는 제공하지 않습니다.</p>}
      {!loading && data && (!data.conflict_review_status || data.conflict_review_status === "LEGACY_LEDGER_UNAVAILABLE") &&
        <p className="real-muted">현재 저장소에서는 충돌 이력 확인이 지원되지 않습니다. 미해결 충돌이 없다는 의미는 아닙니다.</p>}
      {assessmentMode && assessmentCapability && <>
        {assessmentLoading && <p role="status">참고 추세 평가를 확인 중입니다.</p>}
        {!assessmentLoading && assessmentError && <p className="real-error" role="alert">{assessmentError}</p>}
        {!assessmentLoading && activeAssessment && <div aria-label="참고 추세 평가">
          <p className="real-muted">참고용 추세 평가 · 매매 신호/확률/알림 아님 · 확정 종가·거래일 완전성·기업행사 미검증. 점수는 규칙별 가중치 합계이며 승률이나 투자 권유가 아닙니다.</p>
          <div className="real-item-values">
            <span>추세 상태 <b>{statusLabel(activeAssessment.status)}</b></span>
            <span>기준 거래일 <b>{activeAssessment.session_date ?? "—"}</b></span>
            <span>계산 입력 <b>{activeAssessment.input_rows}건</b></span>
            <span>허용 최신일 <b>{activeAssessment.end_date}</b></span>
            {scoresVisible(activeAssessment.status) && activeAssessment.up_score !== null &&
              activeAssessment.down_score !== null && <>
              <span>상승 근거 점수 <b>{activeAssessment.up_score}</b></span>
              <span>하락 근거 점수 <b>{activeAssessment.down_score}</b></span>
            </>}
          </div>
          {!scoresVisible(activeAssessment.status) &&
            <p className="real-muted">데이터 부족 또는 참고값이 오래되어 점수를 표시하지 않습니다.</p>}
          {scoresVisible(activeAssessment.status) && activeAssessment.reasons.length > 0 &&
            <div className="real-item-values" aria-label="판단 근거">
              {activeAssessment.reasons.map((reason, index) =>
                <span key={reason.code + index}>{reasonLabel(reason.code)}
                  <b> {reason.direction === "UP" ? "상승" : reason.direction === "DOWN" ? "하락" : "중립"} · 가중 {reason.weight}</b>
                </span>)}
            </div>}
          {activeAssessment.cautions.length > 0 &&
            <div className="real-item-values" aria-label="주의 사항">
              {activeAssessment.cautions.map(code =>
                <span key={code}>주의 <b>{cautionLabel(code)}</b></span>)}
            </div>}
        </div>}
      </>}
      {backtestMode && backtestCapability && <>
        {backtestLoading && <p role="status">참고 백테스트 연구를 확인 중입니다.</p>}
        {!backtestLoading && backtestError && <p className="real-error" role="alert">{backtestError}</p>}
        {!backtestLoading && !backtestError && !activeBacktest &&
          <p className="real-muted">백테스트 연구 결과가 없습니다.</p>}
        {!backtestLoading && activeBacktest && <div aria-label="참고 백테스트 연구">
          <p className="real-muted">
            참고 연구 전용 · 실제 체결 수익률 아님 · 비확정 RAW 종가 변화율 · 기업행동(배당·분할 등) 미검증 ·
            거래일 완전성·당시 가용성 미검증 · 배당·수수료·슬리피지 미포함 · 매매 신호/알림 아님.
            관측일(observation-step) 변화율 단위는 분수(FRACTION)이며 화면만 소수 2자리 %로 반올림합니다.
            최소 표본 임계 {activeBacktest.min_sample_threshold}건 충족은 통계적 유의성이 아닙니다.
          </p>
          {activeBacktest.backtest.status === "INVALID_SERIES" &&
            <p className="real-error" role="alert">시계열 구조 오류로 연구 통계를 표시하지 않습니다.</p>}
          {activeBacktest.replay_input_rows === 0 &&
            <p className="real-muted">저장된 참고 일봉이 없어 표본이 없습니다.</p>}
          <div className="real-item-values">
            <span>전체 저장 행 <b>{activeBacktest.stored_before_truncation}건</b></span>
            <span>분석 입력 행 <b>{activeBacktest.replay_input_rows}건</b></span>
            <span>스냅샷 내 저장 <b>{activeBacktest.readiness.total_stored_count}건</b></span>
            <span>유효 관측 <b>{activeBacktest.readiness.valid_observation_count}건</b></span>
            <span>창 밖 제외 <b>{activeBacktest.readiness.out_of_window_excluded_count}건</b></span>
            <span>진단 상태 <b>{readinessStatusLabel(activeBacktest.readiness.status)}</b></span>
            <span>분석 기간(90일) <b>{activeBacktest.evaluation_window_start} ~ {activeBacktest.evaluation_window_end}</b></span>
            <span>재생 입력 구간 <b>{activeBacktest.replay_input_start_date ?? "—"} ~ {activeBacktest.replay_input_end_date ?? "—"}</b></span>
            <span>최근 관측일 <b>{activeBacktest.readiness.latest_session_date ?? "—"}</b></span>
            <span>성공 평가 수 <b>{activeBacktest.backtest.successful_scored_cutoff_count}건</b></span>
            {activeBacktest.input_truncated &&
              <span>입력 절단 <b>전체 {activeBacktest.stored_before_truncation}건 중 최신 120건만 분석</b></span>}
          </div>
          <div className="real-filter" role="group" aria-label="관측일 선택">
            {BACKTEST_HORIZONS.map(horizon =>
              <button type="button" key={horizon} aria-pressed={backtestHorizon === horizon}
                className={backtestHorizon === horizon ? "active" : ""}
                onClick={() => setBacktestHorizon(horizon)}>{horizon}관측일</button>)}
          </div>
          {BACKTEST_GROUPS.map(group => {
            const row = statsForHorizon(activeBacktest.backtest.stats, backtestHorizon, group);
            if (!row) return null;
            return <div key={group} className="real-item-values" aria-label={groupLabel(group) + " 통계"}>
              <span>{groupLabel(group)} · {backtestHorizon}관측일</span>
              <span>표본 상태 <b>{sampleStatusLabel(row.sample_status)}</b></span>
              <span>완전 표본 <b>{row.sample_count}건</b></span>
              <span>미완 표본 <b>{row.incomplete_count}건</b></span>
              <span>평균 변화율 <b>{formatRate(row.mean_return)}</b></span>
              <span>중앙 변화율 <b>{formatRate(row.median_return)}</b></span>
              <span>방향 적중률 <b>{formatRate(row.directional_hit_rate)}</b></span>
              <span>상승/하락/보합 <b>{row.up_count}/{row.down_count}/{row.flat_count}</b></span>
            </div>;
          })}
        </div>}
      </>}
      {!loading && data && <>
        <div className="real-item-values">
          <span>조회 범위 <b>{data.start_date} ~ {data.end_date}</b></span>
          <span>저장 행 <b>{data.stored_rows}건</b></span>
          <span>최근 저장 거래일 <b>{data.latest_session_date ?? "—"}</b></span>
          <span>가장 최근 수신 <b>{data.latest_receipt ? receipt(data.latest_receipt) : "—"}</b></span>
        </div>
        {!data.bars.length ? <div className="real-empty">저장된 참고 일봉이 없습니다. 수집 여부 및 결과를 확인하세요. 이 화면에서는 KIS를 호출하지 않습니다.</div> :
          <>
            {activeAnalysis && <div>
              <p className="real-muted">참고 분석 전용 · 매매 신호 아님 · 저장 행 기준 · 90일 달력 범위 {activeAnalysis.input_rows}건으로 계산합니다. 거래일 연속성·확정 여부·기업행사는 검증되지 않았습니다. 표시값은 최대 소수 6자리까지 잘라 표시합니다.</p>
              <div className="real-filter" role="group" aria-label="기술적 지표 선택">
                {PRICE_LINES.map(line => <label key={line.key} style={{color:line.color}}>
                  <input type="checkbox" checked={lines.includes(line.key)} onChange={e=>setLines(old=>e.target.checked ? [...old,line.key] : old.filter(k=>k!==line.key))}/>{line.label}
                </label>)}
                <label><input type="checkbox" checked={volumeAverage} onChange={e=>setVolumeAverage(e.target.checked)}/>거래량 MA 20</label>
                <label><input type="checkbox" checked={rsi} onChange={e=>setRsi(e.target.checked)}/>RSI</label>
                <label><input type="checkbox" checked={macd} onChange={e=>setMacd(e.target.checked)}/>MACD</label>
              </div>
            </div>}
            <Candles history={data} selected={selected} select={setSelected}
              points={activeAnalysis?.points ?? []} lines={activeAnalysis ? lines : []} volumeAverage={!!activeAnalysis && volumeAverage}/>
            {activeAnalysis && rsi && <Oscillator points={activeAnalysis.points} kind="RSI" selected={selected}/>}
            {activeAnalysis && macd && <Oscillator points={activeAnalysis.points} kind="MACD" selected={selected}/>}
            {point && <div className="real-item-values" aria-label="선택 일봉 참고 기술적 지표">
              {DETAIL_FIELDS.map(([key,label])=><span key={key}>{label} <b>{displayIndicator(point[key])}</b></span>)}
              <span>MA 5/20 교차 <b>{point.sma5_20_cross === null ? "데이터 부족" : point.sma5_20_cross === "UP" ? "상향 교차(골든크로스)" : point.sma5_20_cross === "DOWN" ? "하향 교차(데드크로스)" : "교차 없음"}</b></span>
            </div>}
            <label>거래일 선택 <select aria-label="거래일 선택" value={selected} onChange={e => setSelected(Number(e.target.value))}>
              {data.bars.map((b,i) => <option key={b.session_date} value={i}>{b.session_date}{data.conflict_dates?.includes(b.session_date) ? " · 검토 필요" : ""}</option>)}
            </select></label>
            {bar && <div className="real-item-values" aria-label="선택 일봉 상세">
              <span>시가 <b>{format(bar.open)} {data.currency}</b></span>
              <span>고가 <b>{format(bar.high)}</b></span>
              <span>저가 <b>{format(bar.low)}</b></span>
              <span>종가 <b>{format(bar.close)}</b></span>
              <span>거래량 <b>{format(bar.volume)}</b></span>
              <span>앱 수신 <b>{receipt(bar.fetched_at)}</b></span>
              {data.conflict_dates?.includes(bar.session_date) && <span>시세 상태 <b>미해결 충돌 · 검토 필요</b></span>}
              {onReview && data.conflict_dates?.includes(bar.session_date) && <button type="button" className="button secondary" onClick={()=>onReview(bar.session_date)}>선택 거래일 충돌 검토</button>}
            </div>}
          </>}
      </>}
    </section>
  );
}
