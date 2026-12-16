"""F3C2 live HBA/SSL reload and inverse on an owned disposable PG17 network.

No production connections, host ports, raw operational configuration or real
credentials. Existing F3B2 relay and F3C1 ACL contracts are unchanged.
"""
from __future__ import annotations

from contextlib import contextmanager
import hashlib
import ipaddress
import os
from pathlib import Path
import secrets
import select
import subprocess
import tempfile
import time

if not (
    os.environ.get("GITHUB_ACTIONS") == "true"
    and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
    and os.environ.get("FOLIOSENTRY_MD08F3C2_ISOLATED_TRANSITION_TEST") == "yes"
    and os.environ.get("FOLIOSENTRY_DB_HOST") == "127.0.0.1"
    and os.environ.get("FOLIOSENTRY_DB_PORT") == "5432"
    and os.environ.get("FOLIOSENTRY_DB_NAME") == "folio_ci"
    and os.environ.get("FOLIOSENTRY_DB_USER") == "folio_ci"
    and os.environ.get("FOLIOSENTRY_DB_PASSWORD") == "ci-only-not-a-real-secret"
    and not os.environ.get("FOLIOSENTRY_DB_PASSWORD_FILE")
    and not any(k.startswith("PG") for k in os.environ)
):
    raise SystemExit("F3C2_ISOLATED_CI_GUARD_REQUIRED")

from md08f3c2_hba_transition import BASE_HBA, DB, WRITER, DEFINER, TLS_HOST, transition_hba

SERVER_DIR = "/tmp/f3c2-server"
HBA_PATH = SERVER_DIR + "/pg_hba.conf"
CA_PATH = "/fixture/ca.crt"
APP_PASSWORD = "ci-only-f3c2-app"
WORKER_PASSWORD = "ci-only-f3c2-worker"


def run(args, *, input=None, timeout=30, check=True):
    p = subprocess.run(args, input=input, text=True, capture_output=True,
                       timeout=timeout, check=False)
    if check and p.returncode:
        known = ("pg_hba.conf rejects", "password authentication failed",
                 "is not permitted to log in", "permission denied",
                 "certificate verify failed", "connection refused",
                 "does not exist", "syntax error")
        kind = next((k for k in known if k in p.stderr.lower()), "UNCLASSIFIED")
        raise AssertionError("F3C2_COMMAND_FAILED:" + args[0] + ":" + kind)
    return p


def out(args, **kwargs):
    return run(args, **kwargs).stdout.strip()


def certs(root):
    server, client = root / "server", root / "client"
    server.mkdir(mode=0o700)
    client.mkdir(mode=0o700)
    def openssl(*args):
        run(["openssl", *map(str, args)], timeout=20)
    ca, key = root / "ca.crt", root / "ca.key"
    openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
            "-subj", "/CN=F3C2 isolated CA", "-addext", "basicConstraints=critical,CA:TRUE",
            "-keyout", key, "-out", ca)
    openssl("req", "-newkey", "rsa:2048", "-nodes",
            "-subj", "/CN="+TLS_HOST, "-keyout", server/"server.key", "-out", root/"server.csr")
    ext = root / "server.ext"
    ext.write_text("subjectAltName=DNS:"+TLS_HOST+"\nextendedKeyUsage=serverAuth\n")
    openssl("x509", "-req", "-in", root/"server.csr", "-CA", ca, "-CAkey", key,
            "-CAcreateserial", "-days", "1", "-extfile", ext, "-out", server/"server.crt")
    (server/"server.key").chmod(0o600)
    (server/"pg_hba.conf").write_text(BASE_HBA)
    (client/"ca.crt").write_bytes(ca.read_bytes())
    # Public CA only for loopback tests inside DB; no CA private key mounted.
    (server/"ca.crt").write_bytes(ca.read_bytes())
    return server, client


