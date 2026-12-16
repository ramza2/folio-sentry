"""Actual watchdog -> PID1 -> sealed collector, hosted disposable CI only."""
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
from pathlib import Path
import re
import secrets
import socket
import ssl
import tempfile
import threading
import time
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from app.md08_c5f4b_protocol import HostedProtocolFixture, require_ci_protocol, CLOSE_MARKER, KEY

require_ci_protocol()
assert os.environ.get("FOLIOSENTRY_DB_NAME")=="folio_ci"
assert os.environ.get("FOLIOSENTRY_DB_USER")=="folio_ci"
assert os.environ.get("FOLIOSENTRY_DB_HOST")=="127.0.0.1"
assert os.environ.get("FOLIOSENTRY_DB_PORT")=="5432"
assert os.environ.get("FOLIOSENTRY_DB_PASSWORD")=="ci-only-not-a-real-secret"

from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from app import md08_c5d1_watchdog as watchdog
from app import md08_c5f2c1_db_relay as db_relay
from app import md08_c5f2b2_kis_relay as kis_relay
from app.md08_c5f2a_unix_relay import RelayLimits, RelayError
from app.md08_c5f2d3_protocol import FIXTURE_KEY,FIXTURE_TOKEN
from app.md08_c4b_harness import APPROVAL_ID, QUIET, temporary_env
from app.md08_c4b_oneshot import (
    LABEL_PROJECT,LABEL_RUN_ID,LABEL_POLICY,POLICY_VERSION,OneshotError,estimate_run_budget_seconds,
)
from app.md08_c5c2_host_admission import validate_host_admission
from app.md08_collector_runtime import build_ops_bundle,build_pilot_approval,create_pilot_job
from app.md08_execution_safety import bind_raw_daily_request
from app.md08_https_adapter import KIS_HOSTNAME
from app.md08_progress_store import Md08ProgressStore, STATE_FILE
from app.kis_shared_state import ISSUE_MARKER
from md08f3b2_terminal_evidence import classify_terminal, ACCEPTED_CI_TERMINATIONS
import test_md08f4a_docker_fault_isolated_ci as f4a
from test_md08f4a_docker_fault_isolated_ci import docker, q, sql, DB_NAME, WORKER, INSTRUMENT, acl, tls_fixture

ROOT=f4a.ROOT


