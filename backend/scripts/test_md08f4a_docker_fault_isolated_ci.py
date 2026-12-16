"""F4A disposable Docker/DB/relay fault lifecycle, hosted CI only.

Independent CI supervisor candidate; no production launcher or live gate
activation. No KIS transport, real credentials, or operating endpoints.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import threading
import time
from unittest.mock import patch
from uuid import uuid4

if not (
    os.environ.get("GITHUB_ACTIONS") == "true"
    and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
    and os.environ.get("FOLIOSENTRY_MD08F4A_ISOLATED_LIFECYCLE_TEST") == "yes"
    and os.environ.get("FOLIOSENTRY_DB_HOST") == "127.0.0.1"
    and os.environ.get("FOLIOSENTRY_DB_PORT") == "5432"
    and os.environ.get("FOLIOSENTRY_DB_NAME") == "folio_ci"
    and os.environ.get("FOLIOSENTRY_DB_USER") == "folio_ci"
    and os.environ.get("FOLIOSENTRY_DB_PASSWORD") == "ci-only-not-a-real-secret"
    and not os.environ.get("FOLIOSENTRY_DB_PASSWORD_FILE")
    and not any(k.startswith("PG") for k in os.environ)
    and os.geteuid() != 0
):
    raise SystemExit("F4A_ISOLATED_CI_GUARD_REQUIRED")

from app import md08_c5f2c1_db_relay as relay
from app.md08_c5f2a_unix_relay import RelayLimits, RelayError
from app.md08_c5f2d4_worker_db import DB_NAME
from app.md08_c5f3b2_db_tls import require_tls_fixture
from md08f3c1_acl_lifecycle import DB as C1_DB, REVISION, INSTALL, REMOVE, transaction
import test_md08f3c1_acl_lifecycle_isolated_ci as acl
import test_md08f3b2_db_tls_isolated_ci as tls_fixture

ROOT = Path(__file__).resolve().parents[1]
DOCKER = ["docker","--host","unix:///var/run/docker.sock"]
FLAGS = ("GITHUB_ACTIONS=true","RUNNER_ENVIRONMENT=github-hosted",
         "FOLIOSENTRY_MD08F2C2_ISOLATED_DB_TEST=yes",
         "FOLIOSENTRY_MD08F2D3_ISOLATED_PROTOCOL_TEST=yes",
         "FOLIOSENTRY_MD08_C3_SYNTHETIC_INTEGRATION=yes",
         "FOLIOSENTRY_MD08F3B2_ISOLATED_TLS_TEST=yes",
         "FOLIOSENTRY_MD08F4A_WORKER=yes")
INSTRUMENT = "11111111-1111-4111-8111-111111111111"
WORKER = "folio_md08_writer"
DEFINER = "folio_md08_definer"


def run(args, *, timeout=15, check=True, input=None, env=None):
    p = subprocess.run(args, timeout=timeout, check=False, text=True,
                       capture_output=True, input=input, env=env)
    if check and p.returncode:
        raise RuntimeError("F4A_COMMAND_FAILED:"+args[0])
    return p


def docker(*args, **kwargs):
    return run(DOCKER+list(args),**kwargs).stdout.strip()


def sql(cid, statement, *, timeout=30):
    return docker("exec","-i",cid,"env","-i",
        "PATH=/usr/local/bin:/usr/bin:/bin",
        "PGOPTIONS=-c statement_timeout=5000 -c lock_timeout=1000",
        "psql","-X","-w","-qAt","-v","ON_ERROR_STOP=1",
        "-h","/var/run/postgresql","-U","folio","-d",DB_NAME,
        input=statement,timeout=timeout)


def q(cid, statement):
    return sql(cid,statement)


def fixed_lifecycle(statements):
    # C1 used a different fixed disposable database. Adapt only its exact
    # identity literal; keep every role/ACL/revision/trigger guard intact.
    assert sum(s.count("'"+C1_DB+"'") for s in statements)==1
    return transaction(tuple(s.replace("'"+C1_DB+"'","'"+DB_NAME+"'") for s in statements))


def fixture_identity(cid, name):
    info=docker("inspect","--format",'{{.Id}}|{{index .Config.Labels "foliosentry.fixture"}}',cid)
    assert info==cid+"|"+name,"F4A_OWNERSHIP_MISMATCH"


def remove_owned(cid, name):
    fixture_identity(cid,name)
    docker("rm","-f","-v",cid,timeout=20)
    assert not docker("ps","-aq","--no-trunc","--filter","id="+cid)


def migrate(cid):
    env={k:v for k,v in os.environ.items() if not k.startswith(("FOLIOSENTRY_","PG"))}
    env.update(FOLIOSENTRY_DB_HOST="127.0.0.1",FOLIOSENTRY_DB_PORT="5432",
               FOLIOSENTRY_DB_NAME=DB_NAME,FOLIOSENTRY_DB_USER="folio",
               FOLIOSENTRY_DB_PASSWORD="ci-only-f4a-synthetic")
    assert Path.cwd()==ROOT
    migration=run([sys.executable,"-m","alembic","upgrade",REVISION,"--sql"],env=env,timeout=60).stdout
    assert migration.strip()
    sql(cid,migration,timeout=60)
    assert q(cid,"SELECT version_num FROM public.alembic_version;")==REVISION
    sql(cid,acl.SEED)


def credential_clear(cid):
    return q(cid,"""
        SELECT (SELECT count(*) FROM pg_authid WHERE rolname IN
        ('folio_md08_writer','folio_md08_definer') AND NOT rolcanlogin
        AND rolpassword IS NULL)=2
        AND NOT EXISTS (SELECT 1 FROM pg_stat_activity WHERE usename IN
        ('folio_md08_writer','folio_md08_definer'));
    """)=="t"


def fence(cid, backend):
    # Stop new authentication BEFORE removing sessions or scopes.
    sql(cid,"ALTER ROLE folio_md08_writer NOLOGIN PASSWORD NULL;")
    # Only this fixture's exact captured backend identity may be terminated.
    if backend:
        pid,identity=backend
        assert type(pid) is int and "'" not in identity
        found=q(cid,f"""SELECT pid||'|'||backend_start||'|'||host(client_addr)
          FROM pg_stat_activity WHERE pid={pid} AND usename='{WORKER}'
          AND datname='{DB_NAME}' AND backend_type='client backend';""")
        if found:
            assert found==identity,"F4A_BACKEND_IDENTITY_DRIFT"
            verdict=q(cid,f"""SELECT pg_terminate_backend(pid,5000) FROM pg_stat_activity
              WHERE pid={pid} AND usename='{WORKER}' AND datname='{DB_NAME}'
              AND backend_type='client backend'
              AND pid||'|'||backend_start||'|'||host(client_addr)='{identity}';""")
            # A closed socket may race the census; still require zero below.
            assert verdict in ("t",""),"F4A_SESSION_FENCE_FAILED"
    until=time.monotonic()+6
    while not credential_clear(cid):
        assert time.monotonic()<until,"F4A_WRITER_SESSION_REMAINS"
        time.sleep(.1)
    sql(cid,"DELETE FROM md08_restricted.approved_window;")
    assert q(cid,"SELECT count(*) FROM md08_restricted.approved_window;")=="0"


def lock_contention(path):
    # Independent OS process attempts the same registry lock. No Docker
    # command in the denied process.
    child=run([sys.executable,"-c",
        "import fcntl,sys; f=open(sys.argv[1],'r+');\n"
        "try: fcntl.flock(f,fcntl.LOCK_EX|fcntl.LOCK_NB)\n"
        "except BlockingIOError: sys.exit(125)\n"
        "sys.exit(0)",str(path)],check=False,timeout=5)
    assert child.returncode==125,"F4A_CONCURRENT_RUN_NOT_BLOCKED"


def running(cid):
    return docker("inspect","--format","{{.State.Running}}",cid)=="true"


def assert_worker_policy(cid, image, label, mounts):
    fixture_identity(cid,label)
    # Inspect only this synthetic container. Never inspect production env.
    fields=docker("inspect","--format",
      '{{json .HostConfig}}|{{json .Mounts}}|{{.Image}}|{{.Config.User}}|{{.Config.WorkingDir}}',cid)
    config, actual, iid, uid, cwd=fields.split("|")
    assert image.startswith("sha256:")
    h=json.loads(config)
    assert iid==image and uid==f"{os.geteuid()}:{os.getegid()}" and cwd=="/app"
    assert h["NetworkMode"]=="none" and h["ReadonlyRootfs"] is True
    assert not h["Privileged"] and not h["PortBindings"] and not h["PublishAllPorts"]
    assert h["CapDrop"]==["ALL"] and h["SecurityOpt"]==["no-new-privileges:true"]
    assert h["RestartPolicy"]["Name"]=="no" and h["PidMode"]=="" and h["IpcMode"]!="host"
    assert h["PidsLimit"]==64 and h["Memory"]==256*1024*1024
    assert h["NanoCpus"]==1000000000
    assert h.get("Init") is False and not h.get("Devices") and not h.get("DeviceRequests")
    assert not h.get("CapAdd") and not h.get("DeviceCgroupRules")
    actual=json.loads(actual)
    binds={m["Destination"]:(m["Source"],m["RW"],m["Propagation"]) for m in actual if m["Type"]=="bind"}
    assert binds=={dst:(str(src),False,"rprivate") for src,dst in mounts}
    assert all(m["Type"] in ("bind","tmpfs") for m in actual)


def scenario(db, image, pin, gateway, root, ca, name, mode, baseline_data):
    assert mode in ("crash","deadline")
    label=name+"-"+mode
    reg=root/"run.lock"
    pending=root/"pending.json"
    with reg.open("a+") as lock:
        os.fchmod(lock.fileno(),0o600)
        fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
        assert not pending.exists(),"F4A_UNRESOLVED_RUN"
        directory=root/("r-"+mode)
        secret_dir=root/("s-"+mode)
        directory.mkdir(mode=0o700)
        secret_dir.mkdir(mode=0o700)
        (secret_dir/"server-ca.crt").write_bytes(ca.read_bytes())
        (secret_dir/"server-ca.crt").chmod(0o600)
        password=secrets.token_hex(32)
        secret=secret_dir/"worker-secret"
        secret.write_text(password)
        secret.chmod(0o600)
        job,attempt=uuid4(),uuid4()
        day=datetime.now(timezone.utc).date()-timedelta(days=10)
        while day.weekday()>=5:
            day-=timedelta(days=1)
        start=day-timedelta(days=99)
        target=day-timedelta(days=364)
        cid=None
        backend=None
        thread=None
        errors=[]
        results=[]
        cleared=False
        # Intent is persisted before the first credential or launch action.
        with pending.open("x") as file:
            os.fchmod(file.fileno(),0o600)
            json.dump({"label":label,"job":str(job),"attempt":str(attempt)},file)
            file.flush()
            os.fsync(file.fileno())
        parent=os.open(root,os.O_RDONLY|os.O_DIRECTORY)
        try:
            os.fsync(parent)
        finally:
            os.close(parent)
        try:
            assert credential_clear(db)
            assert q(db,"SELECT count(*) FROM md08_restricted.approved_window;")=="0"
            sql(db,f"""
              INSERT INTO md08_restricted.approved_window
               (singleton,approval_id,job_id,attempt_id,instrument_key,instrument_id,
                target_start,target_end,window_start,window_end,expires_at)
              VALUES(true,'f4a-fixture','{job}','{attempt}','KR:005930','{INSTRUMENT}',
                     '{target}','{day}','{start}','{day}',clock_timestamp()+interval '90 seconds');
              ALTER ROLE folio_md08_writer LOGIN PASSWORD '{password}' VALID UNTIL
                '{(datetime.now(timezone.utc)+timedelta(seconds=90)).isoformat()}';
            """)
            deadline=time.monotonic()+18
            relay_deadline=deadline+5
            obj=relay.PostgresFixedRelay(directory=directory,deadline=relay_deadline,
                  pin=pin,limits=RelayLimits(max_connections=1,idle_seconds=5))
            with obj:
                def serve():
                    try:
                        results.append(obj.serve_one())
                    except RelayError as exc:
                        errors.append(str(exc))
                    except Exception:
                        errors.append("F4A_UNEXPECTED_RELAY_ERROR")
                thread=threading.Thread(target=serve,daemon=True)
                thread.start()
                try:
                    mounts=[(directory,"/run/md08-relays"),(secret_dir,"/run/md08-db"),
                            (ROOT/"scripts/md08f4a_fault_worker.py","/fixture-worker.py")]
                    args=["create","--name",label,"--label","foliosentry.fixture="+label,
                          "--network","none","--read-only","--cap-drop","ALL",
                          "--security-opt","no-new-privileges:true","--restart","no","--init=false",
                          "--user",f"{os.geteuid()}:{os.getegid()}",
                          "--pids-limit","64","--memory","256m","--cpus","1",
                          "--tmpfs","/tmp:rw,nosuid,nodev,noexec,size=16m",
                          "--entrypoint","python"]
                    for src,dst in mounts:
                        args+=["--mount",f"type=bind,src={src},dst={dst},readonly,bind-propagation=rprivate"]
                    for flag in FLAGS:
                        args+=["-e",flag]
                    args += [image,"-B","/fixture-worker.py",str(relay_deadline),
                             str(job),str(attempt),str(start),str(day)]
                    cid=docker(*args,timeout=5)
                    assert re.fullmatch("[0-9a-f]{64}",cid)
                    assert_worker_policy(cid,image,label,mounts)
                    assert time.monotonic()<deadline-3
                    docker("start",cid,timeout=5)
                    # Wait for actual SQL write evidence, never retry the worker.
                    while True:
                        logs=docker("logs",cid,timeout=3)
                        matches=re.findall(r"^F4A_PENDING_WRITE=(\d+)\|(\d+\.\d+)$",logs,re.M)
                        if matches:
                            assert len(matches)==1
                            pid=int(matches[0][0])
                            assert abs(time.monotonic()-float(matches[0][1]))<4
                            break
                        assert "F4A_WORKER_FAILED" not in logs and running(cid),"F4A_WORKER_EARLY_EXIT"
                        assert time.monotonic()<deadline-3,"F4A_WORKER_STARTUP_TIMEOUT"
                        time.sleep(.1)
                    identity=q(db,f"""SELECT pid||'|'||backend_start||'|'||host(client_addr)
                      FROM pg_stat_activity WHERE pid={pid} AND usename='{WORKER}'
                      AND datname='{DB_NAME}' AND backend_type='client backend';""")
                    assert identity.startswith(str(pid)+"|") and identity.endswith("|"+gateway)
                    backend=(pid,identity)
                    assert q(db,f"SELECT ssl FROM pg_stat_ssl WHERE pid={pid};")=="t"
                    assert q(db,"SELECT count(*) FROM public.price_bar;")=="1"
                    lock_contention(reg)
                    assert docker("ps","-aq","--no-trunc","--filter","label=foliosentry.fixture="+label)==cid
                    print("F4A_CONCURRENT_PROCESS_BLOCKED="+mode,flush=True)
                    if mode=="deadline":
                        # Absolute host deadline, anchored before create.
                        while time.monotonic()<deadline:
                            assert running(cid),"F4A_EXIT_BEFORE_DEADLINE"
                            time.sleep(min(.2,max(0,deadline-time.monotonic())))
                        assert time.monotonic()-deadline<2,"F4A_DEADLINE_OBSERVATION_LATE"
                        docker("kill","--signal","TERM",cid,timeout=3)
                        time.sleep(.5)
                        assert running(cid),"F4A_FAULT_WORKER_DID_NOT_IGNORE_TERM"
                    docker("kill","--signal","KILL",cid,timeout=3)
                    assert docker("wait",cid,timeout=5)=="137"
                    assert not running(cid)
                    assert docker("inspect","--format","{{.State.OOMKilled}}",cid)=="false"
                    print("F4A_WORKER_EXIT="+mode+":137",flush=True)
                finally:
                    # On failures too, kill/remove only our actual container.
                    if cid is not None:
                        remove_owned(cid,label)
                        cid=None
                    else:
                        # docker create may fail after creating the object.
                        found=docker("ps","-aq","--no-trunc","--filter","label=foliosentry.fixture="+label)
                        if found:
                            assert re.fullmatch("[0-9a-f]{64}",found)
                            remove_owned(found,label)
                    thread.join(max(1,relay_deadline-time.monotonic()+1))
                    assert not thread.is_alive(),"F4A_RELAY_THREAD_REMAINS"
                # No success classification of crash/reset/EOF. Only assert
                # one bounded attempt, exact resource/session cleanup.
                assert len(results)+len(errors)==1 and obj._attempts==1
                assert not errors or errors[0] in ("MD08_F2A_STREAM_FAILED","MD08_F2A_DEADLINE","MD08_F2A_IDLE_TIMEOUT")
                print("F4A_RAW_RELAY_RESULT="+mode+":"+("CLEAN_EOF" if results else errors[0]),flush=True)
            assert not (directory/relay.DB_SOCKET_NAME).exists()
            fence(db,backend)
            assert q(db,acl.DATA)==baseline_data and q(db,"SELECT count(*) FROM public.price_bar;")=="1"
            assert not docker("ps","-aq","--filter","label=foliosentry.fixture="+label)
            # A real direct TLS login with the old secret is forbidden after
            # fencing; the CI host source is the same pinned relay source.
            import psycopg
            try:
                with psycopg.connect(host="md08-db-ci.invalid",hostaddr=pin.ipv4,
                     port=5432,dbname=DB_NAME,user=WORKER,password=password,
                     sslmode="verify-full",sslrootcert=str(ca),channel_binding="require",
                     connect_timeout=2,passfile="/dev/null",gssencmode="disable"):
                    raise AssertionError("F4A_REVOKED_SECRET_ACCEPTED")
            except psycopg.OperationalError as exc:
                assert any(x in str(exc).lower() for x in ("password authentication failed","is not permitted to log in"))
            cleared=True
        finally:
            # Never clear pending intent after uncertain cleanup. Fixture
            # teardown is not a production recovery authority.
            if not cleared:
                fence(db,backend)
            for path in (secret,secret_dir/"server-ca.crt"):
                path.unlink(missing_ok=True)
            secret_dir.rmdir()
            directory.rmdir()
            if cleared:
                pending.unlink()
        assert not pending.exists() and not secret_dir.exists() and not directory.exists()
        print("FOLIOSENTRY_MD08C5F4A_"+mode.upper()+"_FENCE_CLEANUP_PASS",flush=True)


def main():
    require_tls_fixture()
    assert relay.MD08_F2C1_LIVE_DB_RELAY_ACTIVATED is False
    name="folio-md08-f4a-"+secrets.token_hex(8)
    network=name+"-net"
    image_tag=name+":ci"
    nid=db=image=None
    with tempfile.TemporaryDirectory(prefix="f4a-") as tmp:
        root=Path(tmp)
        try:
            # Existing backend Dockerfile, no new dependencies. One image
            # for both cases; only the unique test tag is removed.
            docker("build","--label","foliosentry.fixture="+name,"-t",image_tag,
                   "-f","Dockerfile",".",timeout=240)
            image=docker("image","inspect","--format","{{.Id}}",image_tag)
            assert re.fullmatch("sha256:[0-9a-f]{64}",image)
            nid=docker("network","create","--internal","--label","foliosentry.fixture="+name,
                       "--label","com.docker.compose.project="+name,
                       "--label","com.docker.compose.network=private",network)
            assert re.fullmatch("[0-9a-f]{64}",nid)
            gateway=docker("network","inspect","--format","{{(index .IPAM.Config 0).Gateway}}",nid)
            assert relay._private_ip(gateway)
            assert docker("network","inspect","--format","{{.Internal}}|{{.EnableIPv6}}",nid)=="true|false"
            server,client,_=tls_fixture.certificates(root)
            # Source is the actual private bridge gateway of this fixture.
            (server/"pg_hba.conf").write_text(
                "local all folio trust\nlocal all all reject\nlocal replication all reject\n"
                f"hostssl {DB_NAME} {WORKER} {gateway}/32 scram-sha-256\n"
                "host all all all reject\nhost replication all all reject\n")
            db=docker("run","--detach","--pull","never","--name",name+"-db","--network",network,
                "--label","foliosentry.fixture="+name,"--label","com.docker.compose.project="+name,
                "--label","com.docker.compose.service=db","--label","traefik.enable=false",
                "--tmpfs","/var/lib/postgresql/data:rw,nosuid,nodev,size=256m",
                "--mount",f"type=bind,src={server},dst=/fixture,readonly",
                "-e","POSTGRES_USER=folio","-e","POSTGRES_DB="+DB_NAME,
                "-e","POSTGRES_PASSWORD=ci-only-f4a-synthetic",
                "--health-cmd",f'test "$(cat /proc/1/comm)" = postgres && pg_isready -q -U folio -d {DB_NAME}',
                "--health-interval","1s","--health-timeout","2s","--health-retries","30",
                "--entrypoint","sh","postgres:17-alpine","-ec",
                'mkdir -m 700 /tmp/f4a-server; cp /fixture/* /tmp/f4a-server/; '
                'chown -R postgres:postgres /tmp/f4a-server; chmod 600 /tmp/f4a-server/server.key; '
                'exec docker-entrypoint.sh postgres -c listen_addresses="*" -c ssl=on '
                '-c ssl_min_protocol_version=TLSv1.2 -c ssl_cert_file=/tmp/f4a-server/server.crt '
                '-c ssl_key_file=/tmp/f4a-server/server.key -c hba_file=/tmp/f4a-server/pg_hba.conf '
                '-c password_encryption=scram-sha-256')
            assert re.fullmatch("[0-9a-f]{64}",db)
            until=time.monotonic()+45
            while docker("inspect","--format","{{.State.Health.Status}}",db)!="healthy":
                assert running(db) and time.monotonic()<until,"F4A_DB_STARTUP_TIMEOUT"
                time.sleep(.2)
            fixture_identity(db,name)
            raw=docker("inspect","--format",
                '{{.Image}}|{{range .NetworkSettings.Networks}}{{.NetworkID}}|{{.EndpointID}}|{{.IPAddress}}|{{.IPPrefixLen}}{{end}}',db)
            db_image,network_id,endpoint,ipv4,prefix=raw.split("|")
            assert network_id==nid and ipv4!=gateway
            pin=relay.DbEndpointPin(db,db_image,nid,endpoint,ipv4,int(prefix))
            assert q(db,"SELECT current_database()||'|'||current_user||'|'||current_setting('ssl');")==DB_NAME+"|folio|on"
            assert q(db,"SELECT count(*) FROM pg_hba_file_rules WHERE error IS NOT NULL;")=="0"
            migrate(db)
            baseline=q(db,acl.SNAPSHOT)
            data=q(db,acl.DATA)
            sql(db,fixed_lifecycle(INSTALL))
            # Only CI-local gate and fixture project/name substitutions.
            # Real Docker inspect, endpoint validation and numeric dial
            # remain in the original PostgresFixedRelay implementation.
            with patch.object(relay,"_require_live_gate",require_tls_fixture), \
                 patch.object(relay,"DB_PROJECT",name),patch.object(relay,"DB_NETWORK",network):
                relay._revalidate(pin,time.monotonic()+5)
                scenario(db,image,pin,gateway,root,client/"server-ca.crt",name,"crash",data)
                scenario(db,image,pin,gateway,root,client/"server-ca.crt",name,"deadline",data)
                relay._revalidate(pin,time.monotonic()+5)
            assert relay.MD08_F2C1_LIVE_DB_RELAY_ACTIVATED is False
            sql(db,fixed_lifecycle(REMOVE))
            assert q(db,acl.ABSENT)=="t" and q(db,acl.SNAPSHOT)==baseline and q(db,acl.DATA)==data
            print("FOLIOSENTRY_MD08C5F4A_ACL_AND_DATA_RESTORED_PASS",flush=True)
        finally:
            # Exact fixture ownership; no broad prune. Check failed docker
            # run by fixed name/label, including partial creation.
            for label in (name+"-crash",name+"-deadline"):
                found=docker("ps","-aq","--no-trunc","--filter","label=foliosentry.fixture="+label)
                if found:
                    assert re.fullmatch("[0-9a-f]{64}",found)
                    remove_owned(found,label)
            found=docker("ps","-aq","--no-trunc","--filter","name=^/"+name+"-db$")
            if found:
                assert re.fullmatch("[0-9a-f]{64}",found) and (db is None or found==db)
                remove_owned(found,name)
            # Recover the exact owned object even if create returned late.
            net_found=docker("network","ls","-q","--no-trunc","--filter","name=^"+network+"$")
            if net_found:
                assert re.fullmatch("[0-9a-f]{64}",net_found) and (nid is None or net_found==nid)
                nid=net_found
                assert docker("network","inspect","--format",
                    '{{.Id}}|{{index .Labels "foliosentry.fixture"}}|{{len .Containers}}',nid)==nid+"|"+name+"|0"
                docker("network","rm",nid,timeout=20)
                assert not docker("network","ls","-q","--filter","id="+nid)
            image_found=docker("image","ls","-q","--no-trunc",image_tag)
            if image_found:
                assert re.fullmatch("sha256:[0-9a-f]{64}",image_found) and (image is None or image_found==image)
                image=image_found
                assert docker("image","inspect","--format",
                    '{{.Id}}|{{index .Config.Labels "foliosentry.fixture"}}',image_tag)==image+"|"+name
                docker("image","rm",image_tag,timeout=30)
                assert not docker("image","ls","-q",image_tag)
    print("FOLIOSENTRY_MD08C5F4A_ISOLATED_DOCKER_FAULT_LIFECYCLE_PASS",flush=True)


if __name__=="__main__":
    main()
