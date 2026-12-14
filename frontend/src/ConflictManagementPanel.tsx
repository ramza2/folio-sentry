import { useEffect, useRef, useState } from "react";
import {
  FIELDS, PAGE_SIZE, MAX_OFFSET, canResolve, canConfirm, loadCapability, loadSummary,
  loadPage, loadDetail, issueApproval, resolveApproval,
  type Capability, type Conflict, type Filters, type Page, type Summary, type Approval,
  type Decision, type ReviewState,
} from "./conflictReview.ts";
import type { RealInstrument } from "./realPortfolioApi.ts";

const LABELS: Record<ReviewState,string> = {
  PENDING:"미해결", CORRECTED:"정정 완료", KEEP_EXISTING:"기존 값 유지",
};
const FIELD_LABELS = {open:"시가",high:"고가",low:"저가",close:"종가",volume:"거래량"};
export type ReviewTarget = { instrument_id: string; session_date: string };
type Props = {
  csrfToken:string; instruments:RealInstrument[]; target:ReviewTarget|null;
  close:()=>void; onResolved:()=>void;
};
const emptyFilters:Filters={instrument_id:"",session_date:"",state:""};
function stamp(value:string) {
  return new Date(value).toLocaleString("ko-KR",{timeZone:"Asia/Seoul",hour12:false})+" KST";
}
function message(reason:unknown) {
  // Adapters throw static errors; never reflect server body or raw evidence.
  return reason instanceof Error ? reason.message : "시세 충돌 요청에 실패했습니다.";
}