class Fixture:
    priority_probe = True

    def __init__(self, db, pin, gateway, ca, parent, table_ref, registry):
        self.db,self.pin,self.gateway=db,pin,gateway
        self.ca,self.parent,self.table_ref,self.registry=ca,parent,table_ref,registry
        self.stack=ExitStack()
        self.objects={}
        self.threads={}
        self.results={}
        self.errors={}
        self.requests=[]
        self.sni=[]
        self.handler_errors=[]
        self.dials=0
        self.directory=None
        self.credential=False
        self.closed=False
        self.server=None
        self.backend=None

    def on_request(self):
        """Optional observation/fault hook in the disposable HTTPS fixture."""

    def start(self, *, directory, mounts, now, deadline, digest):
        self.directory,self.mounts,self.deadline=directory,mounts,deadline
        assert (self.registry/"pending.json").is_file()
        assert directory.parent==mounts.host_md08_progress.parent
        assert f4a.credential_clear(self.db)
        assert q(self.db,"SELECT count(*) FROM md08_restricted.approved_window;")=="0"
        # Probe only newly relevant priority changes against the actual
        # linked snapshot, before any credential, token debit or relay.
        table=self.table_ref[0]
        for unit in (("foliosentry-collect@KR.service","foliosentry-backup.service")
                     if self.priority_probe else ()):
            changed={key:dict(val) for key,val in table.items()}
            changed[unit].update(ActiveState="active",SubState="running")
            try:
                validate_host_admission(mounts=mounts,run_budget_seconds=estimate_run_budget_seconds(30),
                    show=lambda key:changed[key],wall_clock=lambda:now,
                    outer_deadline_monotonic=deadline)
            except OneshotError as exc:
                assert str(exc) in ("MD08_C5C2_HOST_SNAPSHOT_MISMATCH","MD08_C5C2_HOST_PRIORITY_BLOCKED")
            else:
                raise AssertionError("F4B1_PRIORITY_CHANGE_ACCEPTED")
            print("F4B1_PRIORITY_CHANGE_DENIED="+unit,flush=True)

        with temporary_env({"FOLIOSENTRY_MD08_LONG_HISTORY_ENABLED":"yes",
                            "FOLIOSENTRY_MD08_NEW_TOKEN_ISSUE_ALLOWED":"no"}):
            engine=create_engine("sqlite:///"+str(mounts.host_md08_progress/"synthetic.sqlite"))
            try:
                approval=build_pilot_approval(APPROVAL_ID)
                bundle=build_ops_bundle(md06_dir=mounts.host_kis_shared,
                    progress_dir=mounts.host_md08_progress,
                    md06_schedule_dir=mounts.host_md06_ro, require_split_roots=True,
                    session_factory=lambda:Session(engine), approval=approval,
                    allow_new_token=False,outbound_https=False,clock=lambda:now,
                    expected_snapshot_digest=digest)
                with bundle.shared._lock():
                    state=bundle.shared._read(hashlib.sha256(FIXTURE_KEY.encode()).hexdigest())
                    stamp=time.time()
                    state.update(token=FIXTURE_TOKEN,expires_at=stamp+3600,
                                 last_token_attempt=stamp-120,last_clock=stamp,requests=[stamp-120])
                    bundle.shared._mark_token_attempt_once()
                    bundle.shared._write(state)
                target=min(now.date()-timedelta(days=2),datetime.now(timezone.utc).date()-timedelta(days=2))
                job=create_pilot_job(bundle.progress,approval=approval,target_end=target)
                with bundle.controller.execution_lock():
                    bundle.controller.start_or_resume_wait()
                self.job=job.job_id
                self.attempt=bundle.progress.current_attempt_id(KEY)
                window=bundle.progress.current_window(KEY)
                self.day=window.start
                while self.day.weekday()>=5 or self.day.isoformat()=="2026-11-19":
                    self.day+=timedelta(days=1)
                assert self.day<=window.end
                bound=bind_raw_daily_request(key=KEY,exchange_mic="XKRX",window=window)
            finally:
                engine.dispose()

        self.original_data=q(self.db,acl.DATA)
        self.password=secrets.token_hex(32)
        # Scope and login are strictly fixture-only; one exact job/attempt.
        self.credential=True
        sql(self.db,f"""
          INSERT INTO md08_restricted.approved_window
           (singleton,approval_id,job_id,attempt_id,instrument_key,instrument_id,
            target_start,target_end,window_start,window_end,expires_at)
          VALUES(true,'{APPROVAL_ID}','{self.job}','{self.attempt}','{KEY}','{INSTRUMENT}',
            '{target-timedelta(days=364)}','{target}','{window.start}','{window.end}',
            clock_timestamp()+interval '90 seconds');
          ALTER ROLE folio_md08_writer LOGIN PASSWORD '{self.password}'
            VALID UNTIL '{(datetime.now(timezone.utc)+timedelta(seconds=90)).isoformat()}';
        """)
        for name,value in (("worker-secret",self.password.encode()),("server-ca.crt",self.ca.read_bytes())):
            path=directory/name
            path.write_bytes(value)
            path.chmod(0o600)
        cert,key=self.parent/"kis.crt",self.parent/"kis.key"
        tls_fixture.openssl("req","-x509","-newkey","rsa:2048","-nodes","-days","1",
            "-subj","/CN="+KIS_HOSTNAME,"-addext","subjectAltName=DNS:"+KIS_HOSTNAME,
            "-keyout",key,"-out",cert)
        path=directory/"kis-ca.crt"
        path.write_bytes(cert.read_bytes())
        path.chmod(0o600)
        context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(cert),str(key))
        context.set_servername_callback(lambda sock,hostname,ctx:self.sni.append(hostname))
        owner=self
        payload={"rt_cd":"0","output2":[{"stck_bsop_date":self.day.strftime("%Y%m%d"),
                 "stck_oprc":"100","stck_hgpr":"110","stck_lwpr":"90",
                 "stck_clpr":"105","acml_vol":"123456"}]}

        class Handler(BaseHTTPRequestHandler):
            def log_message(self,*args):
                pass
            def do_GET(self):
                try:
                    url=urlsplit(self.path)
                    assert url.path==bound.path and parse_qs(url.query,keep_blank_values=True)=={k:[v] for k,v in bound.params.items()}
                    assert self.headers["Host"]==KIS_HOSTNAME+":9443"
                    assert self.headers["Authorization"]=="Bearer "+FIXTURE_TOKEN
                    assert self.headers["tr_id"]==bound.tr_id
                    assert self.headers["appkey"]==FIXTURE_KEY
                    ledger=json.loads((mounts.host_kis_shared/"kis-shared-state.json").read_text())
                    assert len(ledger["requests"])==2
                    progress=json.loads((mounts.host_md08_progress/STATE_FILE).read_text())
                    current=progress["instruments"][KEY]
                    assert progress["job"]["job_id"]==owner.job
                    assert current["http_intent_phase"]=="INTENT_RECORDED"
                    assert current["http_intent_attempt_id"]==owner.attempt
                    assert current["http_intent_window_index"]==current["next_window_index"]==0
                    assert current["windows_done"]==0
                    assert (mounts.host_kis_shared/ISSUE_MARKER).is_file()
                    assert (owner.registry/"pending.json").is_file()
                    assert q(owner.db,"SELECT count(*) FROM public.price_bar;")=="1"
                    owner.requests.append("GET")
                    owner.on_request()
                    raw=json.dumps(payload).encode()
                    self.send_response(200)
                    self.send_header("Content-Type","application/json")
                    self.send_header("Content-Length",str(len(raw)))
                    self.send_header("Connection","close")
                    self.end_headers()
                    self.wfile.write(raw)
                except Exception:
                    owner.handler_errors.append("F4B1_SYNTHETIC_REQUEST_INVALID")
                    self.send_error(500)

        self.server=HTTPServer(("127.0.0.1",0),Handler)
        self.server.timeout=max(1,deadline-time.monotonic())
        self.server.socket=context.wrap_socket(self.server.socket,server_side=True)
        port=self.server.server_port
        def kis_dial(ip,until):
            assert ip=="127.0.0.1"
            raw=socket.socket(socket.AF_INET,socket.SOCK_STREAM)
            try:
                raw.settimeout(min(2,until-time.monotonic()))
                raw.connect(("127.0.0.1",port))
                return raw
            except BaseException:
                raw.close()
                raise
        actual_dial=db_relay._dial_db
        def db_dial(pin,until):
            self.dials+=1
            return actual_dial(pin,until)
        for obj,attr,value in ((kis_relay,"_require_live_gate",require_ci_protocol),
            (kis_relay,"_resolve_kis",lambda until:("127.0.0.1",)),
            (kis_relay,"_dial_kis",kis_dial),(kis_relay,"KIS_PORT",port),
            (db_relay,"_dial_db",db_dial)):
            self.stack.enter_context(patch.object(obj,attr,value))
        self.objects["kis"]=kis_relay.KisFixedRelay(directory=directory,deadline=deadline,
                                      limits=RelayLimits(max_connections=1,idle_seconds=8))
        self.objects["db"]=db_relay.PostgresFixedRelay(directory=directory,deadline=deadline,
                           pin=self.pin,limits=RelayLimits(max_connections=1,idle_seconds=5))
        self.server_thread=threading.Thread(target=self.server.handle_request,daemon=True)
        self.server_thread.start()
        for name,obj in self.objects.items():
            self.stack.enter_context(obj)
            self.results[name]=[]
            self.errors[name]=[]
            def serve(name=name,obj=obj):
                try:
                    self.results[name].append(obj.serve_one())
                except RelayError as exc:
                    self.errors[name].append({"code":str(exc),"phase":getattr(exc,"phase",None),
                      "errno":getattr(exc,"socket_errno",None),"side":getattr(exc,"stream_side",None),
                      "eof":getattr(exc,"stream_eof",None),"fin":getattr(exc,"stream_fin",None),
                      "pending":getattr(exc,"stream_pending",None),"bytes":getattr(exc,"stream_bytes",None),
                      "after_close_started":(mounts.host_md08_progress/CLOSE_MARKER).is_file()})
                except Exception:
                    self.errors[name].append({"code":"UNEXPECTED"})
            self.threads[name]=threading.Thread(target=serve,daemon=True)
            self.threads[name].start()
        return {name:list(obj._socket_id) for name,obj in self.objects.items()}

    def assert_ready(self):
        for name,obj in self.objects.items():
            obj._check_path()
            assert self.threads[name].is_alive() and obj._attempts==0

    def verify_outcome(self,stdout):
        lines=stdout.splitlines()
        required=("MD08C4B_STATUS=F4B1_SEEDED_JOB_BOUND",
            "MD08C3_F4B1_REQUEST_ATTEMPTED=YES","MD08C3_F4B1_COMMIT_ASSERTION=YES",
            "MD08C3_F4B1_WORKER_CLOSE_COMPLETED=YES","MD08C3_F4B1_LIBPQ_TERMINATE=YES",
            "MD08C3_F4B1_PHYSICAL_CONNECTIONS=1",
            "MD08C4B_STATUS=ONESHOT_SUPERVISOR_DONE EXIT=0 TIMEOUT=no GROUP_EXITED=yes SNAPSHOT_BOUND=yes")
        assert all(lines.count(line)==1 for line in required)
        pids=re.findall(r"^MD08C3_F4B1_BACKEND_PID=([0-9]+)$",stdout,re.M)
        assert len(pids)==1 and int(pids[0])>0
        pid=int(pids[0])
        assert json.loads((self.mounts.host_md08_progress/CLOSE_MARKER).read_text())=={"backend_pid":pid}
        for thread in (*self.threads.values(),self.server_thread):
            thread.join(max(0,min(3,self.deadline-time.monotonic())))
            assert not thread.is_alive()
        assert self.requests==["GET"] and self.sni==[KIS_HOSTNAME] and not self.handler_errors
        assert len(self.results["kis"])==1 and not self.errors["kis"]
        assert self.dials==1 and all(obj._attempts==1 for obj in self.objects.values())
        progress=Md08ProgressStore(self.mounts.host_md08_progress,clock=lambda:QUIET)
        kr,us=progress.load_progress(KEY),progress.load_progress("US:AAPL")
        assert kr.job_id==self.job and kr.windows_done==1 and kr.next_window_index==1
        assert kr.inserted_count==1 and kr.unchanged_count==0 and kr.http_intent_phase=="NONE"
        assert us.windows_done==0 and not kr.coverage_verified and not kr.history_end_proven
        assert q(self.db,"SELECT count(*) FROM public.price_bar;")=="2"
        assert q(self.db,f"""
          SELECT count(*) FROM public.price_bar WHERE instrument_id='{INSTRUMENT}'
           AND session_date='{self.day}' AND timeframe='1d' AND price_basis='RAW'
           AND source='KIS' AND quality_status='PARTIAL' AND NOT is_final
           AND source_observed_at IS NULL AND open=100 AND high=110 AND low=90 AND close=105 AND volume=123456;
        """)=="1"
        assert q(self.db,acl.DATA.replace("FROM public.price_bar t)","FROM public.price_bar t WHERE session_date<>'"+str(self.day)+"')"))==self.original_data
        assert len(json.loads((self.mounts.host_kis_shared/"kis-shared-state.json").read_text())["requests"])==2
        print("FOLIOSENTRY_MD08C5F4B1_COMMIT_PROGRESS_INTENT_PASS",flush=True)

        # A committed row is independently proven above. Preserve the raw
        # transport result and apply the *existing* CI terminal classifier
        # solely to authenticated SQL/close evidence, not to commit validity.
        for obj in self.objects.values():
            try:
                obj.serve_one()
            except RelayError as exc:
                assert str(exc) in ("MD08_F2A_RELAY_UNAVAILABLE","MD08_F2A_CONNECTION_LIMIT")
            else:
                raise AssertionError("F4B1_RECONNECT_ACCEPTED")
        until=time.monotonic()+2
        while q(self.db,"SELECT count(*) FROM pg_stat_activity WHERE usename='folio_md08_writer';")!="0":
            assert time.monotonic()<until,"F4B1_WRITER_SESSION_REMAINS"
            time.sleep(.1)
        disconnected=tls_fixture.report_worker_disconnect(self.db,{"backend_pid":pid})
        errors=self.errors["db"]
        evidence=dict(backend_pid=pid,sql_verified=True,terminate_traced=True,
            server_disconnect_observed=disconnected,worker_close_completed=True,
            relay_thread_stopped=True,writer_sessions_remaining=0,
            reconnect_denied=True,fixed_connection_policy=True,connect_calls=1,relay_dials=self.dials,
            relay_clean=not errors and len(self.results["db"])==1,
            relay_result_count=len(self.results["db"]),relay_errors=errors)
        print("F4B1_RAW_DB_RELAY_RESULT="+("CLEAN_EOF" if evidence["relay_clean"] else "STREAM_FAILED"),flush=True)
        print("F4B1_RAW_DB_RELAY="+json.dumps(errors,sort_keys=True),flush=True)
        if errors:
            params=tls_fixture.direct_params(5432,self.ca,self.password)
            params["hostaddr"]=self.pin.ipv4
            evidence["direct_close_control"]=tls_fixture.direct_close_comparison(params)
            evidence["direct_close_no_extra_fin"]=tls_fixture.direct_close_comparison(params,half_close=False)
        assert self.close(deadline=self.deadline) is True
        evidence["socket_removed"]=not self.directory.exists()
        evidence["within_deadline"]=time.monotonic()<self.deadline
        terminal=classify_terminal(evidence)
        print("F4B1_CI_TERMINAL_CLASS="+terminal,flush=True)
        print("F4B1_CI_ADMISSION_ONLY=YES",flush=True)
        if terminal not in ACCEPTED_CI_TERMINATIONS:
            raise OneshotError("MD08_F4B1_TERMINATION_HOLD")
        print("FOLIOSENTRY_MD08C5F4B1_TERMINAL_EVIDENCE_PASS",flush=True)
        return True

    def close(self,*,deadline):
        if self.closed:
            return True
        # On failed start/worker paths, never declare absent unknown sessions
        # or clear the existing watchdog pending before actual cleanup.
        try:
            for thread in self.threads.values():
                thread.join(max(0,deadline-time.monotonic()-5))
                if thread.is_alive():
                    return False
            if self.server is not None:
                self.server.server_close()
                self.server_thread.join(max(0,min(1,deadline-time.monotonic())))
                if self.server_thread.is_alive():
                    return False
            self.stack.close()
            if self.credential:
                f4a.fence(self.db,self.backend)
                # A new direct TLS authentication with the revoked
                # synthetic secret must fail. This is not a worker retry.
                import psycopg
                params=tls_fixture.direct_params(5432,self.ca,self.password)
                params["hostaddr"]=self.pin.ipv4
                try:
                    with psycopg.connect(**params):
                        raise AssertionError("F4B1_REVOKED_SECRET_ACCEPTED")
                except psycopg.OperationalError as exc:
                    assert any(x in str(exc).lower() for x in (
                        "password authentication failed","is not permitted to log in"))
                self.credential=False
            if self.directory is not None:
                for name in ("worker-secret","server-ca.crt","kis-ca.crt"):
                    (self.directory/name).unlink(missing_ok=True)
                self.directory.rmdir()
            self.closed=time.monotonic()<deadline and f4a.credential_clear(self.db)
            return self.closed
        except Exception:
            return False