def psql_args(cid, *, role="folio", db=DB, address=None, tls=False,
              password=APP_PASSWORD, replication=False, ca=CA_PATH):
    args = ["docker", "exec", "-i", cid, "env", "-i",
            "PATH=/usr/local/bin:/usr/bin:/bin", "LC_ALL=C",
            "PGCONNECT_TIMEOUT=2", "PGOPTIONS=-c statement_timeout=5000 -c lock_timeout=1000",
            "PGPASSFILE=/dev/null", "PGGSSENCMODE=disable", "PGSSLNEGOTIATION=postgres",
            "PGSSLMODE="+("verify-full" if tls else "disable"),
            "PGCHANNELBINDING="+("require" if tls else "disable"),
            "PGPASSWORD="+password, "PGSSLROOTCERT="+ca]
    if address is None:
        args += ["PGHOST=/var/run/postgresql"]
    else:
        ipaddress.ip_address(address)
        args += ["PGHOST="+TLS_HOST, "PGHOSTADDR="+address]
    database = "dbname="+db+" replication=true" if replication else db
    return args + ["psql", "-X", "-w", "-qAt", "-v", "ON_ERROR_STOP=1",
                   "-U", role, "-d", database]


def query(cid, statement, **kwargs):
    return out(psql_args(cid, **kwargs), input=statement, timeout=15)


def deny(cid, expected, **kwargs):
    p = run(psql_args(cid, **kwargs),
            input="IDENTIFY_SYSTEM;\n" if kwargs.get("replication") else "SELECT 1;\n",
            check=False, timeout=15)
    assert p.returncode != 0 and expected in p.stderr, "F3C2_DENIAL_MISSING:"+expected


def cfg_hash(cid):
    return out(["docker", "exec", cid, "sha256sum", HBA_PATH]).split()[0]


def write_hba(cid, contents):
    # Only the owned fixture's fixed temporary HBA path. Atomic replacement.
    run(["docker", "exec", "-i", "-u", "postgres", cid, "sh", "-ec",
         'umask 077; cat > /tmp/f3c2-server/pg_hba.next; '
         'mv /tmp/f3c2-server/pg_hba.next /tmp/f3c2-server/pg_hba.conf'],
        input=contents)
    assert cfg_hash(cid) == hashlib.sha256(contents.encode()).hexdigest()


def parsed(cid, count):
    assert query(cid, "SELECT count(*)||'|'||count(*) FILTER (WHERE error IS NOT NULL) FROM pg_hba_file_rules;")==f"{count}|0"


def reload_ssl(cid, expected):
    assert query(cid, "SELECT pg_reload_conf();") == "t"
    deadline = time.monotonic()+10
    while query(cid, "SHOW ssl;") != expected:
        assert time.monotonic()<deadline, "F3C2_SSL_RELOAD_TIMEOUT"
        time.sleep(.1)


def endpoint(cid, network, nid):
    tpl = '{{range $k,$n := .NetworkSettings.Networks}}{{if eq $k "'+network+'"}}{{$n.NetworkID}}|{{$n.EndpointID}}|{{$n.IPAddress}}{{end}}{{end}}'
    result = out(["docker","inspect","--format",tpl,cid]).split("|")
    assert len(result)==3 and result[0]==nid and len(result[1])==64
    ipaddress.IPv4Address(result[2])
    assert out(["docker","inspect","--format","{{len .NetworkSettings.Networks}}|{{len .HostConfig.PortBindings}}",cid])=="1|0"
    return tuple(result)


IDENTITY = """SELECT current_user||'|'||current_database()||'|'||
CASE WHEN ssl THEN 'TLS' ELSE 'PLAIN' END||'|'||
coalesce(host(inet_client_addr()),'UNIX')||'|'||coalesce(version,'NONE')
FROM pg_stat_ssl WHERE pid=pg_backend_pid();"""


def app_check(peer, address, source):
    assert query(peer, IDENTITY, address=address)==f"folio|{DB}|PLAIN|{source}|NONE"
    assert query(peer, "SELECT value FROM public.compat_probe;", address=address)=="42"


def backup_check(cid):
    assert query(cid, IDENTITY)==f"folio|{DB}|PLAIN|UNIX|NONE"
    assert query(cid, "SELECT value FROM public.compat_probe;")=="42"


