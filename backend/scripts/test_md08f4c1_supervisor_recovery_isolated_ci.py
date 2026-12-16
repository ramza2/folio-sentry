"""F4C1 independent hosted-CI supervisor death and recovery.

This is a disposable fixture recovery authority, NOT an operational command.
It cannot clear pending or resume a collector. All mutations are limited to
the exact owned synthetic DB, known worker CID and private journaled files.
"""
from dataclasses import asdict
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import signal
import stat
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

from app.md08_c5f4b_protocol import (
    require_ci_protocol, HostedProtocolFixture, CRASH_MARKER, CRASH_READY, CRASH_PHASES, KEY,
    ENV_CRASH_TEST,
)
require_ci_protocol()
if os.environ.get(ENV_CRASH_TEST)!="yes":
    raise SystemExit("F4C1_ISOLATED_FIXTURE_REQUIRED")

import test_md08f4b1_watchdog_collector_isolated_ci as b1
from app.md08_c4b_oneshot import (
    MountPlan, build_oneshot_launch_plan, hold_common_launcher_flock,
    OneshotError, LABEL_RUN_ID, LABEL_PROJECT,
)
from app.md08_path_contracts import container_layout
from app.md08_progress_store import STATE_FILE, Md08ProgressStore
from app.md08_c5f2d4_worker_db import read_private_worker_secret
from app.md08_c5f2c1_db_relay import DbEndpointPin

CID=re.compile(r"[0-9a-f]{64}")
UUID=re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
NAMES=("kis.sock",".s.PGSQL.5432","worker-secret","server-ca.crt","kis-ca.crt")


class Hold(RuntimeError):
    pass


def need(condition,code):
    if not condition:
        raise Hold(code)


def identity(path, kind="file"):
    info=path.lstat()
    mode=0o700 if kind=="dir" else 0o600
    predicate={"dir":stat.S_ISDIR,"socket":stat.S_ISSOCK,"file":stat.S_ISREG}[kind]
    need(predicate(info.st_mode) and info.st_uid==os.geteuid()
         and stat.S_IMODE(info.st_mode)==mode
         and (kind=="dir" or info.st_nlink==1),"F4C1_PRIVATE_IDENTITY")
    return [info.st_dev,info.st_ino]


def read(path):
    before=identity(path)
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_CLOEXEC|os.O_NONBLOCK)
    with os.fdopen(fd,"rb") as stream:
        info=os.fstat(stream.fileno())
        need([info.st_dev,info.st_ino]==before,"F4C1_RECORD_DRIFT")
        raw=stream.read(65537)
    need(len(raw)<=65536 and identity(path)==before,"F4C1_RECORD_DRIFT")
    value=json.loads(raw)
    need(type(value) is dict,"F4C1_RECORD_INVALID")
    return value