def main(*, fixture_type=Fixture, verify_run=None, progress_fault=False, crash_case=None):
    # Reuse exact setup/teardown for the F4B2 isolated boundary cases.
    # Default F4B1 behavior and success markers remain unchanged.
    require_ci_protocol()
    assert type(progress_fault) is bool
    assert verify_run is not None or (fixture_type is Fixture and not progress_fault)
    name="folio-md08-f4b1-"+secrets.token_hex(8)
    network=name+"-net"
    run_id=secrets.token_hex(16)
    tag=name+":ci"
    db=nid=image=None
    with tempfile.TemporaryDirectory(prefix="f4b1-") as tmp:
        parent=Path(tmp)
        registry=parent/"registry"
        registry.mkdir(mode=0o700)
        table_ref=[]
        try:
            revision=os.environ.get("GITHUB_SHA","")
            assert re.fullmatch("[0-9a-f]{40}",revision)
            docker("build","--label","foliosentry.fixture="+name,
                   "--label",LABEL_PROJECT+"=oneshot","--label",LABEL_RUN_ID+"="+run_id,
                   "--label",LABEL_POLICY+"="+POLICY_VERSION,
                   "--label","org.opencontainers.image.revision="+revision,
                   "-t",tag,"-f","Dockerfile.md08c4b",".",timeout=240)
            image=docker("image","inspect","--format","{{.Id}}",tag)
            nid=docker("network","create","--internal","--label","foliosentry.fixture="+name,
                       "--label","com.docker.compose.project="+name,
                       "--label","com.docker.compose.network=private",network)
            gateway=docker("network","inspect","--format","{{(index .IPAM.Config 0).Gateway}}",nid)
            assert db_relay._private_ip(gateway)
            assert docker("network","inspect","--format","{{.Internal}}|{{.EnableIPv6}}",nid)=="true|false"
            server,client,_=tls_fixture.certificates(parent)
            (server/"pg_hba.conf").write_text("local all folio trust\nlocal all all reject\n"
                "local replication all reject\n"
                f"hostssl {DB_NAME} {WORKER} {gateway}/32 scram-sha-256\n"
                "host all all all reject\nhost replication all all reject\n")
            db=docker("run","--detach","--pull","never","--name",name+"-db","--network",network,
                "--label","foliosentry.fixture="+name,"--label","com.docker.compose.project="+name,
                "--label","com.docker.compose.service=db","--label","traefik.enable=false",
                "--tmpfs","/var/lib/postgresql/data:rw,nosuid,nodev,size=256m",
                "--mount",f"type=bind,src={server},dst=/fixture,readonly",
                "-e","POSTGRES_USER=folio","-e","POSTGRES_DB="+DB_NAME,
                "-e","POSTGRES_PASSWORD=ci-only-f4b1-synthetic",
                "--health-cmd",f'test "$(cat /proc/1/comm)" = postgres && pg_isready -q -U folio -d {DB_NAME}',
                "--health-interval","1s","--health-timeout","2s","--health-retries","30",
                "--entrypoint","sh","postgres:17-alpine","-ec",
                'mkdir -m 700 /tmp/f4b1-server; cp /fixture/* /tmp/f4b1-server/; '
                'chown -R postgres:postgres /tmp/f4b1-server; chmod 600 /tmp/f4b1-server/server.key; '
                'exec docker-entrypoint.sh postgres -c listen_addresses="*" -c ssl=on '
                '-c ssl_min_protocol_version=TLSv1.2 -c ssl_cert_file=/tmp/f4b1-server/server.crt '
                '-c ssl_key_file=/tmp/f4b1-server/server.key -c hba_file=/tmp/f4b1-server/pg_hba.conf '
                '-c password_encryption=scram-sha-256 -c log_disconnections=on -c "log_line_prefix=%p "')
            until=time.monotonic()+45
            while docker("inspect","--format","{{.State.Health.Status}}",db)!="healthy":
                assert f4a.running(db) and time.monotonic()<until
                time.sleep(.2)
            f4a.fixture_identity(db,name)
            raw=docker("inspect","--format",
                '{{.Image}}|{{range .NetworkSettings.Networks}}{{.NetworkID}}|{{.EndpointID}}|{{.IPAddress}}|{{.IPPrefixLen}}{{end}}',db)
            iid,net_id,endpoint,address,prefix=raw.split("|")
            assert net_id==nid and address!=gateway
            pin=db_relay.DbEndpointPin(db,iid,nid,endpoint,address,int(prefix))
            assert q(db,"SELECT current_database()||'|'||current_user||'|'||current_setting('ssl');")==DB_NAME+"|folio|on"
            assert q(db,"SELECT count(*) FROM pg_hba_file_rules WHERE error IS NOT NULL;")=="0"
            f4a.migrate(db)
            baseline=q(db,acl.SNAPSHOT)
            sql(db,f4a.fixed_lifecycle(f4a.INSTALL))
            if crash_case is not None:
                assert os.environ.get("FOLIOSENTRY_MD08F4C1_ISOLATED_CRASH_TEST")=="yes"
                assert fixture_type is Fixture and verify_run is None and not progress_fault
                expected_rows=crash_case(db,pin,gateway,client/"server-ca.crt",parent,registry,
                                         revision,image,run_id,name,network)
                assert expected_rows in ("1","2")
            else:
                original_show=watchdog._fake_show
                def capture(**kwargs):
                    table=original_show(**kwargs)
                    table_ref.append(table)
                    return table
                fixture=fixture_type(db,pin,gateway,client/"server-ca.crt",parent,table_ref,registry)
                hooks=HostedProtocolFixture(fixture.start,fixture.assert_ready,fixture.verify_outcome,fixture.close,
                                            progress_fault=progress_fault)
                with patch.object(watchdog,"_registry_root",lambda:registry), \
                     patch.object(watchdog,"_fake_show",capture), \
                     patch.object(db_relay,"_require_live_gate",require_ci_protocol), \
                     patch.object(db_relay,"DB_PROJECT",name),patch.object(db_relay,"DB_NETWORK",network):
                    evidence=watchdog.execute_supervised_synthetic(parent=parent,image_id=image,
                        expected_revision=revision,run_id=run_id,hard_timeout_seconds=30,
                        synthetic_relays=True,protocol_fixture=hooks)
                if verify_run is None:
                    print("F4B1_WATCHDOG_REASON="+evidence.reason,flush=True)
                    assert evidence.reason=="PASS" and evidence.exit_code==0
                    assert evidence.cleanup_verified and evidence.synthetic_outcome_seen
                    assert not (registry/"pending.json").exists()
                    expected_rows="2"
                else:
                    expected_rows=verify_run(fixture,evidence,hooks,revision,image,run_id)
                    assert expected_rows in ("1","2")
                assert (parent/f"md08c5d1-{run_id}.intent.json").is_file()
                result=json.loads((Path(evidence.scratch)/"watchdog-result.json").read_text())
                assert result["cleanup_verified"] and result["reason"]==evidence.reason
            assert f4a.credential_clear(db) and q(db,"SELECT count(*) FROM md08_restricted.approved_window;")=="0"
            sql(db,f4a.fixed_lifecycle(f4a.REMOVE))
            assert q(db,acl.ABSENT)=="t" and q(db,acl.SNAPSHOT)==baseline
            assert q(db,"SELECT count(*) FROM public.price_bar;")==expected_rows
            assert db_relay.MD08_F2C1_LIVE_DB_RELAY_ACTIVATED is False
            assert kis_relay.MD08_F2B2_LIVE_RELAY_ACTIVATED is False
            if verify_run is None and crash_case is None:
                print("FOLIOSENTRY_MD08C5F4B1_WATCHDOG_PENDING_CLEANUP_PASS",flush=True)
        finally:
            # Use successful full-ID listing and exact run ownership. No
            # unrelated oneshot, production object or broad prune.
            found=docker("ps","-aq","--no-trunc","--filter","label="+LABEL_RUN_ID+"="+run_id)
            if found:
                assert re.fullmatch("[0-9a-f]{64}",found)
                assert docker("inspect","--format",
                    '{{.Id}}|{{index .Config.Labels "'+LABEL_PROJECT+'"}}|{{index .Config.Labels "'+LABEL_RUN_ID+'"}}|{{.Image}}',
                    found)==found+"|oneshot|"+run_id+"|"+image
                docker("rm","-f","-v",found)
            assert not docker("ps","-aq","--filter","label="+LABEL_RUN_ID+"="+run_id)
            found=docker("ps","-aq","--no-trunc","--filter","name=^/"+name+"-db$")
            if found:
                assert db in (None,found)
                f4a.remove_owned(found,name)
            found=docker("network","ls","-q","--no-trunc","--filter","name=^"+network+"$")
            if found:
                assert nid in (None,found)
                assert docker("network","inspect","--format",
                    '{{.Id}}|{{index .Labels "foliosentry.fixture"}}|{{len .Containers}}',found)==found+"|"+name+"|0"
                docker("network","rm",found)
            assert not docker("network","ls","-q","--filter","name=^"+network+"$")
            found=docker("image","ls","-q","--no-trunc",tag)
            if found:
                assert image in (None,found)
                assert docker("image","inspect","--format",
                    '{{.Id}}|{{index .Config.Labels "foliosentry.fixture"}}',tag)==found+"|"+name
                docker("image","rm",tag,timeout=30)
            assert not docker("image","ls","-q",tag)
    if verify_run is None and crash_case is None:
        print("FOLIOSENTRY_MD08C5F4B1_ISOLATED_WATCHDOG_COLLECTOR_PASS",flush=True)


if __name__=="__main__":
    main()
