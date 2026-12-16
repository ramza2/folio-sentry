"""F4C2 early-launch crash and resumable recovery, disposable hosted CI only.

No operational recovery API. Only the two proven never-started fixtures
may release pending, with a distinct exact receipt-bound test approval.
"""
from dataclasses import asdict
import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import time
from unittest.mock import patch

import test_md08f4c1_supervisor_recovery_isolated_ci as c1
from app.md08_c5f4b_protocol import require_ci_protocol, HostedProtocolFixture, KEY, CRASH_MARKER, CRASH_READY
from app.md08_c4b_oneshot import (
    MountPlan, build_oneshot_launch_plan, hold_common_launcher_flock,
    OneshotError, LABEL_PROJECT, LABEL_RUN_ID,
)
from app.md08_path_contracts import container_layout
from app.md08_progress_store import STATE_FILE

require_ci_protocol()
if os.environ.get("FOLIOSENTRY_MD08F4C2_ISOLATED_RECOVERY_TEST")!="yes":
    raise SystemExit("F4C2_ISOLATED_FIXTURE_REQUIRED")

b1=c1.b1
need,read,sha,identity=c1.need,c1.read,c1.sha,c1.identity
Hold=c1.Hold
write=b1.watchdog._write_once
MODES=("partial_credential","create_without_id")
ISSUE="f4c2-issuance.json"
STAGE="f4c2-stage.json"
STAGE_READY="f4c2-stage-ready.json"
ISSUED="f4c2-issued-scope.json"
PLAN="f4c2-recovery-plan.json"
REMOVE="f4c2-remove-intent.json"
FILES="f4c2-files-intent.json"
SCOPE="f4c2-scope-intent.json"
RECEIPT="f4c2-receipt.json"


def configuration(path):
    c,pin=c1.config(path)
    # Reuse the strict F4C1 fixture config validator, not a live config.
    mode=read(path.parent/"f4c2-mode.json")
    need(set(mode)=={"mode","run_id"} and mode["mode"] in MODES
         and mode["run_id"]==c["run_id"] and c["phase"]=="before_commit",
         "F4C2_MODE_MISMATCH")
    return c,pin,mode["mode"]


def halt(deadline):
    while time.monotonic()<deadline:
        time.sleep(.1)
    raise Hold("F4C2_SUPERVISOR_NOT_KILLED")


def publish_stage(root,payload):
    write(root/STAGE,payload)
    write(root/STAGE_READY,{"stage_sha256":sha(root/STAGE)})


def scope_rows(db):
    return json.loads(b1.q(db,"SELECT coalesce(jsonb_agg(to_jsonb(s)),'[]'::jsonb) FROM md08_restricted.approved_window s;"))


def role_state(db):
    # Never retrieve the password verifier itself.
    rows=json.loads(b1.q(db,"""SELECT jsonb_agg(jsonb_build_array(
       rolname::text,rolcanlogin,rolpassword IS NULL,rolsuper,rolcreatedb,
       rolcreaterole,rolreplication,rolbypassrls,rolinherit,rolconnlimit)
       ORDER BY rolname) FROM pg_authid
       WHERE rolname IN ('folio_md08_writer','folio_md08_definer');"""))
    need(type(rows) is list and len(rows)==2
         and rows[0][0]=="folio_md08_definer" and rows[1][0]=="folio_md08_writer"
         and rows[0][1:3]==[False,True]
         and all(r[3:9]==[False]*6 for r in rows)
         and rows[1][9]==1,"F4C2_ROLE_IDENTITY")
    need(rows[1][1:3] in ([True,False],[False,True]),"F4C2_ROLE_STATE")
    return "ISSUED" if rows[1][1] else "REVOKED"


def zero_sessions(db):
    need(b1.q(db,"SELECT count(*) FROM pg_stat_activity WHERE usename IN ('folio_md08_writer','folio_md08_definer');")=="0",
         "F4C2_UNEXPECTED_SESSION")