@contextmanager
def held_app(peer, address):
    # A real persistent plaintext libpq session, across both reloads.
    proc = subprocess.Popen(psql_args(peer,address=address), stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            text=True, bufsize=1)
    def poll():
        assert proc.poll() is None
        proc.stdin.write("SELECT pg_backend_pid()||'|'||value||'|'||CASE WHEN ssl THEN 'TLS' ELSE 'PLAIN' END FROM public.compat_probe, pg_stat_ssl WHERE pid=pg_backend_pid();\n")
        proc.stdin.flush()
        assert select.select([proc.stdout],[],[],5)[0], "F3C2_HELD_APP_TIMEOUT"
        line=proc.stdout.readline().strip()
        pid, result, ssl=line.split("|")
        assert pid.isdecimal() and result=="42" and ssl=="PLAIN"
        return pid
    try:
        first=poll()
        yield lambda: poll()==first
    finally:
        if proc.poll() is None:
            try:
                proc.stdin.write("\\q\n")
                proc.stdin.flush()
                proc.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                proc.kill()
                proc.wait(timeout=5)
        for stream in (proc.stdin,proc.stdout,proc.stderr):
            stream.close()
        assert proc.returncode==0, "F3C2_HELD_APP_CLOSE_FAILED"


def rollback_guard(cid):
    verdict=query(cid, """
        SELECT (SELECT count(*) FROM pg_roles WHERE rolname IN
        ('folio_md08_writer','folio_md08_definer') AND NOT rolcanlogin)=2
        AND NOT EXISTS (SELECT 1 FROM pg_stat_activity
        WHERE usename IN ('folio_md08_writer','folio_md08_definer'));
    """)
    return verdict=="t"


