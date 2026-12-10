import test from "node:test";
import assert from "node:assert/strict";
import { createHash } from "node:crypto";
import { parseCapability, parseConflict, parseSummary, parsePage, parseApproval,
  parseReceipt, canResolve, canConfirm, loadCapability, loadPage, loadSummary,
  loadDetail, issueApproval, resolveApproval, PAGE_SIZE } from "./conflictReview.ts";

const id="22222222-2222-4222-8222-222222222222";
const iid="33333333-3333-4333-8333-333333333333";
const aid="44444444-4444-4444-8444-444444444444";
const oldStamp="2026-11-24T00:00:00.000001+00:00";
const newStamp="2026-11-24T00:01:00+00:00";
const p={open:"100.00000000",high:"110.00000000",low:"90.00000000",close:"105.00000000",volume:"123"};
const sample=()=>({
  conflict_id:id,price_bar_id:aid,instrument_id:iid,tracked_id:iid,
  market:"KR",symbol:"005930",currency:"KRW",session_date:"2026-11-23",
  state:"PENDING",active:true,old:{...p},incoming:{...p,close:"106.00000000"},current:{...p},
  old_fetched_at:oldStamp,incoming_fetched_at:newStamp,current_fetched_at:oldStamp,
  detected_at:newStamp,different_fields:["CLOSE"],baseline_matches:true,review_candidate:true,
  resolution:null,reference_only:true,quality_status:"PARTIAL",is_final:false,trade_signal:null,
  alert_allowed:false,snapshot_sha256:"a".repeat(64),
});
const cap={conflict_review_enabled:true,resolution_allowed:false,live_resolution_activated:false,
  approval_ttl_seconds:300,reference_only:true};
const live={...cap,resolution_allowed:true,live_resolution_activated:true};
const f={instrument_id:iid,session_date:"2026-11-23",state:"PENDING"};
const evidence="CI synthetic review";
const hash=createHash("sha256").update(evidence).digest("hex");
const approval={approval_id:aid,conflict_id:id,decision:"CORRECTED",snapshot_sha256:"a".repeat(64),
  evidence_sha256:hash,expires_in_seconds:300,reference_only:true};
const receipt={conflict_id:id,state:"CORRECTED",approval_id:aid,evidence_sha256:hash,
  reference_only:true,trade_signal:null,alert_allowed:false};
const page={items:[sample()],limit:PAGE_SIZE,offset:0,has_more:false,reference_only:true};
const summary={counts:{PENDING:1,KEEP_EXISTING:0,CORRECTED:0},total:1,reference_only:true};