def check_scope(db,issuance,*,allow_absent=False,issued=None):
    rows=scope_rows(db)
    if allow_absent and rows==[]:
        return False
    need(len(rows)==1,"F4C2_SCOPE_COUNT")
    fact=rows[0]
    expected=issuance["scope"]
    need(set(fact)==set(expected)|{"expires_at"}
         and all(fact[k]==v for k,v in expected.items())
         and (issued is None or fact==issued),"F4C2_SCOPE_MISMATCH")
    return True


def issuance_record(f):
    root=f.directory.parent
    state=read(root/"progress"/STATE_FILE)
    kr=state["instruments"][KEY]
    need(state["job"]["job_id"]==f.job and kr["current_attempt_id"]==f.attempt
         and kr["windows_done"]==0 and kr["http_intent_phase"]=="NONE",
         "F4C2_ISSUANCE_PROGRESS")
    return {
        "scope":{"singleton":True,"approval_id":b1.APPROVAL_ID,"job_id":f.job,
                 "attempt_id":f.attempt,"instrument_key":KEY,"instrument_id":b1.INSTRUMENT,
                 "target_start":kr["target_start"],"target_end":kr["target_end"],
                 "window_start":kr["windows"][0][0],"window_end":kr["windows"][0][1]},
        "baseline_data":f.original_data,"directory_identity":identity(f.directory,"dir"),
        "progress_sha256":sha(root/"progress"/STATE_FILE),
        "ledger_sha256":sha(root/"kis-shared"/"kis-shared-state.json"),
        "db_pin":asdict(f.pin),
    }


class EarlyFixture(c1.CrashFixture):
    def __init__(self,*args,mode,**kwargs):
        super().__init__(*args,**kwargs)
        self.mode=mode

    def start(self,**kwargs):
        actual=b1.sql
        def issue(cid,statement,**options):
            if "INSERT INTO md08_restricted.approved_window" not in statement:
                return actual(cid,statement,**options)
            need(cid==self.db and statement.count("ALTER ROLE folio_md08_writer LOGIN PASSWORD")==1,
                 "F4C2_ISSUANCE_STATEMENT")
            root=self.directory.parent
            rec=issuance_record(self)
            # Journal exact intended scope and baseline BEFORE actual SQL.
            need(role_state(cid)=="REVOKED" and not scope_rows(cid),"F4C2_ISSUANCE_BASELINE")
            zero_sessions(cid)
            write(root/ISSUE,rec)
            result=actual(cid,statement,**options)
            need(role_state(cid)=="ISSUED" and check_scope(cid,rec),"F4C2_ISSUANCE_NOT_PROVEN")
            write(root/ISSUED,scope_rows(cid)[0])
            if self.mode=="partial_credential":
                # Real role/password and scope already committed, but no
                # secret file, socket or Docker create yet.
                need(not list(self.directory.iterdir()),"F4C2_SECRET_ALREADY_DELIVERED")
                publish_stage(root,{"mode":self.mode,"issuance_sha256":sha(root/ISSUE),
                                    "issued_sha256":sha(root/ISSUED)})
                halt(self.deadline)
            return result
        with patch.object(b1,"sql",issue):
            return super().start(**kwargs)