def main():
    name="folio-md08-f3c2-"+secrets.token_hex(8)
    network=name+"-net"
    owned={}
    nid=None
    with tempfile.TemporaryDirectory(prefix="md08-f3c2-") as tmp:
        try:
            server, client=certs(Path(tmp))
            nid=out(["docker","network","create","--internal","--label",
                     "foliosentry.fixture="+name,network])
            assert len(nid)==64
            assert out(["docker","network","inspect","--format",
                        '{{.Id}}|{{.Internal}}|{{index .Labels "foliosentry.fixture"}}',network])==nid+"|true|"+name
            def start(suffix,args):
                label=name+"-"+suffix
                assert label not in owned
                # Record intended owned name before launch for cleanup on a
                # partial docker run failure; check exact label before removal.
                owned[label]=None
                cid=out(["docker","run","--detach","--pull","never","--name",label,
                         "--network",network,"--label","foliosentry.fixture="+name,*args])
                assert len(cid)==64
                owned[label]=cid
                return cid

            db=start("db",["--tmpfs","/var/lib/postgresql/data:rw,nosuid,nodev,size=256m",
                "--mount",f"type=bind,src={server},dst=/fixture,readonly",
                "-e","POSTGRES_USER=folio","-e","POSTGRES_DB="+DB,
                "-e","POSTGRES_PASSWORD="+APP_PASSWORD,"--entrypoint","sh","postgres:17-alpine","-ec",
                'mkdir -m 700 /tmp/f3c2-server; cp /fixture/* /tmp/f3c2-server/; '
                'chown -R postgres:postgres /tmp/f3c2-server; chmod 600 /tmp/f3c2-server/server.key; '
                'exec docker-entrypoint.sh postgres -c listen_addresses="*" '
                '-c hba_file=/tmp/f3c2-server/pg_hba.conf '
                '-c ssl_cert_file=/tmp/f3c2-server/server.crt '
                '-c ssl_key_file=/tmp/f3c2-server/server.key '
                '-c ssl_min_protocol_version=TLSv1.2 -c password_encryption=scram-sha-256'])
            for suffix in ("app","writer"):
                start(suffix,["--mount",f"type=bind,src={client},dst=/fixture,readonly",
                              "--entrypoint","sh","postgres:17-alpine","-ec","exec sleep 600"])
            app,writer=owned[name+"-app"],owned[name+"-writer"]
            pins={c:endpoint(c,network,nid) for c in (db,app,writer)}
            address,app_ip,writer_ip=(pins[c][2] for c in (db,app,writer))
            assert len({address,app_ip,writer_ip})==3
            candidate=transition_hba(writer_ip)

            until=time.monotonic()+45
            while True:
                p=run(["docker","exec",db,"sh","-ec",
                       'test "$(cat /proc/1/comm)" = postgres && pg_isready -U folio -d '+DB],
                      check=False,timeout=5)
                if p.returncode==0:
                    break
                assert time.monotonic()<until,"F3C2_STARTUP_TIMEOUT"
                time.sleep(.2)

            assert query(db,"SELECT current_database()||'|'||current_user||'|'||(current_setting('server_version_num')::int/10000)::text;")==DB+"|folio|17"
            assert query(db,"SHOW ssl;")=="off"
            started=query(db,"SELECT pg_postmaster_start_time();")
            assert started
            ssl_baseline=query(db,"SELECT setting||'|'||source FROM pg_settings WHERE name='ssl';")
            auto_baseline=query(db,"SELECT count(*) FROM pg_file_settings WHERE name='ssl' AND sourcefile LIKE '%/postgresql.auto.conf';")
            assert auto_baseline=="0"
            original_hash=cfg_hash(db)
            assert original_hash==hashlib.sha256(BASE_HBA.encode()).hexdigest()
            parsed(db,7)
            query(db,"""
                CREATE TABLE public.compat_probe(value int);
                INSERT INTO public.compat_probe VALUES(42);
                CREATE ROLE folio_md08_writer NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS CONNECTION LIMIT 1;
                CREATE ROLE folio_md08_definer NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS;
            """)
            app_check(app,address,app_ip)
            backup_check(db)
            deny(app,"password authentication failed",address=address,password="wrong-fixture-password")
            deny(app,"server does not support SSL",address=address,tls=True)
            deny(db,"is not permitted to log in",role=WRITER)
            print("FOLIOSENTRY_MD08C5F3C2_LEGACY_7_RULES_PASS",flush=True)

            with held_app(app,address) as still_same:
                # HBA first, SSL setting second, then one reload. Keep both
                # restricted roles NOLOGIN until loaded TLS/HBA is proven.
                assert rollback_guard(db)
                write_hba(db,candidate)
                # hostssl may be warned about while SSL is OFF. Validate
                # actual parse/order after enabling and reloading.
                query(db,"ALTER SYSTEM SET ssl='on';")
                reload_ssl(db,"on")
                parsed(db,12)
                app_check(app,address,app_ip)
                backup_check(db)
                assert still_same()
                # Confirm unchanged legacy suffix in the parsed order too.
                assert query(db,"SELECT string_agg(type||':'||auth_method,',' ORDER BY rule_number) FROM pg_hba_file_rules WHERE rule_number>5;") == (
                    "local:trust,host:trust,host:trust,local:trust,host:trust,host:trust,host:scram-sha-256")
                deny(db,"pg_hba.conf rejects connection",role=WRITER)
                # Test-only enablement after reload; no real credentials.
                query(db,"ALTER ROLE folio_md08_writer LOGIN PASSWORD '"+WORKER_PASSWORD+"';")
                assert not rollback_guard(db)
                try:
                    args=dict(role=WRITER,address=address,tls=True,password=WORKER_PASSWORD)
                    row=query(writer,IDENTITY,**args).split("|")
                    assert row[:4]==[WRITER,DB,"TLS",writer_ip] and row[4] in ("TLSv1.2","TLSv1.3")
                    deny(writer,"pg_hba.conf rejects connection",**{**args,"tls":False})
                    deny(app,"pg_hba.conf rejects connection",**args)
                    deny(writer,"pg_hba.conf rejects connection",**{**args,"db":"postgres"})
                    deny(writer,"password authentication failed",**{**args,"password":"wrong-fixture-password"})
                    deny(db,"pg_hba.conf rejects connection",role=WRITER)
                    # Existing IPv4/IPv6 trust rules must never match writer.
                    for loopback in ("127.0.0.1","::1"):
                        deny(db,"pg_hba.conf rejects connection",**{**args,"address":loopback,"ca":SERVER_DIR+"/ca.crt"})
                    deny(writer,"pg_hba.conf rejects replication connection",**args,replication=True)
                    deny(db,"pg_hba.conf rejects replication connection",role=WRITER,replication=True)
                    deny(writer,"pg_hba.conf rejects connection",**{**args,"role":DEFINER})
                    deny(db,"pg_hba.conf rejects connection",role=DEFINER)
                    print("FOLIOSENTRY_MD08C5F3C2_WRITER_TLS_AND_LEGACY_TRUST_DENIAL_PASS",flush=True)
                finally:
                    query(db,"ALTER ROLE folio_md08_writer NOLOGIN PASSWORD NULL;")
                until=time.monotonic()+5
                while not rollback_guard(db):
                    assert time.monotonic()<until,"F3C2_RESTORE_GUARD_HOLD"
                    time.sleep(.1)
                app_check(app,address,app_ip)
                backup_check(db)
                assert still_same()
                print("FOLIOSENTRY_MD08C5F3C2_EXISTING_TCP_UNIX_COMPAT_PASS",flush=True)

                # Restore only the fixture. NOLOGIN plus zero sessions before
                # removing the writer-specific rules prevents a trust gap.
                assert rollback_guard(db)
                write_hba(db,BASE_HBA)
                query(db,"ALTER SYSTEM RESET ssl;")
                reload_ssl(db,"off")
                parsed(db,7)
                assert cfg_hash(db)==original_hash
                assert query(db,"SELECT setting||'|'||source FROM pg_settings WHERE name='ssl';")==ssl_baseline
                assert query(db,"SELECT count(*) FROM pg_file_settings WHERE name='ssl' AND sourcefile LIKE '%/postgresql.auto.conf';")==auto_baseline
                app_check(app,address,app_ip)
                backup_check(db)
                assert still_same()
                deny(app,"password authentication failed",address=address,password="wrong-fixture-password")
                deny(app,"server does not support SSL",address=address,tls=True)
                deny(db,"is not permitted to log in",role=WRITER)
                assert rollback_guard(db)
                assert all(endpoint(c,network,nid)==pins[c] for c in pins)
                assert query(db,"SELECT pg_postmaster_start_time();")==started
                assert query(db,"SELECT count(*) FROM pg_settings WHERE name IN ('ssl','hba_file','ssl_cert_file','ssl_key_file') AND pending_restart;")=="0"
            print("FOLIOSENTRY_MD08C5F3C2_HBA_SSL_RESTORE_PASS",flush=True)
        finally:
            # Never remove by broad filter. Verify each owned ID/label,
            # then network identity and absence of remaining endpoints.
            for label,cid in reversed(tuple(owned.items())):
                p=run(["docker","inspect","--format",'{{.Id}}|{{index .Config.Labels "foliosentry.fixture"}}',label],check=False)
                if p.returncode==0:
                    found,tag=p.stdout.strip().split("|")
                    assert tag==name and (cid is None or cid==found)
                    run(["docker","rm","-f","-v",found],timeout=20)
                assert run(["docker","inspect",label],check=False).returncode!=0
            p=run(["docker","network","inspect","--format",
                   '{{.Id}}|{{index .Labels "foliosentry.fixture"}}|{{len .Containers}}',network],check=False)
            if p.returncode==0:
                found,tag,count=p.stdout.strip().split("|")
                assert tag==name and (nid is None or nid==found) and count=="0"
                run(["docker","network","rm",found],timeout=20)
            assert run(["docker","network","inspect",network],check=False).returncode!=0
    print("FOLIOSENTRY_MD08C5F3C2_ISOLATED_TLS_HBA_TRANSITION_PASS",flush=True)


if __name__=="__main__":
    main()