test("strict capability and default-off/live hold gates",()=>{
  assert.deepEqual(parseCapability(cap),cap);
  assert.equal(canResolve(cap,sample()),false);
  assert.equal(canResolve(null,sample()),false);
  assert.equal(canResolve(live,sample()),true);
  assert.equal(canResolve(live,{...sample(),review_candidate:false}),false);
  for(const c of [{...cap,resolution_allowed:true},{...live,conflict_review_enabled:false},
    {...cap,approval_ttl_seconds:600},{...cap,unexpected:true}])assert.throws(()=>parseCapability(c));
});
test("exact OHLCV, identity, receipt precision and audit contracts",()=>{
  assert.deepEqual(parseConflict(sample(),id),sample());
  const resolved={...sample(),state:"CORRECTED",current:{...sample().incoming},current_fetched_at:newStamp,
    baseline_matches:false,review_candidate:false,resolution:{approval_id:aid,decision:"CORRECTED",
      evidence_sha256:hash,resolved_at:newStamp}};
  assert.deepEqual(parseConflict(resolved),resolved);
  for(const change of [
    x=>x.incoming.close="111", x=>x.old.volume="1.1", x=>x.old.open=100,
    x=>x.different_fields=["OPEN"],x=>x.baseline_matches=false,
    x=>x.current_fetched_at="2026-11-24T00:00:00.000002+00:00",
    x=>x.is_final=true,x=>x.alert_allowed=true,x=>x.trade_signal="BUY",
    x=>x.currency="USD",x=>x.session_date="2026-11-31",x=>x.state="CORRECTED",
    x=>x.resolution=resolved.resolution,x=>x.snapshot_sha256="0".repeat(64),
    x=>x.incoming_fetched_at="2026-11-23T00:00:00+00:00",
  ]){const row=sample();change(row);assert.throws(()=>parseConflict(row));}
  assert.throws(()=>parseConflict(sample(),iid));
});
test("summary and bounded filtered page",()=>{
  assert.deepEqual(parseSummary(summary),summary);
  assert.deepEqual(parsePage(page,f,0),page);
  assert.throws(()=>parseSummary({...summary,total:0}));
  assert.throws(()=>parseSummary({...summary,counts:{...summary.counts,PENDING:-1}}));
  assert.throws(()=>parsePage({...page,items:[sample(),sample()]},f,0));
  assert.throws(()=>parsePage({...page,has_more:true},f,0));
  assert.throws(()=>parsePage(page,{...f,instrument_id:id},0));
  assert.throws(()=>parsePage(page,f,20));
});
test("approval and receipt require exact identity, snapshot, choice and evidence hash",()=>{
  assert.deepEqual(parseApproval(approval,sample(),"CORRECTED",hash),approval);
  assert.deepEqual(parseReceipt(receipt,approval),receipt);
  for(const v of [{...approval,decision:"KEEP_EXISTING"},{...approval,snapshot_sha256:"b".repeat(64)},
    {...approval,evidence_sha256:"b".repeat(64)},{...approval,expires_in_seconds:0},
    {...approval,conflict_id:iid}])assert.throws(()=>parseApproval(v,sample(),"CORRECTED",hash));
  assert.throws(()=>parseReceipt({...receipt,approval_id:iid},approval));
  assert.throws(()=>parseReceipt({...receipt,state:"KEEP_EXISTING"},approval));
  assert.equal(canConfirm(live,sample(),approval,100,99,true),true);
  assert.equal(canConfirm(live,sample(),approval,100,100,true),false);
  assert.equal(canConfirm(live,sample(),approval,100,99,false),false);
  assert.equal(canConfirm(cap,sample(),approval,100,99,true),false);
  assert.equal(canConfirm(live,{...sample(),snapshot_sha256:"b".repeat(64)},approval,100,99,true),false);
});
test("protected GETs and explicit two-step POSTs; disabled state sends nothing",async()=>{
  const original=globalThis.fetch, calls=[];
  globalThis.fetch=async(url,options)=>{
    calls.push({url,options});
    assert.equal(options.credentials,"same-origin");
    assert.equal(options.cache,"no-store");
    let data=url.endsWith("conflict-capabilities")?cap:url.includes("/summary?")?summary:
      url.includes("/conflicts?")?page:url.endsWith("/approval")?approval:url.endsWith("/resolve")?receipt:sample();
    return {ok:true,status:200,json:async()=>data};
  };
  try{
    const csrf="c".repeat(32);
    await assert.rejects(()=>issueApproval(cap,sample(),"CORRECTED",evidence,true,csrf));
    await assert.rejects(()=>resolveApproval(cap,sample(),approval,performance.now()+10000,true,csrf));
    assert.equal(calls.length,0);
    await loadCapability();await loadSummary(f);await loadPage(f,0);await loadDetail(id);
    assert.equal(calls.length,4);
    assert.ok(calls.every(c=>c.options.method==="GET"));
    assert.ok(!calls[1].url.includes("state="));
    assert.ok(calls[2].url.includes("state=PENDING"));
    await issueApproval(live,sample(),"CORRECTED",evidence,true,csrf);
    await resolveApproval(live,sample(),approval,performance.now()+10000,true,csrf);
    assert.equal(calls.length,6);
    for(const c of calls.slice(4)){
      assert.equal(c.options.method,"POST");
      assert.equal(c.options.headers["X-CSRF-Token"],csrf);
    }
    assert.deepEqual(JSON.parse(calls[4].options.body),{decision:"CORRECTED",
      snapshot_sha256:sample().snapshot_sha256,evidence_text:evidence,confirm_review:true});
    assert.deepEqual(JSON.parse(calls[5].options.body),{approval_id:aid,confirm_resolution:true});
  }finally{globalThis.fetch=original;}
});
test("stale approval errors are static and never retried",async()=>{
  const old=globalThis.fetch;let calls=0;
  globalThis.fetch=async()=>{calls++;return {ok:false,status:409,json:async()=>({
    error:{code:"MD06_REVIEW_SNAPSHOT_STALE",message:"PRIVATE_SENTINEL"}})};};
  try {
    await assert.rejects(()=>resolveApproval(live,sample(),approval,performance.now()+10000,true,"c".repeat(32)),
      e=>e.message.includes("변경")&&!e.message.includes("PRIVATE_SENTINEL"));
    assert.equal(calls,1);
  }finally{globalThis.fetch=old;}
});