def supervisor(path):
    c,pin,mode=configuration(path)
    c1.verify_db(c,pin)
    parent=path.parent
    table=[]
    original_show=b1.watchdog._fake_show
    def capture(**kwargs):
        result=original_show(**kwargs)
        table.append(result)
        return result
    f=EarlyFixture(c["db"],pin,c["gateway"],parent/"client"/"server-ca.crt",
                   parent,table,parent/"registry",mode=mode)
    hooks=HostedProtocolFixture(f.start,f.assert_ready,f.verify_outcome,f.close)

    def record(target,payload):
        if target.name=="watchdog-container-id.json":
            # Existing watchdog has received a successful actual Docker
            # create response, but has NOT durably recorded that ID.
            need(mode=="create_without_id" and c1.CID.fullmatch(payload["container_id"])
                 and payload["run_id"]==c["run_id"] and payload["image_id"]==c["image"],
                 "F4C2_CREATE_RESPONSE")
            root=target.parent
            need(not target.exists(),"F4C2_CID_ALREADY_RECORDED")
            # Deliberately do not save the returned CID anywhere.
            publish_stage(root,{"mode":mode,"issuance_sha256":sha(root/ISSUE),
                                "issued_sha256":sha(root/ISSUED),
                                "resources_sha256":sha(root/"f4c1-resource-journal.json")})
            halt(f.deadline)
        return write(target,payload)

    with patch.object(b1.watchdog,"_registry_root",lambda:parent/"registry"), \
         patch.object(b1.watchdog,"_fake_show",capture), \
         patch.object(b1.watchdog,"_write_once",record), \
         patch.object(b1.db_relay,"_require_live_gate",require_ci_protocol), \
         patch.object(b1.db_relay,"DB_PROJECT",c["name"]), \
         patch.object(b1.db_relay,"DB_NETWORK",c["network"]):
        b1.watchdog.execute_supervised_synthetic(parent=parent,image_id=c["image"],
            expected_revision=c["revision"],run_id=c["run_id"],hard_timeout_seconds=30,
            synthetic_relays=True,protocol_fixture=hooks)
    raise Hold("F4C2_SUPERVISOR_RETURNED")


def census(c,until):
    def query(label):
        ids=c1.dcall(["ps","-a","--no-trunc","--filter","label="+label,
                     "--format","{{.ID}}"],until).splitlines()
        need(len(ids)==len(set(ids)) and all(c1.CID.fullmatch(x) for x in ids),"F4C2_CENSUS_INVALID")
        return ids
    ids=query(LABEL_RUN_ID+"="+c["run_id"])
    need(ids==query(LABEL_PROJECT+"=oneshot") and len(ids)<=1,"F4C2_RESIDUAL_SET_MISMATCH")
    return ids


def created_identity(c,p,root,cid,until):
    items=json.loads(c1.dcall(["container","inspect",cid],until))
    need(type(items) is list and len(items)==1,"F4C2_INSPECT_INVALID")
    item=items[0]
    layout=container_layout()
    mounts=MountPlan(root/"kis-shared",root/"state"/"md06-ro",root/"progress",
                     root/"kis_appkey",root/"kis_appsecret",layout.kis_shared,layout.md06_ro,
                     layout.md08_progress,layout.kis_appkey,layout.kis_appsecret)
    plan=build_oneshot_launch_plan(image_digest=c["image"],approval_id=b1.APPROVAL_ID,
          mounts=mounts,hard_timeout_seconds=30,run_id=c["run_id"],network_mode="none")
    need(plan.container_name==p["name"],"F4C2_WORKER_IDENTITY")
    b1.watchdog._container_identity(item,plan,cid)
    b1.watchdog._assert_container_policy(item,plan,relay_dir=root/"relay")
    state=b1.watchdog._container_state(item)
    need(state["Status"]=="created" and state["Running"] is False
         and state["StartedAt"].startswith("0001-01-01T00:00:00"),"F4C2_WORKER_MAY_HAVE_STARTED")