export default function ConflictManagementPanel({csrfToken,instruments,target,close,onResolved}:Props) {
  const [cap,setCap]=useState<Capability|null>(null);
  const [filters,setFilters]=useState<Filters>(()=>({...emptyFilters,...(target??{}),state:target?"PENDING":""}));
  const [offset,setOffset]=useState(0);
  const [page,setPage]=useState<Page|null>(null);
  const [summary,setSummary]=useState<Summary|null>(null);
  const [selected,setSelected]=useState<string|null>(null);
  const [detail,setDetail]=useState<Conflict|null>(null);
  const [loading,setLoading]=useState(true);
  const [detailLoading,setDetailLoading]=useState(false);
  const [error,setError]=useState("");
  const [detailError,setDetailError]=useState("");
  const [notice,setNotice]=useState("");
  const [refresh,setRefresh]=useState(0);
  const [choice,setChoice]=useState<Decision>("KEEP_EXISTING");
  const [evidence,setEvidence]=useState("");
  const [reviewed,setReviewed]=useState(false);
  const [confirmed,setConfirmed]=useState(false);
  const [approval,setApproval]=useState<Approval|null>(null);
  const [deadline,setDeadline]=useState(0);
  const [now,setNow]=useState(()=>performance.now());
  const [working,setWorking]=useState(false);
  const action=useRef<AbortController|null>(null);
  const mutationLock=useRef(false);
  const mounted=useRef(false);
  const section=useRef<HTMLElement|null>(null);

  const resetApproval=()=>{
    setApproval(null);setDeadline(0);setEvidence("");setReviewed(false);setConfirmed(false);
    setChoice("KEEP_EXISTING");
  };
  useEffect(()=>{
    mounted.current=true;
    section.current?.focus();
    section.current?.scrollIntoView({block:"nearest"});
    return ()=>{
      mounted.current=false;
      action.current?.abort();action.current=null;
    };
  },[]);
  useEffect(()=>{
    // Parent remounts the panel for each new chart target.
    const controller=new AbortController();
    setLoading(true);setCap(null);setPage(null);setSummary(null);setError("");
    setSelected(null);setDetail(null);setDetailError("");resetApproval();
    void (async()=>{
      try {
        const c=await loadCapability(controller.signal);
        if(controller.signal.aborted)return;
        setCap(c);
        if(!c.conflict_review_enabled)return;
        const [s,p]=await Promise.all([
          loadSummary(filters,controller.signal),loadPage(filters,offset,controller.signal),
        ]);
        if(controller.signal.aborted)return;
        setSummary(s);setPage(p);
      }catch(reason){
        if(!controller.signal.aborted){setCap(null);setError(message(reason));}
      }finally{if(!controller.signal.aborted)setLoading(false);}
    })();
    return ()=>controller.abort();
  },[filters,offset,refresh,csrfToken]);
  useEffect(()=>{
    const controller=new AbortController();
    setDetail(null);setDetailError("");resetApproval();
    if(!selected||!cap?.conflict_review_enabled){setDetailLoading(false);return;}
    setDetailLoading(true);
    void loadDetail(selected,controller.signal).then(row=>{
      if(controller.signal.aborted)return;
      // Reject a stale or misrouted detail instead of acting on a different row.
      if((filters.instrument_id&&row.instrument_id!==filters.instrument_id)
        ||(filters.session_date&&row.session_date!==filters.session_date)
        ||(filters.state&&row.state!==filters.state))throw new Error("목록 상태가 변경되었습니다. 목록을 다시 조회하세요.");
      setDetail(row);
    }).catch(reason=>{
      if(!controller.signal.aborted)setDetailError(message(reason));
    }).finally(()=>{if(!controller.signal.aborted)setDetailLoading(false);});
    return ()=>controller.abort();
  },[selected,cap,filters,csrfToken]);
  useEffect(()=>{
    if(!approval)return;
    const tick=()=>setNow(performance.now());
    tick();
    const timer=window.setInterval(tick,250);
    window.addEventListener("focus",tick);
    return ()=>{window.clearInterval(timer);window.removeEventListener("focus",tick);};
  },[approval]);
  const updateFilters=(changes:Partial<Filters>)=>{
    if(mutationLock.current)return;
    setNotice("");setSelected(null);setDetail(null);resetApproval();
    setFilters(old=>({...old,...changes}));setOffset(0);
  };
  const changePage=(next:number)=>{
    if(mutationLock.current)return;
    setSelected(null);setDetail(null);setDetailError("");resetApproval();
    setOffset(next);
  };
  const reload=()=>{
    if(mutationLock.current)return;
    setNotice("");setSelected(null);setDetail(null);resetApproval();setRefresh(n=>n+1);
  };
  const run=async(task:(signal:AbortSignal)=>Promise<void>)=>{
    if(mutationLock.current)return;
    mutationLock.current=true;
    const controller=new AbortController();action.current=controller;
    setWorking(true);setDetailError("");setNotice("");
    try{await task(controller.signal);}
    catch(reason){
      if(!controller.signal.aborted&&mounted.current){
        // A failed or uncertain approval/resolve is not retried. Re-read first.
        resetApproval();setDetail(null);
        setDetailError(message(reason)+" 처리 결과를 확인하려면 목록을 다시 조회하세요.");
      }
    }finally{
      if(action.current===controller){action.current=null;mutationLock.current=false;
        if(mounted.current)setWorking(false);}
    }
  };
  const prepare=()=>{
    if(!cap||!detail||!canResolve(cap,detail)||!reviewed||!evidence.trim()||approval)return;
    const started=performance.now();
    void run(async signal=>{
      const a=await issueApproval(cap,detail,choice,evidence,reviewed,csrfToken,signal);
      if(signal.aborted||!mounted.current)return;
      // Conservative deadline: count request transit time against TTL.
      const until=started+a.expires_in_seconds*1000;
      if(performance.now()>=until)throw new Error("승인이 만료되었습니다.");
      setEvidence("");setReviewed(false);setConfirmed(false);setDeadline(until);
      setNow(performance.now());setApproval(a);
    });
  };
  const finish=()=>{
    if(!cap||!detail||!approval||!canConfirm(cap,detail,approval,deadline,performance.now(),confirmed))return;
    const a=approval;
    // Locally consume before dispatch, independent of outcome.
    setApproval(null);setDeadline(0);setConfirmed(false);
    void run(async signal=>{
      await resolveApproval(cap,detail,a,deadline,confirmed,csrfToken,signal);
      if(signal.aborted||!mounted.current)return;
      resetApproval();setDetail(null);setSelected(null);
      setNotice("서버 처리 응답을 확인했습니다. 최신 충돌 이력과 차트를 다시 조회합니다.");
      onResolved();setRefresh(n=>n+1);
    });
  };
  const locked=loading||working;
  const canWrite=canResolve(cap,detail);
  const remaining=approval?Math.max(0,Math.ceil((deadline-now)/1000)):0;
  const options=new Map(instruments.map(i=>[i.id,i.name+" ("+i.symbol+")"]));
  for(const row of page?.items??[])if(!options.has(row.instrument_id))options.set(row.instrument_id,row.symbol+" · "+row.market);
  if(filters.instrument_id&&!options.has(filters.instrument_id))options.set(filters.instrument_id,"선택 종목");
  return <section ref={section} tabIndex={-1} className="card real-card conflict-panel" aria-label="시세 충돌 관리">
    <div className="real-section-title">
      <h3>시세 충돌 관리</h3>
      <div className="real-item-actions">
        <button type="button" disabled={locked} onClick={reload}>새로고침</button>
        <button type="button" disabled={working} onClick={close}>닫기</button>
      </div>
    </div>
    <p className="real-muted">저장된 참고 일봉의 충돌·정정 이력입니다. 실시간 시세 또는 매매 신호가 아니며, 이 화면은 KIS를 호출하지 않습니다.</p>
    {loading&&<p role="status">충돌 관리 상태를 확인 중입니다.</p>}
    {error&&<p className="real-error" role="alert">{error}</p>}
    {!loading&&cap&&!cap.conflict_review_enabled&&<p className="real-muted">충돌 관리 기능이 비활성화되어 있습니다. 충돌 건수는 확인할 수 없습니다.</p>}
    {notice&&<p className="real-message" role="status">{notice}</p>}
    {cap?.conflict_review_enabled&&!loading&&<>
      {!(cap.resolution_allowed&&cap.live_resolution_activated)&&<div className="real-warning" role="note">
        <strong>조회 전용 · 운영 정정 차단</strong><span>별도 활성화 승인 전까지 정정 요청을 보낼 수 없습니다.</span>
      </div>}
      <div className="real-form-grid">
        <label>종목<select aria-label="종목" value={filters.instrument_id} disabled={locked} onChange={e=>updateFilters({instrument_id:e.target.value})}>
          <option value="">전체 종목</option>
          {[...options].map(([id,label])=><option key={id} value={id}>{label}</option>)}
        </select></label>
        <label>거래일<input aria-label="거래일" type="date" value={filters.session_date} disabled={locked} onChange={e=>updateFilters({session_date:e.target.value})}/></label>
        <label>처리 상태<select aria-label="처리 상태" value={filters.state} disabled={locked} onChange={e=>updateFilters({state:e.target.value as Filters["state"]})}>
          <option value="">전체 상태</option>
          {Object.entries(LABELS).map(([key,label])=><option key={key} value={key}>{label}</option>)}
        </select></label>
      </div>
      {summary&&<><div className="conflict-counts" aria-label="시세 충돌 현황">
        {(["PENDING","CORRECTED","KEEP_EXISTING"] as const).map(key=><div key={key}><span>{LABELS[key]}</span><strong>{summary.counts[key]}</strong></div>)}
      </div><p className="real-muted">집계 {summary.total}건 · 종목/거래일 기준 전체 상태 · 목록과 집계는 별도 조회 시점</p></>}
      {page&&<>
        {page.items.length===0&&<p className="real-empty">선택 조건의 충돌 이력이 없습니다.</p>}
        {page.items.map(row=><div className="conflict-list-row" key={row.conflict_id}>
          <div><strong>{options.get(row.instrument_id)??row.symbol} · {row.session_date}</strong>
            <div className="real-muted">{row.market} · {row.different_fields.map(f=>FIELD_LABELS[f.toLowerCase() as keyof typeof FIELD_LABELS]).join(", ")} 불일치 · {LABELS[row.state]}</div>
          </div>
          <button type="button" className="button secondary" disabled={working||selected===row.conflict_id} aria-pressed={selected===row.conflict_id}
            onClick={()=>{setDetail(null);resetApproval();setSelected(row.conflict_id);}}>상세 비교</button>
        </div>)}
        <div className="real-item-actions">
          <button type="button" disabled={locked||offset===0} onClick={()=>changePage(Math.max(0,offset-PAGE_SIZE))}>이전</button>
          <span>{Math.floor(offset/PAGE_SIZE)+1} 페이지</span>
          <button type="button" disabled={locked||!page.has_more||offset+PAGE_SIZE>MAX_OFFSET} onClick={()=>changePage(offset+PAGE_SIZE)}>다음</button>
        </div>
      </>}
      {detailLoading&&<p role="status">충돌 상세 확인 중입니다.</p>}
      {detailError&&<p className="real-error" role="alert">{detailError}</p>}
      {detail&&detail.conflict_id===selected&&<div className="conflict-detail" aria-label="충돌 상세 비교">
        <h4>{detail.symbol} · {detail.session_date} · {LABELS[detail.state]}</h4>
        <p className="real-muted">원주가 · {detail.currency} · PARTIAL · 최종 확정 미검증</p>
        <div className="conflict-table-scroll"><table className="conflict-table">
          <thead><tr><th scope="col">항목</th><th scope="col">기존</th><th scope="col">신규 수신</th><th scope="col">현재 DB</th></tr></thead>
          <tbody>{FIELDS.map(k=><tr key={k} className={detail.different_fields.includes(k.toUpperCase())?"conflict-different":""}>
            <th scope="row">{FIELD_LABELS[k]}{detail.different_fields.includes(k.toUpperCase())?" · 불일치":""}</th>
            <td>{detail.old[k]}</td><td>{detail.incoming[k]}</td><td>{detail.current[k]}</td>
          </tr>)}</tbody>
        </table></div>
        <div className="real-item-values">
          <span>기존 수신 <b>{stamp(detail.old_fetched_at)}</b></span>
          <span>신규 수신 <b>{stamp(detail.incoming_fetched_at)}</b></span>
          <span>현재 DB 수신 <b>{stamp(detail.current_fetched_at)}</b></span>
          <span>충돌 발견 <b>{stamp(detail.detected_at)}</b></span>
          <span>기존 값 일치 <b>{detail.baseline_matches?"일치":"변경됨"}</b></span>
        </div>
        {detail.resolution&&<div className="conflict-audit" role="group" aria-label="정정 감사 이력">
          <strong>정정 감사 이력</strong>
          <p>결정: {LABELS[detail.resolution.decision]} · {stamp(detail.resolution.resolved_at)}</p>
          <p>승인 ID: <code>{detail.resolution.approval_id}</code></p>
          <p>근거 SHA256: <code>{detail.resolution.evidence_sha256}</code></p>
        </div>}
        {detail.state==="PENDING"&&<>
          {!detail.review_candidate&&<p className="real-error">현재 상태에서는 검토 승인을 발급할 수 없습니다. 종목 등록 또는 기존 시세 변경 여부를 확인하세요.</p>}
          <fieldset disabled={!canWrite||working||!!approval} className="conflict-review-fields">
            <legend>검토 결정</legend>
            <label><input type="radio" name="md06-decision" checked={choice==="KEEP_EXISTING"} onChange={()=>setChoice("KEEP_EXISTING")}/> 기존 값 유지</label>
            <label><input type="radio" name="md06-decision" checked={choice==="CORRECTED"} onChange={()=>setChoice("CORRECTED")}/> 신규 수신 시세로 정정</label>
            <label>검토 근거<textarea aria-label="검토 근거" maxLength={2048} rows={3} value={evidence} onChange={e=>setEvidence(e.target.value)} placeholder="확인 출처와 판단 근거 (인증정보 입력 금지)"/></label>
            <p className="real-muted">서버는 근거 해시만 보존하며 시세 정확성을 독립적으로 검증하지 않습니다.</p>
            <label><input type="checkbox" checked={reviewed} onChange={e=>setReviewed(e.target.checked)}/> 기존·신규 시세와 검토 근거를 확인했습니다.</label>
            <button type="button" className="button secondary" disabled={!canWrite||working||!!approval||!reviewed||!evidence.trim()} onClick={prepare}>승인 요청</button>
          </fieldset>
          {approval&&<div className="conflict-audit">
            <strong>최종 승인 · {LABELS[approval.decision]}</strong>
            <p>남은 시간: {remaining}초</p>
            <p>승인 ID: <code>{approval.approval_id}</code></p>
            <p>근거 SHA256: <code>{approval.evidence_sha256}</code></p>
            <label><input type="checkbox" checked={confirmed} disabled={working||remaining===0} onChange={e=>setConfirmed(e.target.checked)}/> 이 결정을 실제로 적용하는 데 동의합니다.</label>
            <div className="real-item-actions">
              <button type="button" className="button primary" disabled={working||!canConfirm(cap,detail,approval,deadline,now,confirmed)} onClick={finish}>최종 처리</button>
              <button type="button" disabled={working} onClick={reload}>승인 폐기 및 다시 조회</button>
            </div>
            {remaining===0&&<p className="real-error">승인이 만료되었습니다. 다시 검토하세요.</p>}
          </div>}
        </>}
      </div>}
    </>}
  </section>;
}
