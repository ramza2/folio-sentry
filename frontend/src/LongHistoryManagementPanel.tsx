import { useEffect, useRef, useState, type FormEvent } from "react";
import {
  canRunOwnerCommands,
  coverageLabel,
  formatInsertCounts,
  formatProgressPercent,
  formatWindowProgress,
  loadLongHistoryCapability,
  loadLongHistoryPlan,
  loadLongHistoryStatus,
  postLongHistoryCommand,
  shouldApplyLongHistoryResult,
  type LongHistoryCapability,
  type LongHistoryPlanPreview,
  type LongHistoryStatus,
  type OwnerCommand,
} from "./longHistoryManagement.ts";

type Props = {
  csrfToken: string;
  busy: boolean;
  onBusy: (work: () => Promise<void>) => Promise<void>;
};

export default function LongHistoryManagementPanel({ csrfToken, busy, onBusy }: Props) {
  const [capability, setCapability] = useState<LongHistoryCapability | null>(null);
  const [status, setStatus] = useState<LongHistoryStatus | null>(null);
  const [plan, setPlan] = useState<LongHistoryPlanPreview | null>(null);
  const [capabilityError, setCapabilityError] = useState("");
  const [statusError, setStatusError] = useState("");
  const [error, setError] = useState("");
  const [message, setMessage] = useState("");
  const [approvalId, setApprovalId] = useState("");
  const [targetEnd, setTargetEnd] = useState("");
  const [selectedInstrument, setSelectedInstrument] = useState<"KR:005930" | "US:AAPL">("KR:005930");
  const [loading, setLoading] = useState(true);
  const [refreshing, setRefreshing] = useState(false);
  const latestRef = useRef(0);
  const planRequestRef = useRef(0);
  const planAbortRef = useRef<AbortController | null>(null);
  const mountedRef = useRef(true);

  const refreshAll = async () => {
    const requestId = ++latestRef.current;
    const controller = new AbortController();
    setRefreshing(true);
    try {
      const nextCapability = await loadLongHistoryCapability(controller.signal);
      if (!shouldApplyLongHistoryResult(requestId, latestRef.current, controller.signal.aborted)) {
        return;
      }
      if (!mountedRef.current) return;
      setCapability(nextCapability);
      setCapabilityError("");
      if (!nextCapability.long_history_management_enabled) {
        setStatus(null);
        setStatusError("");
        setPlan(null);
        setLoading(false);
        return;
      }
      try {
        const nextStatus = await loadLongHistoryStatus(controller.signal);
        if (!shouldApplyLongHistoryResult(requestId, latestRef.current, controller.signal.aborted)) {
          return;
        }
        if (!mountedRef.current) return;
        setStatus(nextStatus);
        setStatusError("");
      } catch (reason) {
        if (controller.signal.aborted) return;
        if (!shouldApplyLongHistoryResult(requestId, latestRef.current, false)) return;
        if (!mountedRef.current) return;
        setStatus(null);
        setStatusError(reason instanceof Error ? reason.message : "진행 상태를 확인할 수 없습니다.");
      }
      setLoading(false);
    } catch (reason) {
      if (controller.signal.aborted) return;
      if (!shouldApplyLongHistoryResult(requestId, latestRef.current, false)) return;
      if (!mountedRef.current) return;
      setCapability(null);
      setStatus(null);
      setCapabilityError(reason instanceof Error ? reason.message : "장기 일봉 수집 기능 상태를 확인할 수 없습니다.");
      setStatusError("");
      setLoading(false);
    } finally {
      if (mountedRef.current && shouldApplyLongHistoryResult(requestId, latestRef.current, false)) {
        setRefreshing(false);
      }
    }
  };

  const refreshStatusOnly = async () => {
    const requestId = ++latestRef.current;
    setRefreshing(true);
    try {
      const nextStatus = await loadLongHistoryStatus();
      if (!shouldApplyLongHistoryResult(requestId, latestRef.current, false)) return;
      if (!mountedRef.current) return;
      setStatus(nextStatus);
      setStatusError("");
      setMessage("진행 상태를 다시 확인했습니다.");
    } catch (reason) {
      if (!shouldApplyLongHistoryResult(requestId, latestRef.current, false)) return;
      if (!mountedRef.current) return;
      setStatus(null);
      setStatusError(reason instanceof Error ? reason.message : "진행 상태를 확인할 수 없습니다.");
    } finally {
      if (mountedRef.current && shouldApplyLongHistoryResult(requestId, latestRef.current, false)) {
        setRefreshing(false);
      }
    }
  };

  useEffect(() => {
    mountedRef.current = true;
    void refreshAll();
    return () => {
      mountedRef.current = false;
      planAbortRef.current?.abort();
    };
  }, []);

  useEffect(() => {
    // Invalidate in-flight plan results when inputs change.
    planAbortRef.current?.abort();
    planAbortRef.current = null;
    planRequestRef.current += 1;
    setPlan(null);
  }, [approvalId, targetEnd]);

  if (loading) {
    return (
      <section className="card real-card" aria-label="장기 일봉 수집 관리">
        <p role="status">장기 일봉 수집 관리 상태를 확인 중입니다.</p>
      </section>
    );
  }

  if (capabilityError || !capability) {
    return (
      <section className="card real-card" aria-label="장기 일봉 수집 관리">
        <div className="real-section-title">
          <h3>장기 일봉 수집 관리</h3>
          <span>기능 상태 확인 실패</span>
        </div>
        <div className="real-error" role="alert">
          {capabilityError || "장기 일봉 수집 기능 상태를 확인할 수 없습니다."}
        </div>
        <p className="real-muted">오류를 작업 없음으로 표시하지 않습니다. 잠시 후 다시 확인할 수 있습니다.</p>
        <div className="real-item-actions">
          <button type="button" disabled={busy || refreshing} onClick={() => void onBusy(refreshAll)}>
            다시 확인
          </button>
        </div>
      </section>
    );
  }

  if (!capability.long_history_management_enabled) {
    return null;
  }

  const executionAllowed = canRunOwnerCommands(capability);
  const commandsDisabled = busy || !executionAllowed || refreshing;
  const blockText = capability.block_reason_ko ||
    status?.block_reason_ko ||
    "실제 수집은 서버에서 차단되어 있습니다.";

  const runCommand = (command: OwnerCommand) => {
    if (!executionAllowed) {
      setError("실행이 허용되지 않아 명령을 보내지 않았습니다.");
      setMessage("활성화 전 변경 명령 버튼은 비활성이며 핸들러도 차단됩니다.");
      return;
    }
    void onBusy(async () => {
      setError("");
      setMessage("");
      const body = {
        command,
        confirm_owner_command: true as const,
        approval_id: approvalId || status?.approval_id || "",
        job_id: status?.job_id ?? null,
        attempt_id: status?.instruments.find((row) => row.instrument_key === selectedInstrument)
          ?.current_attempt_id ?? null,
        instrument_key: command === "resume" || command === "recover" ? selectedInstrument : null,
        target_end: command === "plan-create" ? targetEnd : null,
        reason: command === "pause" ? "MD08_PAUSED" : null,
      };
      try {
        await postLongHistoryCommand(csrfToken, body, { executionAllowed: true });
      } catch (reason) {
        const text = reason instanceof Error ? reason.message : "명령을 실행할 수 없습니다.";
        setError(text);
        setMessage("실행 명령은 UI에서만 준비되어 있으며, 활성화 전 서버가 거부해야 합니다.");
      }
      await refreshStatusOnly();
    });
  };

  const previewPlan = (event: FormEvent) => {
    event.preventDefault();
    void onBusy(async () => {
      setError("");
      setMessage("");
      planAbortRef.current?.abort();
      const controller = new AbortController();
      planAbortRef.current = controller;
      const requestId = ++planRequestRef.current;
      try {
        const next = await loadLongHistoryPlan(approvalId, targetEnd, controller.signal);
        if (controller.signal.aborted || requestId !== planRequestRef.current) return;
        if (!mountedRef.current) return;
        setPlan(next);
        setMessage("계획 미리보기만 표시했습니다. 작업은 생성하지 않았습니다.");
      } catch (reason) {
        if (controller.signal.aborted || requestId !== planRequestRef.current) return;
        if (!mountedRef.current) return;
        setPlan(null);
        setError(reason instanceof Error ? reason.message : "계획 미리보기에 실패했습니다.");
      }
    });
  };

  return (
    <section className="card real-card" aria-label="장기 일봉 수집 관리">
      <div className="real-section-title">
        <h3>장기 일봉 수집 관리 (파일럿 1년)</h3>
        <span>삼성전자 · Apple · 참고 전용</span>
      </div>
      <p className="real-muted">
        고정 파일럿: KR:005930, US:AAPL / 깊이 1Y. 처리 완료율과 커버리지 확정은 서로 다릅니다.
        실제 KIS 수집·토큰 발급·운영 변경은 별도 활성화 전까지 서버에서 차단됩니다.
      </p>
      <div className="real-warning" role="note">
        <strong>실행 차단</strong>
        <span>{blockText}</span>
      </div>
      {error && <div className="real-error" role="alert">{error}</div>}
      {message && <div className="real-message" role="status">{message}</div>}

      <div className="real-item-values" aria-label="파일럿 요약">
        <span>파일럿 범위 <b>{capability.pilot_scope}</b></span>
        <span>종목당 계획 window 추정 <b>{capability.planning_window_estimate_per_instrument}</b></span>
        <span>두 종목 합산 계획상 GET 추정 <b>약 8회</b> (coverage 보장 아님)</span>
        <span>수집기 플래그 <b>{capability.collector_enabled ? "켜짐" : "꺼짐"}</b></span>
        <span>실시간 HTTPS 런타임 <b>비활성</b></span>
        <span>실행 허용 <b>아니오</b></span>
      </div>

      <form className="real-form-grid" onSubmit={previewPlan} style={{ marginTop: 16 }}>
        <label>
          승인 ID
          <input
            value={approvalId}
            disabled={busy || refreshing}
            onChange={(event) => setApprovalId(event.target.value.trim())}
            placeholder="소유자 승인 ID"
            required
          />
        </label>
        <label>
          목표 종료일
          <input
            type="date"
            value={targetEnd}
            disabled={busy || refreshing}
            onChange={(event) => setTargetEnd(event.target.value)}
            required
          />
        </label>
        <div className="real-item-actions">
          <button type="submit" disabled={busy || refreshing}>계획 미리보기</button>
        </div>
      </form>
      <p className="real-muted">계획 미리보기는 진행 상태 조회와 독립입니다. 진행 상태 오류가 있어도 미리보기할 수 있습니다.</p>

      {plan && (
        <div className="real-item" aria-label="계획 미리보기 결과">
          <div className="real-item-main">
            <strong>계획 미리보기 (무변경)</strong>
            <span>종료일 {plan.target_end} · 계획상 예상 요청 {plan.total_estimated_request_count}회</span>
            <span className="real-pill">durable_job_created=false</span>
          </div>
          <div className="real-item-values">
            {plan.instruments.map((row) => (
              <span key={row.instrument_key}>
                {row.instrument_key}: 조회 구간 {row.window_count}개 · 계획상 GET {row.estimated_request_count}회
              </span>
            ))}
            <span className="real-muted">{plan.estimated_requests_note_ko}</span>
          </div>
        </div>
      )}

      <div className="real-section-title" style={{ marginTop: 18 }}>
        <h3>진행 상태</h3>
        <span>
          {statusError
            ? "조회 실패"
            : status == null
              ? "미확인"
              : status.progress_availability === "NO_JOB"
                ? "작업 없음"
                : (status.state_label_ko || status.state)}
        </span>
      </div>
      {statusError && (
        <div className="real-item">
          <div className="real-error" role="alert">{statusError}</div>
          <p className="real-muted">잠금 충돌·권한·손상 등은 작업 없음이 아닙니다. 잠시 후 다시 확인할 수 있습니다.</p>
          <div className="real-item-actions">
            <button type="button" disabled={busy || refreshing} onClick={() => void onBusy(refreshStatusOnly)}>
              진행 상태 다시 확인
            </button>
          </div>
        </div>
      )}
      {!statusError && status?.progress_availability === "NO_JOB" && (
        <div className="real-empty">등록된 장기 수집 작업이 없습니다. 미리보기만 가능합니다.</div>
      )}
      {!statusError && status?.progress_availability === "READY" && status.has_job && (
        <div className="real-item">
          <div className="real-item-main">
            <strong>작업 {status.job_id}</strong>
            <span>{status.approval_scope} · {status.target_depth}</span>
            <span className="real-pill">{status.state_label_ko}</span>
          </div>
          <div className="real-item-values">
            <span>처리 진행률 <b>{formatProgressPercent(status.progress_ratio)}</b> (완료율 ≠ 커버리지)</span>
            <span>처리 완료 플래그 <b>{status.processing_complete ? "예" : "아니오"}</b></span>
            <span>커버리지 확정 <b>아니오</b></span>
            {status.pause_reason_ko && <span>일시정지 사유 <b>{status.pause_reason_ko}</b></span>}
          </div>
          {status.instruments.map((row) => (
            <div className="real-item" key={row.instrument_key}>
              <div className="real-item-main">
                <strong>{row.instrument_key}</strong>
                <span className="real-pill">{row.state_label_ko}</span>
              </div>
              <div className="real-item-values">
                <span>{formatWindowProgress(row)} · 진행률 {formatProgressPercent(row.progress_ratio)}</span>
                <span>{formatInsertCounts(row)}</span>
                <span>{coverageLabel(row)}</span>
                {row.last_pause_reason_ko && <span>최근 일시정지 <b>{row.last_pause_reason_ko}</b></span>}
                <span className="real-muted">시도 ID {row.current_attempt_id}</span>
              </div>
            </div>
          ))}
        </div>
      )}

      <div className="real-section-title" style={{ marginTop: 18 }}>
        <h3>명령 (서버 차단)</h3>
        <span>{executionAllowed ? "실행 가능" : "UI·핸들러 차단"}</span>
      </div>
      <label>
        재개/복구 종목
        <select
          value={selectedInstrument}
          disabled={busy || refreshing}
          onChange={(event) => setSelectedInstrument(event.target.value as "KR:005930" | "US:AAPL")}
        >
          <option value="KR:005930">KR:005930 삼성전자</option>
          <option value="US:AAPL">US:AAPL Apple</option>
        </select>
      </label>
      <div className="real-item-actions" style={{ marginTop: 10, flexWrap: "wrap" }}>
        <button type="button" disabled={commandsDisabled} onClick={() => runCommand("plan-create")}>계획 생성</button>
        <button type="button" disabled={commandsDisabled} onClick={() => runCommand("start")}>시작</button>
        <button type="button" disabled={commandsDisabled} onClick={() => runCommand("pause")}>일시정지</button>
        <button type="button" disabled={commandsDisabled} onClick={() => runCommand("resume")}>재개</button>
        <button type="button" disabled={commandsDisabled} onClick={() => runCommand("recover")}>복구</button>
        <button type="button" disabled={commandsDisabled} onClick={() => runCommand("cancel")}>취소</button>
        <button
          type="button"
          className="button secondary"
          disabled={busy || refreshing}
          onClick={() => void onBusy(refreshStatusOnly)}
        >
          상태 새로고침
        </button>
      </div>
    </section>
  );
}