def journal(path,c,pin,mode):
    registry,pending,p,root=c1.journal_paths(path,c)
    issuance=read(root/ISSUE)
    stage=read(root/STAGE)
    expected={"mode":mode,"issuance_sha256":sha(root/ISSUE),
              "issued_sha256":sha(root/ISSUED)}
    need(read(root/STAGE_READY)=={"stage_sha256":sha(root/STAGE)},"F4C2_STAGE_ACK_MISMATCH")
    files={}
    if mode=="create_without_id":
        resources=root/"f4c1-resource-journal.json"
        expected["resources_sha256"]=sha(resources)
        r=read(resources)
        need(r["db_pin"]==asdict(pin) and r["directory_identity"]==issuance["directory_identity"]
             and r["baseline_data"]==issuance["baseline_data"]
             and r["job_id"]==issuance["scope"]["job_id"]
             and r["attempt_id"]==issuance["scope"]["attempt_id"]
             and set(r["files"])==set(c1.NAMES),"F4C2_RESOURCE_JOURNAL")
        files=r["files"]
    need(stage==expected and issuance["db_pin"]==asdict(pin),"F4C2_JOURNAL_MISMATCH")
    need(not (root/"watchdog-container-id.json").exists()
         and not (root/"watchdog-result.json").exists()
         and not (root/"progress"/CRASH_MARKER).exists()
         and not (root/"progress"/CRASH_READY).exists(),"F4C2_UNEXPECTED_EXECUTION_RECORD")
    state=read(root/"progress"/STATE_FILE)
    kr=state["instruments"][KEY]
    need(sha(root/"progress"/STATE_FILE)==issuance["progress_sha256"]
         and sha(root/"kis-shared"/"kis-shared-state.json")==issuance["ledger_sha256"]
         and len(read(root/"kis-shared"/"kis-shared-state.json")["requests"])==1
         and kr["http_intent_phase"]=="NONE" and kr["windows_done"]==0
         and state["instruments"]["US:AAPL"]["windows_done"]==0,"F4C2_INTENT_CHANGED")
    return registry,pending,p,root,issuance,files


def resource_check(root,issuance,files,*,authorized_missing=False):
    directory=root/"relay"
    if not directory.exists() and not directory.is_symlink():
        need(authorized_missing,"F4C2_DIRECTORY_MISSING")
        return []
    need(identity(directory,"dir")==issuance["directory_identity"],"F4C2_DIRECTORY_IDENTITY")
    names={p.name for p in directory.iterdir()}
    need(names<=set(files) and (authorized_missing or names==set(files)),"F4C2_RESOURCE_SET")
    for name in names:
        kind="socket" if name.endswith(".sock") or name.startswith(".s.") else "file"
        need(identity(directory/name,kind)==files[name],"F4C2_RESOURCE_IDENTITY")
    return sorted(names)


def intent(root,name,plan_digest):
    path=root/name
    expected={"plan_sha256":plan_digest}
    if path.exists():
        need(read(path)==expected,"F4C2_RECOVERY_INTENT_MISMATCH")
    else:
        write(path,expected)


def authorized(root,name,plan_digest):
    path=root/name
    if not path.exists() and not path.is_symlink():
        return False
    need(read(path)=={"plan_sha256":plan_digest},"F4C2_RECOVERY_INTENT_MISMATCH")
    return True


def baseline(c,issuance):
    need(b1.q(c["db"],b1.acl.DATA)==issuance["baseline_data"]
         and b1.q(c["db"],"SELECT count(*) FROM public.price_bar;")=="1","F4C2_DATA_CHANGED")


