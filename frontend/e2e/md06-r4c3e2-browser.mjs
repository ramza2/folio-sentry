/** Real browser + production API, only against the disposable CI HTTPS edge. */
import assert from "node:assert/strict";
import { readFile, writeFile, unlink } from "node:fs/promises";
import { chromium } from "playwright";
import { parseCapability, parseSummary, parsePage } from "../src/conflictReview.ts";

const origin="https://127.0.0.1:18443";
const dir=process.env.FOLIO_E2_DIR;
const stage=process.argv[2];
if(process.env.GITHUB_ACTIONS!=="true"||process.env.RUNNER_ENVIRONMENT!=="github-hosted"
  ||!dir||!/^[0-9a-f]{32}$/.test(process.env.FOLIO_E2_TOKEN??"")
  ||!["hold","desktop","mobile","before-restart","after-restart"].includes(stage))
  throw new Error("E2_DISPOSABLE_BROWSER_GUARD_REQUIRED");
const password="ci-only-e2-synthetic-owner-password!";
const username="ci-rehearsal-owner";
const root="/api/v1/market-data";
const restartFile=dir+"/restart.json";
const browser=await chromium.launch({headless:true,channel:"chrome"});
const mobile=stage==="mobile";
const previous=stage==="after-restart"?JSON.parse(await readFile(restartFile,"utf8")):null;
const context=await browser.newContext({
  ignoreHTTPSErrors:true, locale:"ko-KR",viewport:mobile?{width:390,height:844}:{width:1440,height:900},
  ...(previous?{storageState:previous.storage}:{}),
});
const page=await context.newPage();
const errors=[];
const blocked=[];
const httpFacts=[];
page.on("pageerror",()=>errors.push("BROWSER_PAGE_ERROR"));
page.on("response",response=>{
  const url=new URL(response.url());
  if(url.origin!==origin)return;
  const path=url.pathname;
  let kind=null;
  if(path===root+"/conflict-capabilities")kind="capabilities";
  else if(path===root+"/conflicts/summary")kind="summary";
  else if(path===root+"/conflicts")kind="list";
  else if(path.startsWith(root+"/conflicts/"))kind="detail_or_review";
  else if(/^\/api\/v1\/tracked\/[^/]+\/reference-/.test(path))kind="reference";
  if(kind && httpFacts.length<40)httpFacts.push(kind+":"+response.status());
});
await context.route("**/*",route=>{
  const url=new URL(route.request().url());
  if(url.origin!==origin){blocked.push("EXTERNAL_REQUEST");return route.abort();}
  if(/\/api\/v1\/.*(?:manual-current|manual-daily|manual-reference)/.test(url.pathname)
      && route.request().method()!=="GET"){
    blocked.push("PROVIDER_REQUEST");return route.abort();
  }
  return route.continue();
});
const api=context.request;
const check=async(res,status)=>{
  res=await res;
  assert.equal(res.status(),status,"E2_HTTP_STATUS_MISMATCH");
  // Production Nginx and the API both emit no-store. HTTP clients may
  // combine repeated headers into one comma-separated field; accept only
  // one or more no-store directives, never a cacheable directive.
  const cache=res.headers()["cache-control"];
  assert.ok(typeof cache==="string" && cache.split(",").every(v=>v.trim().toLowerCase()==="no-store"),
    "E2_CACHE_CONTROL_MISMATCH");
  return res.json();
};
const get=path=>check(api.get(origin+path),200);
const post=(path,data,csrf,status=200)=>check(api.post(origin+path,{data,headers:{Origin:origin,"X-CSRF-Token":csrf}}),status);
async function login(){
  await page.goto(origin,{waitUntil:"domcontentloaded"});
  await page.getByLabel("아이디").fill(username);
  await page.getByLabel("비밀번호").fill(password);
  await page.getByRole("button",{name:"로그인",exact:true}).click();
  await page.getByRole("heading",{name:"대시보드",exact:true}).waitFor();
  assert.equal(await page.evaluate(()=>window.isSecureContext&&!!crypto.subtle),true);
  const cookies=await context.cookies(origin);
  assert.ok(cookies.some(c=>c.secure&&c.httpOnly&&c.sameSite==="Strict"));
  return (await get("/api/v1/auth/me")).csrf_token;
}
async function portfolio(){
  if(mobile)await page.locator(".mobile-menu").click();
  await page.locator("nav").getByRole("button",{name:"실제 종목 관리",exact:true}).click();
  await page.getByRole("heading",{name:"실제 종목 관리",exact:true,level:2}).waitFor();
}
// Capture actual UI-originated GET statuses, not just independent API calls.
async function expectConflictReads(action){
  const paths=["/conflict-capabilities","/conflicts/summary","/conflicts"];
  const pending=paths.map(path=>page.waitForResponse(response=>{
    const url=new URL(response.url());
    return url.origin===origin && url.pathname===root+path
      && response.request().method()==="GET";
  }));
  const responses=await Promise.all([...pending,action()]);
  for(const response of responses.slice(0,paths.length)){
    assert.equal(response.status(),200,"E2_CONFLICT_BROWSER_GET_STATUS");
  }
  console.log("FOLIOSENTRY_MD06_R4D6_BROWSER_CONFLICT_GET_PASS");
}
// The earlier E2 asserted only the detail table container. Detect page-wide
// intrinsic sizing/overflow, including the existing long KIS warning.
async function assertPortfolioWidth(label){
  await page.evaluate(async()=>{await document.fonts.ready;});
  const facts=await page.evaluate(()=>{
    window.scrollTo(0,window.scrollY);
    const doc=document.documentElement;
    const width=doc.clientWidth;
    const warnings=[...document.querySelectorAll(".real-page .real-warning")];
    const textFits=warnings.every(node=>{
      const outer=node.getBoundingClientRect();
      const range=document.createRange();
      range.selectNodeContents(node);
      return [...range.getClientRects()].every(rect=>
        rect.left>=outer.left-1 && rect.right<=outer.right+1);
    });
    return {width,viewport:window.innerWidth,documentWidth:doc.scrollWidth,
      bodyWidth:document.body.scrollWidth,warnings:warnings.length,textFits};
  });
  console.log("E2_PORTFOLIO_WIDTH "+JSON.stringify({label,...facts}));
  assert.ok(facts.warnings>=1 && facts.textFits &&
    facts.documentWidth<=facts.width+1 && facts.bodyWidth<=facts.width+1,
    "E2_PORTFOLIO_HORIZONTAL_OVERFLOW");
}
async function openPanel(symbol){
  await expectConflictReads(()=>page.getByRole("button",{name:"충돌 이력 조회",exact:true}).click());
  const panel=page.getByRole("region",{name:"시세 충돌 관리",exact:true});
  await panel.waitFor();
  // A named combobox avoids ambiguous implicit labels containing options.
  await panel.getByRole("combobox",{name:"종목",exact:true}).waitFor();
  assert.equal(await panel.getByRole("alert").count(),0,"E2_PANEL_LOAD_ERROR");
  assert.equal(await panel.getByRole("combobox",{name:"처리 상태",exact:true}).count(),1);
  assert.equal(await panel.getByLabel("거래일",{exact:true}).count(),1);
  const row=panel.locator(".conflict-list-row").filter({hasText:symbol});
  await row.getByRole("button",{name:"상세 비교",exact:true}).click();
  await panel.getByRole("heading",{name:new RegExp(symbol+" .*미해결")}).waitFor();
  return panel;
}
async function choose(panel,correct){
  await panel.getByLabel(correct?"신규 수신 시세로 정정":"기존 값 유지",{exact:true}).check();
  await panel.getByLabel("검토 근거",{exact:true}).fill("CI synthetic browser evidence");
  await panel.getByLabel("기존·신규 시세와 검토 근거를 확인했습니다.",{exact:true}).check();
  await panel.getByRole("button",{name:"승인 요청",exact:true}).click();
  const final=panel.getByRole("button",{name:"최종 처리",exact:true});
  await final.waitFor();
  assert.equal(await final.isDisabled(),true);
  await panel.getByLabel("이 결정을 실제로 적용하는 데 동의합니다.",{exact:true}).check();
  await final.click();
  await panel.getByRole("status").filter({hasText:"서버 처리 응답을 확인했습니다"}).waitFor();
}
async function conflict(symbol){
  const body=await get(root+"/conflicts");
  const found=body.items.filter(r=>r.symbol===symbol);
  assert.equal(found.length,1);
  return found[0];
}
async function history(row){
  return get("/api/v1/tracked/"+row.tracked_id+"/reference-history");
}
async function preview(row,csrf){
  return post(root+"/conflicts/"+row.conflict_id+"/approval",{
    decision:"KEEP_EXISTING",snapshot_sha256:row.snapshot_sha256,
    evidence_text:"CI-only restart approval",confirm_review:true},csrf);
}
try{
  assert.equal((await api.get(origin+root+"/conflicts")).status(),previous?200:401);
  const csrf=previous?previous.csrf:await login();
  // Independently validate real wire payloads with the exact frontend
  // parser, rather than replacing API responses or guessing at a UI timeout.
  const cap=parseCapability(await get(root+"/conflict-capabilities"));
  const summary=parseSummary(await get(root+"/conflicts/summary"));
  const listed=parsePage(await get(root+"/conflicts?limit=20&offset=0"),
    {instrument_id:"",session_date:"",state:""},0);
  assert.equal(summary.total,4,"E2_CONFLICT_TOTAL_MISMATCH");
  assert.equal(listed.items.length,4,"E2_CONFLICT_LIST_MISMATCH");
  console.log("E2_REAL_WIRE_CONTRACT_PASS stage="+stage);
  const md08=await get(root+"/long-history-capabilities");
  assert.equal(md08.execution_allowed,false);
  assert.equal(md08.live_https_runtime_activated,false);
  if(stage==="hold"){
    assert.equal(cap.conflict_review_enabled,true);
    assert.equal(cap.resolution_allowed,false);
    await portfolio();
    // Reproduce the operating read-only empty-list state using a filter:
    // at hold stage the four synthetic conflicts are all still pending.
    await page.setViewportSize({width:390,height:844});
    await page.locator(".real-page > .real-warning").waitFor();
    await assertPortfolioWidth("hold-390-before-panel");
    await expectConflictReads(()=>page.getByRole("button",{name:"충돌 이력 조회",exact:true}).click());
    const emptyPanel=page.getByRole("region",{name:"시세 충돌 관리",exact:true});
    const status=emptyPanel.getByRole("combobox",{name:"처리 상태",exact:true});
    await status.waitFor();
    await expectConflictReads(()=>status.selectOption("CORRECTED"));
    await emptyPanel.getByText("선택 조건의 충돌 이력이 없습니다.",{exact:true}).waitFor();
    await emptyPanel.getByText("조회 전용 · 운영 정정 차단",{exact:true}).waitFor();
    await assertPortfolioWidth("hold-390-empty");
    // 375px also covers the effective width reported with classic scrollbars.
    await page.setViewportSize({width:375,height:844});
    await assertPortfolioWidth("hold-375-empty");
    await emptyPanel.getByRole("button",{name:"닫기",exact:true}).click();
    await page.setViewportSize({width:390,height:844});
    const panel=await openPanel("880041");
    await assertPortfolioWidth("hold-390-detail");
    console.log("FOLIOSENTRY_MD06_R4D6_MOBILE_OVERFLOW_PASS");
    assert.equal(await panel.getByRole("button",{name:"승인 요청",exact:true}).isDisabled(),true);
    assert.equal(await panel.getByLabel("검토 근거",{exact:true}).isDisabled(),true);
    const r=await conflict("880041");
    const denial=await post(root+"/conflicts/"+r.conflict_id+"/approval",{
      decision:"CORRECTED",snapshot_sha256:r.snapshot_sha256,evidence_text:"CI denial",confirm_review:true},csrf,503);
    assert.equal(denial.error.code,"MD06_REVIEW_LIVE_ACTIVATION_REQUIRED");
    console.log("FOLIOSENTRY_MD06_R4C3E2_BROWSER_READ_ONLY_HOLD_PASS");
  }else{
    assert.equal(cap.resolution_allowed,true);
    assert.equal(cap.live_resolution_activated,true);
    if(stage==="desktop"){
      const r=await conflict("880041");
      assert.equal((await history(r)).conflict_review_status,"REVIEW_REQUIRED");
      for(const suffix of ["indicators","assessment","backtest"]){
        const b=await check(api.get(origin+"/api/v1/tracked/"+r.tracked_id+"/reference-"+suffix),409);
        assert.equal(b.error.code,"REFERENCE_PRICE_CONFLICT_REVIEW_REQUIRED");
      }
      await portfolio();
      await page.getByRole("button",{name:"CI synthetic 880041 저장 일봉 차트",exact:true}).click();
      const chart=page.getByRole("region",{name:"저장된 참고 일봉 차트",exact:true});
      await chart.getByText("미해결 시세 충돌 거래일:",{exact:false}).waitFor();
      const select=chart.getByRole("combobox",{name:"거래일 선택",exact:true});
      const option=select.locator("option").filter({hasText:r.session_date});
      await select.selectOption(await option.getAttribute("value"));
      await chart.getByRole("button",{name:"선택 거래일 충돌 검토",exact:true}).click();
      const panel=page.getByRole("region",{name:"시세 충돌 관리",exact:true});
      await panel.getByRole("button",{name:"상세 비교",exact:true}).click();
      const close=panel.getByRole("row").filter({hasText:"종가 · 불일치"});
      await close.waitFor();
      assert.deepEqual(await close.locator("td").allTextContents(),["105.00000000","106.00000000","105.00000000"]);
      await choose(panel,true);
      await chart.getByRole("img",{name:"저장된 참고 일봉 캔들 및 거래량 차트",exact:true}).waitFor();
      assert.equal(await chart.getByText("미해결 시세 충돌 거래일:",{exact:false}).count(),0);
      const after=await conflict("880041");
      assert.equal(after.state,"CORRECTED");
      assert.equal(after.current.close,"106.00000000");
      assert.equal((await history(after)).conflict_review_status,"NO_PENDING_CONFLICTS");
      for(const suffix of ["indicators","assessment","backtest"])
        await get("/api/v1/tracked/"+r.tracked_id+"/reference-"+suffix);
      const replay=await post(root+"/conflicts/"+after.conflict_id+"/resolve",
        {approval_id:after.resolution.approval_id,confirm_resolution:true},csrf,409);
      assert.equal(replay.error.code,"MD06_REVIEW_APPROVAL_INVALID");
      console.log("FOLIOSENTRY_MD06_R4C3E2_DESKTOP_CORRECTION_PASS");
    }else if(stage==="mobile"){
      await portfolio();
      const panel=await openPanel("880042");
      const table=panel.locator(".conflict-table-scroll");
      await table.waitFor();
      assert.ok(await table.evaluate(e=>e.clientWidth>0&&e.getBoundingClientRect().right<=window.innerWidth+2));
      await assertPortfolioWidth("mobile-390-resolution-detail");
      await choose(panel,false);
      const after=await conflict("880042");
      assert.equal(after.state,"KEEP_EXISTING");
      assert.equal(after.current.close,"105.00000000");
      await panel.locator(".conflict-list-row").filter({hasText:"880042"})
        .getByRole("button",{name:"상세 비교",exact:true}).click();
      await panel.getByRole("group",{name:"정정 감사 이력",exact:true}).waitFor();
      console.log("FOLIOSENTRY_MD06_R4C3E2_MOBILE_KEEP_PASS");
    }else if(stage==="before-restart"){
      const row=await conflict("880044");
      const a=await preview(row,csrf);
      await writeFile(restartFile,JSON.stringify({storage:await context.storageState(),csrf,row,approval:a}),{mode:0o600,flag:"wx"});
      console.log("FOLIOSENTRY_MD06_R4C3E2_RESTART_APPROVAL_ISSUED");
    }else{
      const row=await conflict("880044");
      assert.equal(row.state,"PENDING");
      const old=await post(root+"/conflicts/"+row.conflict_id+"/resolve",
        {approval_id:previous.approval.approval_id,confirm_resolution:true},csrf,409);
      assert.equal(old.error.code,"MD06_REVIEW_APPROVAL_INVALID");
      const a=await preview(row,csrf);
      const result=await post(root+"/conflicts/"+row.conflict_id+"/resolve",
        {approval_id:a.approval_id,confirm_resolution:true},csrf);
      assert.equal(result.state,"KEEP_EXISTING");
      await unlink(restartFile);
      console.log("FOLIOSENTRY_MD06_R4C3E2_RESTART_REPLAY_PASS");
    }
  }
  if(stage!=="before-restart")await post("/api/v1/auth/logout",{},csrf);
  assert.deepEqual(errors,[]);
  assert.deepEqual(blocked,[]);
}catch(error){
  // Diagnostics only from the synthetic browser: no body, credentials,
  // raw values, hashes, session state, screenshots, or arbitrary DOM text.
  const panel=page.getByRole("region",{name:"시세 충돌 관리",exact:true});
  const facts=await panel.evaluateAll(nodes=>nodes.map(n=>({
    selectCount:n.querySelectorAll("select").length,
    rowCount:n.querySelectorAll(".conflict-list-row").length,
    alertCount:n.querySelectorAll('[role="alert"]').length,
    detailCount:n.querySelectorAll(".conflict-detail").length,
    loading:n.textContent.includes("충돌 관리 상태를 확인 중입니다."),
    invalidContract:n.textContent.includes("시세 충돌 응답 검증에 실패했습니다."),
    disabled:n.textContent.includes("충돌 관리 기능이 비활성화되어 있습니다."),
  }))).catch(()=>[]);
  console.log("E2_BROWSER_DIAGNOSTICS "+JSON.stringify({stage,facts,httpFacts,
    pageErrorCount:errors.length,blockedCount:blocked.length}));
  throw error;
}finally{
  await context.close();
  await browser.close();
}
