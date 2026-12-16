"""F4B2 real create/start and commit/progress boundaries (hosted CI only).

Reuse F4B1 disposable DB, actual watchdog, PID1, TLS relays and collector.
No real systemd observation, operating config, external HTTPS or live gate.
"""
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import time
from unittest.mock import patch

from app.md08_c5f4b_protocol import require_ci_protocol, KEY
require_ci_protocol()
if os.environ.get("FOLIOSENTRY_MD08F4B2_BOUNDARY_TEST")!="yes":
    raise SystemExit("F4B2_ISOLATED_FIXTURE_REQUIRED")

import test_md08f4b1_watchdog_collector_isolated_ci as b1
from app.md08_c4b_oneshot import OneshotError, LABEL_RUN_ID
from app.md08_progress_store import Md08ProgressStore, STATE_FILE

CASES=("md06_after_create","backup_after_create","snapshot_after_create",
       "snapshot_before_commit","progress_replace_after_commit")


def fingerprint(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def alter_snapshot(mounts):
    # Same valid JSON, different exact bytes. Preserve file ownership/mode;
    # only a disposable scratch observation changes, not the system timer.
    path=mounts.host_kis_shared/"md06-host-observation.json"
    data=path.read_bytes()
    assert json.loads(data)==json.loads(data+b"\n")
    previous=fingerprint(path)
    temp=path.with_name(".f4b2-observation-"+secrets.token_hex(8))
    try:
        fd=os.open(temp,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW,0o600)
        with os.fdopen(fd,"wb") as stream:
            stream.write(data+b"\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp,path)
        fd=os.open(path.parent,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    finally:
        temp.unlink(missing_ok=True)
    assert fingerprint(path)!=previous


def fixture_for(case):
    assert case in CASES
    class BoundaryFixture(b1.Fixture):
        priority_probe=False

        def start(self, **kwargs):
            self.created=[]
            self.exited=[]
            self.injected=False
            self.child_codes=[]
            result=super().start(**kwargs)
            original=b1.watchdog._container_identity

            def inspect_identity(item,plan,cid):
                original(item,plan,cid)
                state=item["State"]
                if state["Status"]=="created":
                    self.created.append(cid)
                    assert state["StartedAt"].startswith("0001-01-01T00:00:00")
                    assert state["Running"] is False
                    if case.endswith("_after_create") and not self.injected:
                        # Only after a real Docker create returned a full
                        # CID and original image/name/label identity passed.
                        assert (self.registry/"pending.json").is_file()
                        assert self.credential and self.dials==0
                        if case=="snapshot_after_create":
                            alter_snapshot(self.mounts)
                        else:
                            unit=("foliosentry-collect@KR.service" if case=="md06_after_create"
                                  else "foliosentry-backup.service")
                            self.table_ref[0][unit].update(ActiveState="active",SubState="running")
                        self.injected=True
                        print("F4B2_AFTER_REAL_CREATE="+case,flush=True)
                elif state["Status"]=="exited":
                    self.exited.append(cid)
                    # Inspect raw stdout only in memory. Retain an allowlist
                    # of fixed child codes, never print Docker logs wholesale.
                    lines=b1.docker("logs",cid,timeout=5).splitlines()
                    self.child_codes.extend(line for line in lines if line in (
                        "MD08C3_ERROR=MD08_C4B_SNAPSHOT_DIGEST_MISMATCH",
                        "MD08C3_ERROR=MD08_F4B2_PRECOMMIT_SNAPSHOT_DENIED",
                        "MD08C3_ERROR=MD08_C2_PROGRESS_SAVE_FAILED",
                        "MD08C3_F4B2_PROGRESS_REPLACE_FAULT=YES",
                        "MD08C4B_STATUS=ONESHOT_SUPERVISOR_DONE EXIT=1 TIMEOUT=no GROUP_EXITED=yes SNAPSHOT_BOUND=yes"))
                return None
            self.stack.enter_context(patch.object(b1.watchdog,"_container_identity",inspect_identity))
            return result

        def on_request(self):
            if case=="snapshot_before_commit":
                assert not self.injected
                alter_snapshot(self.mounts)
                self.injected=True
                print("F4B2_SNAPSHOT_CHANGED_DURING_GET=YES",flush=True)

        def verify_outcome(self,stdout):
            # None of these negative scenarios may return a success receipt.
            raise OneshotError("MD08_F4B2_UNEXPECTED_SUCCESS")
    return BoundaryFixture


def assert_pending_blocks_retry(fixture,evidence,hooks,revision,image,run_id):
    pending=fixture.registry/"pending.json"
    assert pending.is_file() and not pending.is_symlink()
    fact=json.loads(pending.read_text())
    assert fact["run_id"]==run_id and fact["scratch"]==evidence.scratch
    assert fact["image_id"]==image and fact["revision"]==revision
    before=fingerprint(pending)
    state=fixture.mounts.host_md08_progress/STATE_FILE
    state_before=fingerprint(state)
    ledger=fixture.mounts.host_kis_shared/"kis-shared-state.json"
    ledger_before=fingerprint(ledger)
    # Fresh run ID and scratch parent, same global registry. No actual
    # second image build, credential, request or Docker launch permitted.
    new_parent=fixture.parent/"retry"
    new_parent.mkdir(mode=0o700)
    with patch.object(b1.watchdog,"_registry_root",lambda:fixture.registry), \
         patch.object(b1.watchdog,"_execute_supervised_synthetic",
                      side_effect=AssertionError("F4B2_RETRY_REACHED_EXECUTION")) as execute:
        try:
            b1.watchdog.execute_supervised_synthetic(parent=new_parent,image_id=image,
                expected_revision=revision,run_id=secrets.token_hex(16),
                synthetic_relays=True,protocol_fixture=hooks)
        except OneshotError as exc:
            assert str(exc)=="MD08_C5D2_UNRESOLVED_RUN"
        else:
            raise AssertionError("F4B2_PENDING_RETRY_ACCEPTED")
        execute.assert_not_called()
    assert fingerprint(pending)==before and fingerprint(state)==state_before
    assert fingerprint(ledger)==ledger_before
    assert not list(new_parent.iterdir())
    print("F4B2_FRESH_RUN_BLOCKED="+evidence.run_id,flush=True)


def verifier(case):
    def verify(f,evidence,hooks,revision,image,run_id):
        print("F4B2_REASON="+case+":"+evidence.reason,flush=True)
        assert evidence.cleanup_verified is True and evidence.synthetic_outcome_seen is False
        assert evidence.container_id and f.created and set(f.created)=={evidence.container_id}
        assert f.closed and not f.directory.exists() and not f.credential
        assert not any(thread.is_alive() for thread in f.threads.values())
        assert not f.server_thread.is_alive()
        assert b1.f4a.credential_clear(f.db)
        assert b1.q(f.db,"SELECT count(*) FROM md08_restricted.approved_window;")=="0"
        assert not b1.docker("ps","-aq","--filter","label="+LABEL_RUN_ID+"="+run_id)
        root=Path(evidence.scratch)
        result=json.loads((root/"watchdog-result.json").read_text())
        assert result["reason"]==evidence.reason and result["cleanup_verified"] is True
        assert json.loads((root/"watchdog-relay-cleanup.json").read_text())["cleanup_verified"] is True
        progress=Md08ProgressStore(f.mounts.host_md08_progress,clock=lambda:b1.QUIET)
        kr=progress.load_progress(KEY)
        us=progress.load_progress("US:AAPL")
        assert kr.job_id==f.job and kr.current_attempt_id==f.attempt
        assert kr.windows_done==kr.next_window_index==kr.inserted_count==kr.unchanged_count==0
        assert us.windows_done==0 and not kr.coverage_verified and not kr.history_end_proven
        assert not list(f.mounts.host_md08_progress.glob(".md08-tmp-*"))
        ledger=json.loads((f.mounts.host_kis_shared/"kis-shared-state.json").read_text())
        if case.endswith("_after_create"):
            expected=("MD08_C4B_SNAPSHOT_DIGEST_MISMATCH" if case=="snapshot_after_create"
                      else "MD08_C5C2_HOST_SNAPSHOT_MISMATCH")
            assert f.injected and evidence.reason==expected
            assert evidence.exit_code is None and not f.exited
            assert not f.requests and not f.sni and f.dials==0
            assert all(obj._attempts==0 for obj in f.objects.values())
            assert len(ledger["requests"])==1 and kr.http_intent_phase=="NONE"
            assert not (f.registry/"pending.json").exists()
            assert not (root/"watchdog-reconciliation.json").exists()
            assert b1.q(f.db,b1.acl.DATA)==f.original_data
            rows="1"
        else:
            assert evidence.reason=="MD08_C5D_WORKER_FAILED" and evidence.exit_code==1
            assert f.exited and set(f.exited)=={evidence.container_id}
            assert f.requests==["GET"] and f.sni==[b1.KIS_HOSTNAME] and not f.handler_errors
            assert f.dials==1 and all(obj._attempts==1 for obj in f.objects.values())
            assert len(ledger["requests"])==2 and kr.http_intent_phase=="REQUEST_ATTEMPTED"
            assert kr.http_intent_attempt_id==f.attempt and kr.http_intent_window_index==0
            assert "MD08C4B_STATUS=ONESHOT_SUPERVISOR_DONE EXIT=1 TIMEOUT=no GROUP_EXITED=yes SNAPSHOT_BOUND=yes" in f.child_codes
            if case=="snapshot_before_commit":
                assert f.injected
                assert "MD08C3_ERROR=MD08_F4B2_PRECOMMIT_SNAPSHOT_DENIED" in f.child_codes
                assert "MD08C3_ERROR=MD08_C4B_SNAPSHOT_DIGEST_MISMATCH" in f.child_codes
                assert b1.q(f.db,b1.acl.DATA)==f.original_data
                rows="1"
            else:
                assert "MD08C3_F4B2_PROGRESS_REPLACE_FAULT=YES" in f.child_codes
                assert "MD08C3_ERROR=MD08_C2_PROGRESS_SAVE_FAILED" in f.child_codes
                assert b1.q(f.db,f"""
                   SELECT count(*) FROM public.price_bar WHERE instrument_id='{b1.INSTRUMENT}'
                   AND session_date='{f.day}' AND timeframe='1d' AND price_basis='RAW'
                   AND source='KIS' AND quality_status='PARTIAL' AND NOT is_final
                   AND source_observed_at IS NULL AND open=100 AND high=110 AND low=90
                   AND close=105 AND volume=123456;
                """)=="1"
                assert b1.q(f.db,b1.acl.DATA.replace("FROM public.price_bar t)",
                    "FROM public.price_bar t WHERE session_date<>'"+str(f.day)+"')"))==f.original_data
                rows="2"
            # Physical cleanup is not reconciliation. Preserve failed raw
            # relay facts without invoking R6 classification on a failed run.
            print("F4B2_RAW_RELAY_ERRORS="+json.dumps(f.errors,sort_keys=True),flush=True)
            reconciliation=json.loads((root/"watchdog-reconciliation.json").read_text())
            assert reconciliation=={"run_id":run_id,"start_attempted":True,
                "cleanup_verified":True,"reason":evidence.reason,"automatic_retry_allowed":False}
            assert_pending_blocks_retry(f,evidence,hooks,revision,image,run_id)
        assert b1.q(f.db,"SELECT count(*) FROM public.price_bar;")==rows
        # The b1 fixture's main still verifies ACL inverse and exact owned
        # container/network/image cleanup before the case marker is printed.
        return rows
    return verify


def main():
    for case in CASES:
        b1.main(fixture_type=fixture_for(case),verify_run=verifier(case),
                progress_fault=(case=="progress_replace_after_commit"))
        print("FOLIOSENTRY_MD08C5F4B2_"+case.upper()+"_PASS",flush=True)
    print("FOLIOSENTRY_MD08C5F4B2_ISOLATED_FAILURE_BOUNDARIES_PASS",flush=True)


if __name__=="__main__":
    main()
