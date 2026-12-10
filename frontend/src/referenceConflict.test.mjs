import test from "node:test";
import assert from "node:assert/strict";
import { ReferenceConflictError } from "./realPortfolioApi.ts";
import { loadReferenceAnalysis } from "./referenceAnalysis.ts";
import { loadReferenceAssessment } from "./referenceAssessment.ts";
import { loadReferenceBacktest } from "./referenceBacktest.ts";

test("all three analysis adapters map conflict denials to static review message", async () => {
  const id="22222222-2222-4222-8222-222222222222";
  const original=globalThis.fetch;
  const calls=[];
  globalThis.fetch=async (url,options)=>{
    calls.push(url);
    assert.equal(options.method,"GET");
    assert.equal(options.cache,"no-store");
    return {ok:false,status:409,json:async()=>({
      error:{code:"REFERENCE_PRICE_CONFLICT_REVIEW_REQUIRED",message:"PRIVATE_SENTINEL"}
    })};
  };
  try {
    for (const load of [
      ()=>loadReferenceAnalysis(id,"KRW",30),
      ()=>loadReferenceAssessment(id),
      ()=>loadReferenceBacktest(id,undefined,true),
    ]) await assert.rejects(load, error=>{
      assert.ok(error instanceof ReferenceConflictError);
      assert.match(error.message,/미해결 시세 충돌/);
      assert.ok(!error.message.includes("PRIVATE_SENTINEL"));
      return true;
    });
    assert.equal(calls.length,3);
  } finally {globalThis.fetch=original;}
});