def recover(path,*,interrupt=False):
    c,pin,mode=configuration(path)
    until=time.monotonic()+25
    with hold_common_launcher_flock(path.parent/"registry"):
        _,pending,p,root,issuance,files=journal(path,c,pin,mode)
        c1.verify_db(c,pin)
        baseline(c,issuance)
        zero_sessions(c["db"])
        plan_path=root/PLAN
        ids=census(c,until)
        plan_base={"run_id":c["run_id"],"mode":mode,"pending_sha256":sha(pending),
                   "pending_identity":identity(pending),"stage_sha256":sha(root/STAGE)}
        if plan_path.exists():
            plan=read(plan_path)
            need(plan==dict(plan_base,container_id=plan.get("container_id")),
                 "F4C2_RECOVERY_PLAN_MISMATCH")
            cid=plan["container_id"]
            need((mode=="partial_credential" and cid is None)
                 or (mode=="create_without_id" and type(cid) is str and c1.CID.fullmatch(cid)),
                 "F4C2_RECOVERY_CID")
        else:
            need((mode=="partial_credential" and not ids)
                 or (mode=="create_without_id" and len(ids)==1),"F4C2_INITIAL_CENSUS")
            cid=ids[0] if ids else None
            if cid:
                created_identity(c,p,root,cid,until)
            need(role_state(c["db"])=="ISSUED" and check_scope(c["db"],issuance,issued=read(root/ISSUED)),
                 "F4C2_INITIAL_ISSUANCE")
            resource_check(root,issuance,files)
            plan=dict(plan_base,container_id=cid)
            write(plan_path,plan)
        digest=sha(plan_path)
        removed=authorized(root,REMOVE,digest)
        scoped=authorized(root,SCOPE,digest)
        file_intent=authorized(root,FILES,digest)
        need(not scoped or removed,"F4C2_STEP_ORDER")
        need(not file_intent or scoped,"F4C2_STEP_ORDER")
        need(ids==([cid] if cid else []) or (removed and not ids),"F4C2_RECOVERY_CENSUS")
        if ids:
            created_identity(c,p,root,cid,until)
        names=resource_check(root,issuance,files,authorized_missing=file_intent)
        scope_present=check_scope(c["db"],issuance,allow_absent=scoped,issued=read(root/ISSUED))
        need(not scoped or not ids,"F4C2_STEP_ORDER")
        need(not file_intent or not scope_present,"F4C2_STEP_ORDER")
        status=role_state(c["db"])
        if removed:
            need(status=="REVOKED","F4C2_REVOKE_DRIFT")
        if (root/RECEIPT).exists():
            receipt=read(root/RECEIPT)
            need(receipt==dict(plan,plan_sha256=digest,cleanup_verified=True,
                               automatic_retry_allowed=False,never_started=True)
                 and removed and scoped and file_intent and not ids and not names
                 and not (root/"relay").exists() and not scope_rows(c["db"])
                 and b1.f4a.credential_clear(c["db"]),"F4C2_RECEIPT_DRIFT")
            print("F4C2_IDEMPOTENT_RECOVERY=YES",flush=True)
            return

        # Only this pinned disposable role may be fenced. An unexpected
        # session/worker/record mismatch above stops before any mutation.
        if status=="ISSUED":
            b1.sql(c["db"],"ALTER ROLE folio_md08_writer NOLOGIN PASSWORD NULL;")
        need(b1.f4a.credential_clear(c["db"]),"F4C2_CREDENTIAL_REMAINS")
        intent(root,REMOVE,digest)
        if ids:
            created_identity(c,p,root,cid,until)
            c1.dcall(["rm",cid],until)  # created, never force-remove a running worker
        need(not census(c,until),"F4C2_CONTAINER_REMAINS")
        if interrupt:
            # Actual remove already succeeded; receipt deliberately absent.
            # New process must infer absence only from successful census
            # and matching durable removal intent, not failed inspect.
            need(mode=="create_without_id" and ids==[cid] and not (root/RECEIPT).exists(),
                 "F4C2_INTERRUPT_BOUNDARY")
            write(root/"f4c2-recovery-crash-ready.json",{"plan_sha256":digest})
            halt(until)
        c1.verify_db(c,pin)
        zero_sessions(c["db"])
        intent(root,SCOPE,digest)
        if check_scope(c["db"],issuance,allow_absent=True,issued=read(root/ISSUED)):
            s=issuance["scope"]
            need(c1.UUID.fullmatch(s["job_id"]) and c1.UUID.fullmatch(s["attempt_id"]),"F4C2_SCOPE_IDS")
            b1.sql(c["db"],f"""DELETE FROM md08_restricted.approved_window
                WHERE singleton AND job_id='{s['job_id']}' AND attempt_id='{s['attempt_id']}';""")
        need(not scope_rows(c["db"]),"F4C2_SCOPE_REMAINS")
        intent(root,FILES,digest)
        for name in resource_check(root,issuance,files,authorized_missing=True):
            kind="socket" if name.endswith(".sock") or name.startswith(".s.") else "file"
            need(identity(root/"relay"/name,kind)==files[name],"F4C2_RESOURCE_IDENTITY")
            (root/"relay"/name).unlink()
        if (root/"relay").exists():
            fd=os.open(root/"relay",os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            (root/"relay").rmdir()
        fd=os.open(root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        baseline(c,issuance)
        need(sha(pending)==plan["pending_sha256"] and identity(pending)==plan["pending_identity"]
             and sha(root/"progress"/STATE_FILE)==issuance["progress_sha256"]
             and sha(root/"kis-shared"/"kis-shared-state.json")==issuance["ledger_sha256"]
             and time.monotonic()<until,"F4C2_RECOVERY_DRIFT")
        write(root/RECEIPT,dict(plan,plan_sha256=digest,cleanup_verified=True,
                                automatic_retry_allowed=False,never_started=True))
    print("F4C2_RECOVERY_COMPLETE="+mode,flush=True)


def release(path):
    c,pin,mode=configuration(path)
    with hold_common_launcher_flock(path.parent/"registry"):
        _,pending,_,root,issuance,files=journal(path,c,pin,mode)
        receipt=read(root/RECEIPT)
        expected={"decision":"ABANDON_UNSTARTED_NO_RECOLLECT","run_id":c["run_id"],
                  "pending_sha256":sha(pending),"receipt_sha256":sha(root/RECEIPT)}
        approval=root/"f4c2-release-approval.json"
        need(approval.exists() and not approval.is_symlink(),"F4C2_APPROVAL_REQUIRED")
        need(read(approval)==expected,"F4C2_APPROVAL_MISMATCH")
        plan=read(root/PLAN)
        digest=sha(root/PLAN)
        need(receipt==dict(plan,plan_sha256=digest,cleanup_verified=True,
                           automatic_retry_allowed=False,never_started=True)
             and plan["pending_sha256"]==expected["pending_sha256"]
             and plan["pending_identity"]==identity(pending)
             and plan["stage_sha256"]==sha(root/STAGE)
             and plan["run_id"]==c["run_id"] and plan["mode"]==mode,
             "F4C2_RELEASE_RECEIPT_MISMATCH")
        need(all(authorized(root,name,digest) for name in (REMOVE,SCOPE,FILES)),
             "F4C2_RELEASE_INCOMPLETE")
        c1.verify_db(c,pin)
        baseline(c,issuance)
        need(not census(c,time.monotonic()+5) and b1.f4a.credential_clear(c["db"])
             and not scope_rows(c["db"]) and not (root/"relay").exists()
             and not (root/"relay").is_symlink(),"F4C2_RELEASE_RESIDUAL")
        # Explicitly scoped fixture approval, not production authorization.
        # Record abandonment BEFORE unlink. Never invoke a collector here.
        write(root/"f4c2-release-intent.json",expected)
        b1.watchdog._clear_verified_pending(pending,tuple(plan["pending_identity"]))
        write(root/"f4c2-release-result.json",dict(expected,pending_released=True,
                                                   automatic_retry_allowed=False))
    print("F4C2_EXPLICIT_ABANDON_RELEASE=YES",flush=True)


def wait_file(proc,path,deadline):
    while time.monotonic()<deadline:
        need(proc.poll() is None,"F4C2_CHILD_EXITED")
        try:
            return read(path)
        except (FileNotFoundError,json.JSONDecodeError):
            time.sleep(.05)
    raise Hold("F4C2_BOUNDARY_TIMEOUT")


def case_run(mode):
    def run(db,pin,gateway,ca,parent,registry,revision,image,run_id,name,network):
        path=parent/"f4c1-config.json"
        c={"db":db,"pin":asdict(pin),"gateway":gateway,"image":image,"revision":revision,
           "run_id":run_id,"name":name,"network":network,"phase":"before_commit"}
        write(path,c)
        write(parent/"f4c2-mode.json",{"mode":mode,"run_id":run_id})
        cmd=[sys.executable,str(Path(__file__).resolve())]
        def invoke(action,marker,rc=0):
            result=subprocess.run(cmd+[action,str(path)],capture_output=True,text=True,timeout=30)
            for line in result.stdout.splitlines():
                if re.fullmatch(r"F4C2_HOLD=F4C[12]_[A-Z_]+",line):
                    print(line,flush=True)
            need(result.returncode==rc and marker in result.stdout.splitlines(),"F4C2_CHILD_RESULT")
            print(marker,flush=True)
        proc=subprocess.Popen(cmd+["supervisor",str(path)],start_new_session=True)
        recovery=None
        try:
            until=time.monotonic()+35
            while True:
                need(proc.poll() is None and time.monotonic()<until,"F4C2_PENDING_TIMEOUT")
                try:
                    _,pending,p,root=c1.journal_paths(path,c)
                    break
                except (FileNotFoundError,json.JSONDecodeError):
                    time.sleep(.05)
            wait_file(proc,root/STAGE_READY,until)
            _,pending,p,root,issuance,files=journal(path,c,pin,mode)
            # Independently observe actual committed partial issuance and
            # actual created-but-never-started container, if applicable.
            need(role_state(db)=="ISSUED" and check_scope(db,issuance,issued=read(root/ISSUED)),"F4C2_ISSUANCE_NOT_OBSERVED")
            zero_sessions(db)
            ids=census(c,time.monotonic()+5)
            need(len(ids)==int(mode=="create_without_id"),"F4C2_INITIAL_CENSUS")
            if ids:
                created_identity(c,p,root,ids[0],time.monotonic()+5)
            resource_check(root,issuance,files)
            baseline(c,issuance)
            old=sha(pending)
            proc.kill()
            need(proc.wait(timeout=5)==-signal.SIGKILL,"F4C2_SUPERVISOR_SIGKILL")
            need(sha(pending)==old,"F4C2_PENDING_LOST")
            print("F4C2_REAL_SUPERVISOR_SIGKILL="+mode,flush=True)
            invoke("retry","F4C1_FRESH_RUN_BLOCKED=YES")
            # Tamper only this synthetic journal, preserve mode/inode and
            # restore exact bytes. Bound digest must reject before mutation.
            record=root/ISSUE
            original=record.read_bytes()
            try:
                record.write_bytes(original+b"\n")
                invoke("recover","F4C2_HOLD=F4C2_JOURNAL_MISMATCH",2)
                need(role_state(db)=="ISSUED" and check_scope(db,issuance)
                     and census(c,time.monotonic()+5)==ids and sha(pending)==old
                     and not (root/PLAN).exists(),"F4C2_NEGATIVE_MUTATION")
            finally:
                record.write_bytes(original)
            if mode=="create_without_id":
                recovery=subprocess.Popen(cmd+["interrupt",str(path)],start_new_session=True)
                ready=wait_file(recovery,root/"f4c2-recovery-crash-ready.json",time.monotonic()+20)
                need(ready=={"plan_sha256":sha(root/PLAN)}
                     and not census(c,time.monotonic()+5) and not (root/RECEIPT).exists()
                     and role_state(db)=="REVOKED" and check_scope(db,issuance),
                     "F4C2_RECOVERY_CRASH_BOUNDARY")
                recovery.kill()
                need(recovery.wait(timeout=5)==-signal.SIGKILL,"F4C2_RECOVERY_SIGKILL")
                print("F4C2_REAL_RECOVERY_SIGKILL=after_remove",flush=True)
                invoke("retry","F4C1_FRESH_RUN_BLOCKED=YES")
            invoke("recover","F4C2_RECOVERY_COMPLETE="+mode)
            receipt=root/RECEIPT
            digest=sha(receipt)
            invoke("recover","F4C2_IDEMPOTENT_RECOVERY=YES")
            need(sha(receipt)==digest and sha(pending)==old,"F4C2_IDEMPOTENCE_DRIFT")
            invoke("retry","F4C1_FRESH_RUN_BLOCKED=YES")
            invoke("release","F4C2_HOLD=F4C2_APPROVAL_REQUIRED",2)
            approval=root/"f4c2-release-approval.json"
            expected={"decision":"ABANDON_UNSTARTED_NO_RECOLLECT","run_id":run_id,
                      "pending_sha256":old,"receipt_sha256":digest}
            write(approval,dict(expected,receipt_sha256="0"*64))
            invoke("release","F4C2_HOLD=F4C2_APPROVAL_MISMATCH",2)
            need(sha(pending)==old and not (root/"f4c2-release-intent.json").exists(),
                 "F4C2_UNAPPROVED_RELEASE")
            # The parent is the explicitly separate synthetic approver.
            # No real user authorization or operating release is implied.
            approval.unlink()
            write(approval,expected)
            # A started-run marker is incompatible with the early-abandon
            # release authority, even with an otherwise matching approval.
            incompatible=root/"progress"/CRASH_MARKER
            write(incompatible,{"phase":"after_commit"})
            try:
                invoke("release","F4C2_HOLD=F4C2_UNEXPECTED_EXECUTION_RECORD",2)
                need(sha(pending)==old and not (root/"f4c2-release-intent.json").exists(),
                     "F4C2_STARTED_RELEASE_ACCEPTED")
            finally:
                incompatible.unlink()
            invoke("release","F4C2_EXPLICIT_ABANDON_RELEASE=YES")
            need(not pending.exists() and read(root/"f4c2-release-result.json")==
                 dict(expected,pending_released=True,automatic_retry_allowed=False),
                 "F4C2_RELEASE_RESULT")
            need(not census(c,time.monotonic()+5) and b1.f4a.credential_clear(db)
                 and not scope_rows(db) and sha(receipt)==digest
                 and sha(root/"progress"/STATE_FILE)==issuance["progress_sha256"]
                 and sha(root/"kis-shared"/"kis-shared-state.json")==issuance["ledger_sha256"],
                 "F4C2_RELEASE_MUTATION")
            baseline(c,issuance)
            return "1"
        finally:
            for child in (recovery,proc):
                if child is not None and child.poll() is None:
                    child.kill()
                    child.wait(timeout=5)
    return run


def main():
    for mode in MODES:
        b1.main(crash_case=case_run(mode))
        print("FOLIOSENTRY_MD08C5F4C2_"+mode.upper()+"_PASS",flush=True)
    print("FOLIOSENTRY_MD08C5F4C2_ISOLATED_PARTIAL_RECOVERY_PASS",flush=True)


if __name__=="__main__":
    if len(sys.argv)==1:
        main()
    elif len(sys.argv)==3:
        action,path=sys.argv[1],Path(sys.argv[2])
        try:
            if action=="supervisor":
                supervisor(path)
            elif action in ("recover","interrupt"):
                recover(path,interrupt=action=="interrupt")
            elif action=="retry":
                configuration(path)
                c1.blocked_retry(path)
            elif action=="release":
                release(path)
            else:
                raise Hold("F4C2_ACTION_DENIED")
        except Hold as exc:
            print("F4C2_HOLD="+str(exc),flush=True)
            sys.exit(2)
        except Exception:
            print("F4C2_HOLD=F4C2_UNEXPECTED_FAILURE",flush=True)
            sys.exit(2)
    else:
        raise SystemExit("F4C2_ARGUMENTS_DENIED")