def sha(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def config(path):
    parent=path.parent
    b1.watchdog._assert_safe_parent(parent)
    need(parent.parent==Path(tempfile.gettempdir()).resolve() and parent.name.startswith("f4b1-")
         and path.name=="f4c1-config.json","F4C1_ROOT_DENIED")
    c=read(path)
    need(set(c)=={"db","pin","gateway","image","revision","run_id","name","network","phase"},
         "F4C1_CONFIG_INVALID")
    need(CID.fullmatch(c["db"]) and re.fullmatch("sha256:[0-9a-f]{64}",c["image"])
         and re.fullmatch("[0-9a-f]{40}",c["revision"])
         and re.fullmatch("[0-9a-f]{32}",c["run_id"])
         and re.fullmatch("folio-md08-f4b1-[0-9a-f]{16}",c["name"])
         and c["network"]==c["name"]+"-net"
         and c["phase"] in CRASH_PHASES,"F4C1_CONFIG_INVALID")
    pin=DbEndpointPin(**c["pin"])
    need(pin.container_id==c["db"] and b1.db_relay._private_ip(c["gateway"]),
         "F4C1_DB_PIN_INVALID")
    return c,pin


def journal_paths(path,c):
    parent=path.parent
    registry=parent/"registry"
    identity(registry,"dir")
    pending=registry/"pending.json"
    p=read(pending)
    need(p.get("schema")=="MD08C5D2_PENDING_V1"
         and p.get("run_id")==c["run_id"] and p.get("image_id")==c["image"]
         and p.get("revision")==c["revision"] and p.get("synthetic_relays") is True,
         "F4C1_PENDING_MISMATCH")
    root=Path(p["scratch"])
    need(root.parent==parent and root.name.startswith("md08c4b-harness-")
         and root.resolve(strict=True)==root,"F4C1_SCRATCH_MISMATCH")
    identity(root,"dir")
    intent=read(parent/f"md08c5d1-{c['run_id']}.intent.json")
    need(intent=={k:p[k] for k in ("run_id","image_id","name","revision","scratch")},
         "F4C1_INTENT_MISMATCH")
    return registry,pending,p,root


def verify_db(c,pin):
    with patch.object(b1.db_relay,"_require_live_gate",require_ci_protocol), \
         patch.object(b1.db_relay,"DB_PROJECT",c["name"]), \
         patch.object(b1.db_relay,"DB_NETWORK",c["network"]):
        b1.db_relay._revalidate(pin,time.monotonic()+5)
    b1.f4a.fixture_identity(c["db"],c["name"])
    need(b1.q(c["db"],"SELECT current_database()||'|'||current_user||'|'||current_setting('ssl');")
         ==b1.DB_NAME+"|folio|on","F4C1_DB_IDENTITY")


class CrashFixture(b1.Fixture):
    priority_probe=False

    def start(self,**kwargs):
        evidence=super().start(**kwargs)
        directory=self.directory
        files={name:identity(directory/name,"socket" if name.endswith(".sock") or name.startswith(".s.") else "file")
               for name in NAMES}
        root=directory.parent
        b1.watchdog._write_once(root/"f4c1-resource-journal.json",{
            "job_id":self.job,"attempt_id":self.attempt,"day":str(self.day),
            "baseline_data":self.original_data,"directory_identity":identity(directory,"dir"),
            "files":files,"db_pin":asdict(self.pin),
        })
        return evidence

    def verify_outcome(self,stdout):
        raise OneshotError("MD08_F4C1_UNEXPECTED_COMPLETION")


def supervisor(path):
    c,pin=config(path)
    verify_db(c,pin)
    parent=path.parent
    registry=parent/"registry"
    table=[]
    original=b1.watchdog._fake_show
    def capture(**kwargs):
        result=original(**kwargs)
        table.append(result)
        return result
    f=CrashFixture(c["db"],pin,c["gateway"],parent/"client"/"server-ca.crt",parent,table,registry)
    hooks=HostedProtocolFixture(f.start,f.assert_ready,f.verify_outcome,f.close,crash_phase=c["phase"])
    with patch.object(b1.watchdog,"_registry_root",lambda:registry), \
         patch.object(b1.watchdog,"_fake_show",capture), \
         patch.object(b1.db_relay,"_require_live_gate",require_ci_protocol), \
         patch.object(b1.db_relay,"DB_PROJECT",c["name"]), \
         patch.object(b1.db_relay,"DB_NETWORK",c["network"]):
        b1.watchdog.execute_supervised_synthetic(parent=parent,image_id=c["image"],
            expected_revision=c["revision"],run_id=c["run_id"],hard_timeout_seconds=30,
            synthetic_relays=True,protocol_fixture=hooks)
    raise Hold("F4C1_SUPERVISOR_NOT_KILLED")


def dcall(args,until,*,unavailable=None):
    remaining=until-time.monotonic()
    need(remaining>0,"F4C1_RECOVERY_DEADLINE")
    if unavailable is not None:
        # A real failed Docker connection to a private nonexistent socket.
        # Never stop or reconfigure the actual daemon.
        need(unavailable.parent.is_dir() and not unavailable.exists()
             and not unavailable.is_symlink(),"F4C1_NEGATIVE_SOCKET_INVALID")
        p=subprocess.run(["docker","--host","unix://"+str(unavailable),*args],
             capture_output=True,text=True,timeout=min(3,remaining),
             env={"PATH":"/usr/local/bin:/usr/bin:/bin","HOME":str(Path.home())})
    else:
        p=b1.watchdog._local_run(args,min(5,remaining))
    need(p.returncode==0,"F4C1_DOCKER_ACCESS_HOLD")
    return p.stdout or ""


def worker_identity(c,p,root,until,*,unavailable=None):
    record=read(root/"watchdog-container-id.json")
    cid=record.get("container_id","")
    need(CID.fullmatch(cid) and record=={"run_id":c["run_id"],"container_id":cid,"image_id":c["image"]},
         "F4C1_CID_RECORD_MISMATCH")
    raw=dcall(["ps","-a","--no-trunc","--filter","label="+LABEL_RUN_ID+"="+c["run_id"],
               "--format","{{.ID}}"],until,unavailable=unavailable)
    need(raw.splitlines()==[cid],"F4C1_RESIDUAL_SET_MISMATCH")
    items=json.loads(dcall(["container","inspect",cid],until))
    need(type(items) is list and len(items)==1,"F4C1_WORKER_INSPECT_INVALID")
    item=items[0]
    layout=container_layout()
    mounts=MountPlan(root/"kis-shared",root/"state"/"md06-ro",root/"progress",
                     root/"kis_appkey",root/"kis_appsecret",layout.kis_shared,layout.md06_ro,
                     layout.md08_progress,layout.kis_appkey,layout.kis_appsecret)
    plan=build_oneshot_launch_plan(image_digest=c["image"],approval_id=b1.APPROVAL_ID,
          mounts=mounts,hard_timeout_seconds=30,run_id=c["run_id"],network_mode="none")
    need(plan.container_name==p["name"],"F4C1_WORKER_IDENTITY_HOLD")
    try:
        b1.watchdog._container_identity(item,plan,cid)
        b1.watchdog._assert_container_policy(item,plan,relay_dir=root/"relay")
        status=b1.watchdog._container_state(item)["Status"]
    except OneshotError:
        raise Hold("F4C1_WORKER_IDENTITY_HOLD") from None
    need(status in ("running","exited"),"F4C1_WORKER_STATE_HOLD")
    return cid,status


def read_boundary(root,phase):
    # Readiness is written only AFTER the boundary's file/directory fsync.
    # PID1 buffers child stdout until termination; a live log is not an ACK.
    ready=read(root/"progress"/CRASH_READY)
    marker=root/"progress"/CRASH_MARKER
    m=read(marker)
    need(ready=={"phase":phase,"boundary_sha256":sha(marker)}
         and m.get("phase")==phase,"F4C1_DURABLE_BOUNDARY_UNPROVEN")
    return m


def facts(c,root,pin):
    r=read(root/"f4c1-resource-journal.json")
    m=read_boundary(root,c["phase"])
    need(set(r)=={"job_id","attempt_id","day","baseline_data","directory_identity","files","db_pin"}
         and r["db_pin"]==asdict(pin) and set(r["files"])==set(NAMES),
         "F4C1_RESOURCE_JOURNAL_MISMATCH")
    need(set(m)=={"phase","job_id","attempt_id","backend_pid","backend_identity"}
         and m["phase"]==c["phase"] and m["job_id"]==r["job_id"]
         and m["attempt_id"]==r["attempt_id"] and UUID.fullmatch(r["job_id"])
         and UUID.fullmatch(r["attempt_id"]) and type(m["backend_pid"]) is int
         and m["backend_pid"]>0 and type(m["backend_identity"]) is str
         and m["backend_identity"].startswith(str(m["backend_pid"])+"|")
         and m["backend_identity"].endswith("|"+c["gateway"])
         and "'" not in m["backend_identity"] and re.fullmatch("[0-9]{4}-[0-9]{2}-[0-9]{2}",r["day"])
         and re.fullmatch("[0-9a-f]{32}",r["baseline_data"]),
         "F4C1_BOUNDARY_IDENTITY")
    directory=root/"relay"
    need(identity(directory,"dir")==r["directory_identity"]
         and {p.name for p in directory.iterdir()}==set(NAMES),"F4C1_RESOURCE_SET_MISMATCH")
    for name in NAMES:
        kind="socket" if name.endswith(".sock") or name.startswith(".s.") else "file"
        need(identity(directory/name,kind)==r["files"][name],"F4C1_RESOURCE_IDENTITY")
    return r,m


def verify_scope(c,r,m,root):
    db=c["db"]
    state=read(root/"progress"/STATE_FILE)
    progress=state["instruments"][KEY]
    need(state["job"]["job_id"]==r["job_id"] and state["job"]["approval_id"]==b1.APPROVAL_ID
         and progress["job_id"]==r["job_id"] and progress["current_attempt_id"]==r["attempt_id"]
         and progress["http_intent_attempt_id"]==r["attempt_id"]
         and progress["http_intent_phase"]=="REQUEST_ATTEMPTED"
         and progress["http_intent_window_index"]==0
         and progress["unchanged_count"]==0
         and progress["next_window_index"]==progress["windows_done"]==progress["inserted_count"]==0
         and state["instruments"]["US:AAPL"]["windows_done"]==0,"F4C1_PROGRESS_MISMATCH")
    # Scope is read, not inferred from mere role presence.
    scope=json.loads(b1.q(db,"SELECT coalesce(jsonb_agg(to_jsonb(s)),'[]'::jsonb) FROM md08_restricted.approved_window s;"))
    need(len(scope)==1,"F4C1_SCOPE_COUNT")
    s=scope[0]
    need(s["job_id"]==r["job_id"] and s["attempt_id"]==r["attempt_id"]
         and s["approval_id"]==b1.APPROVAL_ID and s["instrument_key"]==KEY
         and s["instrument_id"]==b1.INSTRUMENT and s["singleton"] is True
         and [s["window_start"],s["window_end"]]==progress["windows"][0]
         and s["target_start"]==progress["target_start"] and s["target_end"]==progress["target_end"]
         and s["window_start"]<=r["day"]<=s["window_end"],"F4C1_SCOPE_MISMATCH")
    found=b1.q(db,"""SELECT pid||'|'||backend_start||'|'||host(client_addr)
      FROM pg_stat_activity WHERE usename IN ('folio_md08_writer','folio_md08_definer')
      ORDER BY pid;""").splitlines()
    need(found in ([],[m["backend_identity"]]),"F4C1_SESSION_IDENTITY_HOLD")
    if found:
        need(b1.q(db,f"""SELECT count(*) FROM pg_stat_activity WHERE pid={m['backend_pid']}
          AND usename='folio_md08_writer' AND datname='{b1.DB_NAME}' AND backend_type='client backend';""")=="1",
             "F4C1_SESSION_ROLE_HOLD")
    need(len(read(root/"kis-shared"/"kis-shared-state.json")["requests"])==2,"F4C1_DEBIT_MISMATCH")
    return state


def data_state(c,r):
    db=c["db"]
    expected="1" if c["phase"]=="before_commit" else "2"
    need(b1.q(db,"SELECT count(*) FROM public.price_bar;")==expected,"F4C1_ROW_COUNT")
    if expected=="1":
        need(b1.q(db,b1.acl.DATA)==r["baseline_data"],"F4C1_BASELINE_DATA_CHANGED")
    else:
        need(b1.q(db,f"""SELECT count(*) FROM public.price_bar WHERE instrument_id='{b1.INSTRUMENT}'
          AND session_date='{r['day']}' AND timeframe='1d' AND price_basis='RAW' AND source='KIS'
          AND quality_status='PARTIAL' AND NOT is_final AND source_observed_at IS NULL
          AND open=100 AND high=110 AND low=90 AND close=105 AND volume=123456;""")=="1",
             "F4C1_COMMITTED_ROW_MISMATCH")
        filtered=b1.acl.DATA.replace("FROM public.price_bar t)",
            "FROM public.price_bar t WHERE session_date<>'"+r["day"]+"')")
        need(b1.q(db,filtered)==r["baseline_data"],"F4C1_BASELINE_DATA_CHANGED")
    return expected


def recover(path,*,unavailable=False,probe_only=False):
    c,pin=config(path)
    registry=path.parent/"registry"
    until=time.monotonic()+20
    # The actual registry flock ensures the dead supervisor no longer owns
    # it. Never clear the pending, even after successful physical recovery.
    with hold_common_launcher_flock(registry):
        registry,pending,p,root=journal_paths(path,c)
        need(not (root/"f4c1-recovery.json").exists(),"F4C1_RECOVERY_ALREADY_RECORDED")
        old_pending=sha(pending)
        cid,status=worker_identity(c,p,root,until,
                 unavailable=path.parent/"no-daemon.sock" if unavailable else None)
        # A negative probe may never fall through to real mutation.
        need(not probe_only,"F4C1_NEGATIVE_UNEXPECTED_ACCEPTANCE")
        verify_db(c,pin)
        r,m=facts(c,root,pin)
        verify_scope(c,r,m,root)
        data_state(c,r)
        old_progress=sha(root/"progress"/STATE_FILE)
        old_ledger=sha(root/"kis-shared"/"kis-shared-state.json")
        password=read_private_worker_secret(root/"relay")
        need(re.fullmatch("[0-9a-f]{64}",password),"F4C1_SECRET_FORMAT")
        # All identities and data scope validated before first mutation.
        # Failures from this point keep the original pending.
        b1.sql(c["db"],"ALTER ROLE folio_md08_writer NOLOGIN PASSWORD NULL;")
        cid2,_=worker_identity(c,p,root,until)
        need(cid2==cid,"F4C1_CID_DRIFT")
        dcall(["rm","-f",cid],until)
        remaining=dcall(["ps","-a","--no-trunc","--format","{{.ID}}"],until).splitlines()
        need(all(CID.fullmatch(x) for x in remaining) and cid not in remaining,
             "F4C1_WORKER_REMAINS")
        need(not dcall(["ps","-a","--no-trunc","--filter","label="+LABEL_RUN_ID+"="+c["run_id"],
                       "--format","{{.ID}}"],until).strip(),"F4C1_RUN_REMAINS")
        need(not dcall(["ps","-a","--no-trunc","--filter","label="+LABEL_PROJECT+"=oneshot",
                       "--format","{{.ID}}"],until).strip(),"F4C1_ONESHOT_RESIDUAL_HOLD")
        verify_db(c,pin)
        b1.f4a.fence(c["db"],(m["backend_pid"],m["backend_identity"]))
        need(b1.f4a.credential_clear(c["db"]),"F4C1_CREDENTIAL_REMAINS")
        # Authentication denied with old secret, actual TLS fixed DB target.
        import psycopg
        params=b1.tls_fixture.direct_params(5432,path.parent/"client"/"server-ca.crt",password)
        params["hostaddr"]=pin.ipv4
        try:
            with psycopg.connect(**params):
                raise Hold("F4C1_REVOKED_SECRET_ACCEPTED")
        except psycopg.OperationalError as exc:
            need(any(x in str(exc).lower() for x in ("password authentication failed","is not permitted to log in")),
                 "F4C1_REVOKED_SECRET_UNPROVEN")
        facts(c,root,pin)
        directory=root/"relay"
        for name in NAMES:
            kind="socket" if name.endswith(".sock") or name.startswith(".s.") else "file"
            need(identity(directory/name,kind)==r["files"][name],"F4C1_RESOURCE_IDENTITY")
            (directory/name).unlink()
        directory.rmdir()
        rows=data_state(c,r)
        need(sha(pending)==old_pending and sha(root/"progress"/STATE_FILE)==old_progress
             and sha(root/"kis-shared"/"kis-shared-state.json")==old_ledger,
             "F4C1_RECOVERY_CHANGED_INTENT")
        need(time.monotonic()<until,"F4C1_RECOVERY_DEADLINE")
        b1.watchdog._write_once(root/"f4c1-recovery.json",{
            "run_id":c["run_id"],"container_id":cid,"phase":c["phase"],
            "cleanup_verified":True,"recovery_pid":os.getpid(),"pending_sha256":old_pending,
            "progress_sha256":old_progress,"ledger_sha256":old_ledger,
            "db_rows":int(rows),"automatic_retry_allowed":False,
            "terminal_class":"NOT_CLASSIFIED_CRASH",
            "reconciliation":"COMMIT_PRESENT_PROGRESS_UNADVANCED" if rows=="2" else "NO_COMMIT_REQUEST_ATTEMPTED",
        })
    print("F4C1_INDEPENDENT_RECOVERY_COMPLETE="+c["phase"],flush=True)


def blocked_retry(path):
    c,_=config(path)
    registry=path.parent/"registry"
    parent=path.parent/("new-run-"+secrets.token_hex(4))
    parent.mkdir(mode=0o700)
    with patch.object(b1.watchdog,"_registry_root",lambda:registry), \
         patch.object(b1.watchdog,"_execute_supervised_synthetic",
                      side_effect=AssertionError("F4C1_RETRY_REACHED_EXECUTION")) as execute:
        try:
            b1.watchdog.execute_supervised_synthetic(parent=parent,image_id=c["image"],
                expected_revision=c["revision"],run_id=secrets.token_hex(16),synthetic_relays=True)
        except OneshotError as exc:
            need(str(exc)=="MD08_C5D2_UNRESOLVED_RUN","F4C1_WRONG_RETRY_DENIAL")
        else:
            raise Hold("F4C1_RETRY_ACCEPTED")
        execute.assert_not_called()
    need(not list(parent.iterdir()),"F4C1_RETRY_CREATED_SCRATCH")
    print("F4C1_FRESH_RUN_BLOCKED=YES",flush=True)


def case_run(phase):
    def run(db,pin,gateway,ca,parent,registry,revision,image,run_id,name,network):
        path=parent/"f4c1-config.json"
        c={"db":db,"pin":asdict(pin),"gateway":gateway,"image":image,
           "revision":revision,"run_id":run_id,"name":name,"network":network,"phase":phase}
        b1.watchdog._write_once(path,c)
        # An actual new Python process owns the original watchdog, relay
        # threads and Docker attach. No fake process exit or exception.
        cmd=[sys.executable,str(Path(__file__).resolve())]
        proc=subprocess.Popen(cmd+["supervisor",str(path)],start_new_session=True)
        try:
            deadline=time.monotonic()+35
            while True:
                need(proc.poll() is None and time.monotonic()<deadline,"F4C1_BOUNDARY_TIMEOUT")
                try:
                    _,pending,p,root=journal_paths(path,c)
                    m=read_boundary(root,phase)
                except (FileNotFoundError,json.JSONDecodeError):
                    time.sleep(.1)
                    continue
                break
            cid,status=worker_identity(c,p,root,time.monotonic()+5)
            need(status=="running","F4C1_WORKER_NOT_RUNNING")
            # Re-read the exact digest-bound acknowledgement. Never replace
            # it with existence-only or PID1's delayed stdout.
            need(read_boundary(root,phase)==m,"F4C1_DURABLE_BOUNDARY_UNPROVEN")
            print("F4C1_DURABLE_BOUNDARY_ACK="+phase,flush=True)
            r,m=facts(c,root,pin)
            # Before SIGKILL, real DB proves the transaction is open with
            # price_bar write lock, or the committed row is already visible.
            verify_scope(c,r,m,root)
            expected=data_state(c,r)
            if phase=="before_commit":
                need(b1.q(db,f"""SELECT count(*) FROM pg_locks WHERE pid={m['backend_pid']}
                     AND relation='public.price_bar'::regclass AND mode='RowExclusiveLock' AND granted;""")=="1",
                     "F4C1_UNCOMMITTED_WRITE_NOT_PROVEN")
            old=(sha(pending),sha(root/"progress"/STATE_FILE),sha(root/"kis-shared"/"kis-shared-state.json"))
            need(not (root/"watchdog-result.json").exists(),"F4C1_WATCHDOG_ALREADY_FINISHED")
            # The attached local Docker CLI may survive its parent briefly.
            # Capture only its exact process identity, not arbitrary PIDs.
            children=Path(f"/proc/{proc.pid}/task/{proc.pid}/children").read_text().split()
            attach=[]
            for child in children:
                child_dir=Path("/proc")/child
                try:
                    args=child_dir.joinpath("cmdline").read_bytes().split(b"\x00")
                    if args[:6]==[b"docker",b"--host",b"unix:///var/run/docker.sock",
                                  b"start",b"-a",cid.encode()]:
                        fields=child_dir.joinpath("stat").read_text().rsplit(")",1)[1].split()
                        attach.append((child,fields[19]))
                except FileNotFoundError:
                    pass
            need(len(attach)==1,"F4C1_ATTACHED_CLIENT_IDENTITY")
            proc.kill()
            need(proc.wait(timeout=5)==-signal.SIGKILL,"F4C1_SUPERVISOR_SIGKILL_UNPROVEN")
            need(b1.f4a.running(cid),"F4C1_RESIDUAL_WORKER_NOT_OBSERVED")
            need(sha(pending)==old[0],"F4C1_PENDING_LOST")
            print("F4C1_REAL_SUPERVISOR_SIGKILL="+phase,flush=True)
            # Negative recovery probes on the first scenario only.
            def invoke(mode,expected_code):
                result=subprocess.run(cmd+[mode,str(path)],capture_output=True,text=True,timeout=25)
                for line in result.stdout.splitlines():
                    if re.fullmatch(r"F4C1_HOLD=F4C1_[A-Z_]+",line):
                        print(line,flush=True)
                need(result.returncode==(0 if mode=="recover" or mode=="retry" else 2),
                     "F4C1_RECOVERY_PROCESS_RC")
                need(expected_code in result.stdout.splitlines(),"F4C1_RECOVERY_MARKER_MISSING")
                print(expected_code,flush=True)
            invoke("retry","F4C1_FRESH_RUN_BLOCKED=YES")
            if phase=="before_commit":
                invoke("unavailable","F4C1_HOLD=F4C1_DOCKER_ACCESS_HOLD")
                need(b1.f4a.running(cid) and
                     b1.q(db,"SELECT rolcanlogin FROM pg_roles WHERE rolname='folio_md08_writer';")=="t"
                     and b1.q(db,"SELECT count(*) FROM md08_restricted.approved_window;")=="1",
                     "F4C1_DAEMON_PROBE_MUTATED_RESOURCES")
                need((sha(pending),sha(root/"progress"/STATE_FILE),sha(root/"kis-shared"/"kis-shared-state.json"))==old,
                     "F4C1_DAEMON_PROBE_MUTATED_INTENT")
                facts(c,root,pin)
                # Real target name drift on this exact owned disposable
                # container. Recovery sees actual inspect mismatch, not a fake.
                b1.docker("rename",cid,p["name"]+"-drift")
                try:
                    invoke("mismatch","F4C1_HOLD=F4C1_WORKER_IDENTITY_HOLD")
                    need(b1.f4a.running(cid),"F4C1_NEGATIVE_MUTATED_WORKER")
                    need(b1.q(db,"SELECT rolcanlogin FROM pg_roles WHERE rolname='folio_md08_writer';")=="t",
                         "F4C1_NEGATIVE_MUTATED_CREDENTIAL")
                    need(b1.q(db,"SELECT count(*) FROM md08_restricted.approved_window;")=="1",
                         "F4C1_NEGATIVE_MUTATED_SCOPE")
                    facts(c,root,pin)
                    need((sha(pending),sha(root/"progress"/STATE_FILE),sha(root/"kis-shared"/"kis-shared-state.json"))==old,
                         "F4C1_NEGATIVE_MUTATED_INTENT")
                    need(not (root/"f4c1-recovery.json").exists(),"F4C1_NEGATIVE_FALSE_RECOVERY")
                finally:
                    b1.docker("rename",cid,p["name"])
                print("FOLIOSENTRY_MD08C5F4C1_NEGATIVE_RECOVERY_GUARDS_PASS",flush=True)
            invoke("recover","F4C1_INDEPENDENT_RECOVERY_COMPLETE="+phase)
            receipt=read(root/"f4c1-recovery.json")
            need(receipt["recovery_pid"] not in (os.getpid(),proc.pid)
                 and receipt["container_id"]==cid and receipt["db_rows"]==int(expected)
                 and receipt["automatic_retry_allowed"] is False
                 and receipt["cleanup_verified"] is True and receipt["pending_sha256"]==old[0]
                 and receipt["terminal_class"]=="NOT_CLASSIFIED_CRASH","F4C1_RECEIPT_MISMATCH")
            need(not (root/"relay").exists() and b1.f4a.credential_clear(db)
                 and b1.q(db,"SELECT count(*) FROM md08_restricted.approved_window;")=="0",
                 "F4C1_RESIDUAL_RESOURCE")
            # Actual removal must also release the original attached Docker
            # client. A reaped or zombie process is not a live attachment.
            until=time.monotonic()+3
            for child,start in attach:
                while True:
                    try:
                        fields=(Path("/proc")/child/"stat").read_text().rsplit(")",1)[1].split()
                        if fields[19]!=start or fields[0] in ("Z","X"):
                            break
                    except FileNotFoundError:
                        break
                    need(time.monotonic()<until,"F4C1_ATTACHED_CLIENT_REMAINS")
                    time.sleep(.1)
            invoke("retry","F4C1_FRESH_RUN_BLOCKED=YES")
            need((sha(pending),sha(root/"progress"/STATE_FILE),sha(root/"kis-shared"/"kis-shared-state.json"))==old,
                 "F4C1_RETRY_CHANGED_INTENT")
            need(data_state(c,r)==expected,"F4C1_RECOVERED_DATA_MISMATCH")
            return expected
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
    return run


def main():
    for phase in CRASH_PHASES:
        b1.main(crash_case=case_run(phase))
        print("FOLIOSENTRY_MD08C5F4C1_"+phase.upper()+"_PASS",flush=True)
    print("FOLIOSENTRY_MD08C5F4C1_ISOLATED_SUPERVISOR_RECOVERY_PASS",flush=True)


if __name__=="__main__":
    if len(sys.argv)==1:
        main()
    elif len(sys.argv)==3:
        mode,path=sys.argv[1],Path(sys.argv[2])
        try:
            if mode=="supervisor":
                supervisor(path)
            elif mode in ("recover","mismatch","unavailable"):
                recover(path,unavailable=mode=="unavailable",probe_only=mode!="recover")
            elif mode=="retry":
                blocked_retry(path)
            else:
                raise Hold("F4C1_MODE_DENIED")
        except Hold as exc:
            print("F4C1_HOLD="+str(exc),flush=True)
            sys.exit(2)
        except Exception:
            print("F4C1_HOLD=F4C1_UNEXPECTED_FAILURE",flush=True)
            sys.exit(2)
    else:
        raise SystemExit("F4C1_ARGUMENTS_DENIED")
