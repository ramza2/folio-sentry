"""F3C3 combined recovery fixture: actual ACL/HBA, app and synthetic restore.

Hosted CI only. No operational commands, endpoints, credentials or KIS.
Reuses the previously admitted F3C1/F3C2 candidates, not their main tests.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
from itertools import product
import os
from pathlib import Path
import secrets
import select
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch

if not (
    os.environ.get("GITHUB_ACTIONS") == "true"
    and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
    and os.environ.get("FOLIOSENTRY_MD08F3C3_ISOLATED_RECOVERY_TEST") == "yes"
    and os.environ.get("FOLIOSENTRY_DB_HOST") == "127.0.0.1"
    and os.environ.get("FOLIOSENTRY_DB_PORT") == "5432"
    and os.environ.get("FOLIOSENTRY_DB_NAME") == "folio_ci"
    and os.environ.get("FOLIOSENTRY_DB_USER") == "folio_ci"
    and os.environ.get("FOLIOSENTRY_DB_PASSWORD") == "ci-only-not-a-real-secret"
    and not os.environ.get("FOLIOSENTRY_DB_PASSWORD_FILE")
    and not any(k.startswith("PG") for k in os.environ)
):
    raise SystemExit("F3C3_ISOLATED_CI_GUARD_REQUIRED")

from md08f3c1_acl_lifecycle import DB, REVISION, WRITER, DEFINER, IDENTITY, PREFLIGHT, INSTALL, REMOVE, transaction
import test_md08f3c1_acl_lifecycle_isolated_ci as acl
import test_md08f3c2_tls_transition_isolated_ci as net
from md08f3c2_hba_transition import DB as HBA_DB, BASE_HBA, transition_hba
from md08f3c3_schema_manifest import parse_manifest, duplicate_keys, manifest_differences

ROOT = Path(__file__).resolve().parents[1]
OWNER_PASSWORD = "ci-only-f3c3-synthetic-owner"
APP_PASSWORD = "ci-only-f3c3-synthetic-db"
INSTRUMENT = "11111111-1111-4111-8111-111111111111"
ARCHIVE_LIMIT = 4 * 1024 * 1024


class InjectedFailure(Exception):
    pass


def q(cid, statement, **kwargs):
    return acl.value(cid, statement, **kwargs)


def sql(cid, statement, **kwargs):
    return acl.sql(cid, statement, **kwargs)


def candidate_hba(ip):
    # Reuse the C2 prefix with exactly its one fixed fixture DB token changed
    # to the C1 lifecycle DB in this separate cluster. No arbitrary target.
    text = transition_hba(ip)
    token = "hostssl "+HBA_DB+" "+WRITER+" "
    assert text.count(token) == 1
    return text.replace(token, "hostssl "+DB+" "+WRITER+" ", 1)


def wait_ready(cid):
    deadline = time.monotonic()+45
    while True:
        p = net.run(["docker","exec",cid,"sh","-ec",
                     'test "$(cat /proc/1/comm)" = postgres && pg_isready -U folio -d '+DB],
                    check=False,timeout=5)
        if p.returncode == 0:
            break
        assert time.monotonic() < deadline, "F3C3_STARTUP_TIMEOUT"
        time.sleep(.2)
    assert q(cid,"SELECT current_database()||'|'||current_user||'|'||(current_setting('server_version_num')::int/10000)::text;") == DB+"|folio|17"


def migrate(cid):
    env = {k:v for k,v in os.environ.items() if not k.startswith(("FOLIOSENTRY_","PG"))}
    env.update(FOLIOSENTRY_DB_HOST="127.0.0.1",FOLIOSENTRY_DB_PORT="5432",
               FOLIOSENTRY_DB_USER="folio",FOLIOSENTRY_DB_NAME=DB,
               FOLIOSENTRY_DB_PASSWORD=APP_PASSWORD)
    assert Path.cwd() == ROOT
    migration = acl.run([sys.executable,"-m","alembic","upgrade",REVISION,"--sql"],
                        env=env,timeout=60).stdout
    assert migration.strip()
    sql(cid,migration,timeout=60)
    assert q(cid,"SELECT version_num FROM public.alembic_version;") == REVISION


def reload_to(cid, expected, rules):
    assert q(cid,"SELECT pg_reload_conf();") == "t"
    deadline = time.monotonic()+10
    while q(cid,"SHOW ssl;") != expected:
        assert time.monotonic() < deadline, "F3C3_RELOAD_TIMEOUT"
        time.sleep(.1)
    assert q(cid,"SELECT count(*)||'|'||count(*) FILTER (WHERE error IS NOT NULL) FROM pg_hba_file_rules;") == f"{rules}|0"


def no_credential(cid):
    return q(cid,"""
        SELECT (SELECT count(*) FROM pg_authid WHERE rolname IN
         ('folio_md08_writer','folio_md08_definer') AND NOT rolcanlogin
         AND rolpassword IS NULL)=2
         AND NOT EXISTS (SELECT 1 FROM pg_stat_activity WHERE usename IN
         ('folio_md08_writer','folio_md08_definer'));
    """) == "t"


def activate_transport(cid, source):
    assert no_credential(cid)
    net.write_hba(cid,candidate_hba(source))
    sql(cid,"ALTER SYSTEM SET ssl='on';")
    reload_to(cid,"on",12)
    # A real new socket proves the restrictive prefix is loaded before LOGIN.
    net.deny(cid,"pg_hba.conf rejects connection",role=WRITER,db=DB)


def restore_transport_and_acl(cid, baseline_hash, ssl_setting):
    assert no_credential(cid), "F3C3_RESTORE_CREDENTIAL_HOLD"
    assert q(cid,"SELECT count(*) FROM md08_restricted.approved_window;") == "0"
    net.write_hba(cid,BASE_HBA)
    sql(cid,"ALTER SYSTEM RESET ssl;")
    reload_to(cid,"off",7)
    assert net.cfg_hash(cid)==baseline_hash
    assert q(cid,"SELECT setting||'|'||source FROM pg_settings WHERE name='ssl';")==ssl_setting
    assert q(cid,"SELECT count(*) FROM pg_file_settings WHERE name='ssl' AND sourcefile LIKE '%/postgresql.auto.conf';")=="0"
    sql(cid,transaction(REMOVE))
    assert q(cid,acl.ABSENT)=="t"


@contextmanager
def actual_backend(address, db_cid):
    """Actual FastAPI/SQLAlchemy on hosted runner, exact owned bridge IP only."""
    from ipaddress import IPv4Address
    assert str(IPv4Address(address)) == address
    env = {k:v for k,v in os.environ.items() if not k.startswith(("FOLIOSENTRY_","PG"))}
    origin = "https://f3c3-app.invalid"
    env.update(FOLIOSENTRY_DB_HOST=address,FOLIOSENTRY_DB_PORT="5432",
               FOLIOSENTRY_DB_USER="folio",FOLIOSENTRY_DB_NAME=DB,
               FOLIOSENTRY_DB_PASSWORD=APP_PASSWORD,
               FOLIOSENTRY_AUTH_ALLOWED_ORIGINS=origin,
               FOLIOSENTRY_AUTH_COOKIE_SECURE="true",
               FOLIOSENTRY_MD06_CONFLICT_REVIEW_ENABLED="yes",
               FOLIOSENTRY_MD06_CONFLICT_RESOLUTION_ENABLED="no",
               PGPASSFILE="/dev/null",PGGSSENCMODE="disable",
               PGOPTIONS="-c statement_timeout=5000 -c lock_timeout=1000")
    with patch.dict(os.environ,env,clear=True):
        from fastapi.testclient import TestClient
        from sqlalchemy import text
        from app.config import get_settings
        from app.database import get_engine
        from app import auth
        from app.main import app
        get_settings.cache_clear()
        get_engine.cache_clear()
        engine = get_engine()
        try:
            with engine.connect() as conn:
                assert tuple(conn.execute(text("SELECT current_database(),current_user,host(inet_server_addr())")).one())==(DB,"folio",address)
            # Replace ONLY the synthetic seed hash via the real hasher.
            digest = auth.HASHER.hash(OWNER_PASSWORD)
            assert "'" not in digest
            sql(db_cid,"UPDATE public.auth_owner SET password_hash='"+digest+"' WHERE id=1;")
            with TestClient(app,base_url=origin) as client:
                assert client.get("/api/health/ready").status_code==200
                assert client.get("/api/v1/market-data/conflicts").status_code==401
                login=client.post("/api/v1/auth/login",headers={"Origin":origin},
                                  json={"username":"ci-synthetic","password":OWNER_PASSWORD})
                assert login.status_code==200
                csrf=login.json()["csrf_token"]

                def check(*, fresh_ssl=None):
                    if fresh_ssl is not None:
                        # Exercise actual application connection creation after
                        # each reload, not just an already pooled connection.
                        engine.dispose()
                        with engine.connect() as conn:
                            fact=conn.execute(text(
                                "SELECT current_database(), current_user, ssl "
                                "FROM pg_stat_ssl WHERE pid=pg_backend_pid()")).one()
                            assert tuple(fact)==(DB,"folio",fresh_ssl)
                    assert client.get("/api/health/ready").json()["status"]=="ready"
                    assert client.get("/api/v1/auth/me").json()["username"]=="ci-synthetic"
                    assert client.get("/api/v1/instruments/"+INSTRUMENT).status_code==200
                    summary=client.get("/api/v1/market-data/conflicts/summary")
                    assert summary.status_code==200
                    assert summary.json()["counts"]=={"PENDING":0,"KEEP_EXISTING":1,"CORRECTED":0}
                    listing=client.get("/api/v1/market-data/conflicts")
                    assert listing.status_code==200 and len(listing.json()["items"])==1
                    item=listing.json()["items"][0]
                    assert item["state"]=="KEEP_EXISTING" and item["reference_only"] is True
                    caps=client.get("/api/v1/market-data/conflict-capabilities")
                    assert caps.status_code==200 and caps.json()["resolution_allowed"] is False
                    return item["snapshot_sha256"]

                def md06_replay():
                    # Actual existing strict MD06 collector storage path,
                    # not provider or scheduling, and no admission bypass.
                    from app.md06_daily_collector import load_targets,store_batch
                    from app.market_data import DailyBarBatch,DailyBarCandidate
                    from app.price_repository import PriceBarStorageError
                    targets=load_targets(engine,"KR",conflict_mode=False)
                    assert len(targets)==1 and str(targets[0].instrument_id)==INSTRUMENT
                    now=datetime(2026,11,20,2,tzinfo=timezone.utc)
                    bar=DailyBarCandidate(date(2026,11,19),Decimal("100"),Decimal("110"),
                                          Decimal("90"),Decimal("105"),123,"RAW","KIS",now)
                    batch=DailyBarBatch(targets[0].identity,(bar,))
                    result=store_batch(engine,targets[0],batch,now,conflict_mode=False)
                    assert (result.inserted,result.unchanged)==(0,1)
                    bad=replace(batch,bars=(replace(bar,close=Decimal("106")),))
                    try:
                        store_batch(engine,targets[0],bad,now,conflict_mode=False)
                    except PriceBarStorageError as exc:
                        assert str(exc)=="PRICE_BAR_CONFLICT_NEEDS_REVIEW"
                    else:
                        raise AssertionError("F3C3_MD06_CONFLICT_ACCEPTED")
                try:
                    yield check,md06_replay
                finally:
                    logout=client.post("/api/v1/auth/logout",headers={"Origin":origin,"X-CSRF-Token":csrf})
                    assert logout.status_code==200
        finally:
            engine.dispose()
            get_engine.cache_clear()
            get_settings.cache_clear()


def writer_session(cid, peer, address, source, on_active):
    """Inject a lost worker with an uncommitted approved write, then fence it."""
    password=secrets.token_hex(32)
    now=datetime.now(timezone.utc)
    day=now.date()-timedelta(days=10)
    while day.weekday()>=5:
        day-=timedelta(days=1)
    approval="f3c3-fixture"
    job="22222222-2222-4222-8222-222222222222"
    attempt="33333333-3333-4333-8333-333333333333"
    start=day-timedelta(days=99)
    target_start=day-timedelta(days=364)
    sql(cid,f"""
        INSERT INTO md08_restricted.approved_window
        (singleton,approval_id,job_id,attempt_id,instrument_key,instrument_id,
         target_start,target_end,window_start,window_end,expires_at)
        VALUES (true,'{approval}','{job}','{attempt}','KR:005930','{INSTRUMENT}',
          '{target_start}','{day}','{start}','{day}',clock_timestamp()+interval '90 seconds');
        ALTER ROLE folio_md08_writer LOGIN PASSWORD '{password}' VALID UNTIL '{(now+timedelta(seconds=90)).isoformat()}';
    """)
    assert q(cid,"""
        SELECT rolcanlogin AND rolconnlimit=1 AND rolvaliduntil>clock_timestamp()
           AND rolpassword LIKE 'SCRAM-SHA-256$%'
        FROM pg_authid WHERE rolname='folio_md08_writer';
    """)=="t"
    args=dict(role=WRITER,db=DB,address=address,tls=True,password=password)
    # Incorrect secret denied before creating a physical session.
    net.deny(peer,"password authentication failed",**{**args,"password":"wrong-fixture-secret"})
    proc=subprocess.Popen(net.psql_args(peer,**args),stdin=subprocess.PIPE,
                          stdout=subprocess.PIPE,stderr=subprocess.PIPE,text=True,bufsize=1)
    def ask(statement):
        assert proc.poll() is None
        proc.stdin.write(statement+"\n")
        proc.stdin.flush()
        assert select.select([proc.stdout],[],[],5)[0],"F3C3_WRITER_RESPONSE_TIMEOUT"
        line=proc.stdout.readline().strip()
        assert line,"F3C3_WRITER_RESPONSE_EMPTY"
        return line
    try:
        row=ask("""SELECT pg_backend_pid()||'|'||current_user||'|'||
                 current_database()||'|'||host(inet_client_addr())||'|'||
                 CASE WHEN ssl THEN 'TLS' ELSE 'PLAIN' END
                 FROM pg_stat_ssl WHERE pid=pg_backend_pid();""").split("|")
        assert len(row)==5 and row[0].isdecimal() and row[1:]==[WRITER,DB,source,"TLS"]
        pid=int(row[0])
        # Capture server-side backend identity before the injected failure.
        identity=q(cid,f"""SELECT pid||'|'||backend_start||'|'||host(client_addr)
           FROM pg_stat_activity WHERE pid={pid} AND usename='{WRITER}'
           AND datname='{DB}' AND backend_type='client backend';""")
        assert identity.startswith(str(pid)+"|") and identity.endswith("|"+source)
        assert ask(f"""BEGIN; SELECT md08_restricted.write_bar(
          '{approval}','{job}'::uuid,'{attempt}'::uuid,'{start}'::date,'{day}'::date,
          'KR:005930','{INSTRUMENT}'::uuid,'{day}'::date,100,110,90,105,123,
          clock_timestamp());""")=="t"
        assert q(cid,"SELECT count(*) FROM public.price_bar;")=="1"
        # A second physical connection with the same valid credential is
        # refused while the first is holding the uncommitted write.
        net.deny(peer,"too many connections for role",**args)
        # Expiry affects new authentication, NOT the already open transaction.
        sql(cid,"ALTER ROLE folio_md08_writer VALID UNTIL '2000-01-01T00:00:00Z';")
        net.deny(peer,"password authentication failed",**args)
        assert ask("SELECT 1;")=="1"
        # Real owner API remains available while the expired writer still
        # holds an uncommitted transaction; only writer will be fenced.
        on_active()
        # Model a supervisor loss after a real write but before commit.
        try:
            raise InjectedFailure("F3C3_WORKER_LOST_BEFORE_COMMIT")
        except InjectedFailure:
            sql(cid,"ALTER ROLE folio_md08_writer NOLOGIN PASSWORD NULL;")
            assert not no_credential(cid)
            acl.denied(cid,transaction(REMOVE),"F3C1_REVOKE_PRECONDITION_DENIED")
            # Exact PID + captured backend_start + source + role + database
            # guard in the same server query. Never terminate a broad census.
            assert "'" not in identity
            result=q(cid,f"""SELECT pg_terminate_backend(pid,5000)
              FROM pg_stat_activity WHERE pid={pid} AND usename='{WRITER}'
              AND datname='{DB}' AND backend_type='client backend'
              AND pid||'|'||backend_start||'|'||host(client_addr)='{identity}';""")
            assert result=="t","F3C3_EXACT_SESSION_FENCE_FAILED"
        # Prove the original client cannot keep using its terminated session.
        # psql may already have exited or detect termination on the next query.
        if proc.poll() is None:
            try:
                proc.stdin.write("SELECT 1;\n")
                proc.stdin.flush()
            except (BrokenPipeError, OSError):
                pass
            proc.wait(timeout=5)
        assert proc.returncode != 0, "F3C3_TERMINATED_CLIENT_NOT_FAILED"
        # NOLOGIN plus null secret and zero sessions, not TCP EOF success.
        deadline=time.monotonic()+5
        while not no_credential(cid):
            assert time.monotonic()<deadline,"F3C3_SESSION_REMAINS"
            time.sleep(.1)
        # No second writer connection succeeds with the revoked secret.
        p=net.run(net.psql_args(peer,**args),input="SELECT 1;",check=False,timeout=15)
        assert p.returncode!=0 and ("password authentication failed" in p.stderr
                                   or "is not permitted to log in" in p.stderr)
        assert q(cid,"SELECT count(*) FROM public.price_bar;")=="1"
        sql(cid,"DELETE FROM md08_restricted.approved_window;")
        assert q(cid,"SELECT count(*) FROM md08_restricted.approved_window;")=="0"
    finally:
        if proc.poll() is None:
            proc.stdin.close()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
        for stream in (proc.stdin,proc.stdout,proc.stderr):
            stream.close()
    print("FOLIOSENTRY_MD08C5F3C3_CREDENTIAL_FENCE_UNCOMMITTED_ROLLBACK_PASS",flush=True)


# Cross-cluster comparison must not use OIDs. The same-cluster ACL snapshot
# remains mandatory separately. No raw synthetic values need be logged.
LOGICAL = """
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL search_path=pg_catalog,public;
SET LOCAL timezone='UTC';
SET LOCAL datestyle='ISO, YMD';
SET LOCAL standard_conforming_strings=on;
WITH facts(kind, object_key, definition) AS (
 SELECT 'relation', c.relname::text, jsonb_build_array(c.relkind::text,pg_get_userbyid(c.relowner))
 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
 WHERE n.nspname='public' AND c.relkind IN ('r','S','v','m','p','f')
 UNION ALL
 SELECT 'column',c.relname::text||'.'||a.attname::text,
        jsonb_build_array(format_type(a.atttypid,a.atttypmod),a.attnotnull,
                          pg_get_expr(d.adbin,d.adrelid,false))
 FROM pg_attribute a JOIN pg_class c ON c.oid=a.attrelid JOIN pg_namespace n ON n.oid=c.relnamespace
 LEFT JOIN pg_attrdef d ON d.adrelid=c.oid AND d.adnum=a.attnum
 WHERE n.nspname='public' AND a.attnum>0 AND NOT a.attisdropped AND c.relkind IN ('r','p','v','m','f')
 UNION ALL
 SELECT 'index',ic.relname::text,jsonb_build_array(pg_get_indexdef(i.indexrelid,0,false))
 FROM pg_index i JOIN pg_class c ON c.oid=i.indrelid JOIN pg_namespace n ON n.oid=c.relnamespace
 JOIN pg_class ic ON ic.oid=i.indexrelid
 WHERE n.nspname='public'
 UNION ALL
 SELECT 'constraint',c.relname::text||'.'||k.conname::text,jsonb_build_array(pg_get_constraintdef(k.oid,false))
 FROM pg_constraint k JOIN pg_class c ON c.oid=k.conrelid JOIN pg_namespace n ON n.oid=c.relnamespace
 WHERE n.nspname='public'
 UNION ALL
 SELECT 'routine',p.proname::text||'('||pg_get_function_identity_arguments(p.oid)||')',
        jsonb_build_array(pg_get_functiondef(p.oid))
 FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname='public'
 UNION ALL
 SELECT 'trigger',c.relname::text||'.'||t.tgname::text,
        jsonb_build_array(t.tgenabled::text,pg_get_triggerdef(t.oid,false))
 FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid JOIN pg_namespace n ON n.oid=c.relnamespace
 WHERE n.nspname='public' AND NOT t.tgisinternal
)
SELECT jsonb_build_array(kind,object_key,encode(sha256(convert_to(definition::text,'UTF8')),'hex'))::text
FROM facts ORDER BY kind,object_key,definition::text;
ROLLBACK;
"""


# Only the eight CHECKs identified by CI #559, copied from the actual
# migration DDL. A difference outside this set is still a hard failure.
# Compare raw catalog metadata and PostgreSQL-planned expressions to these
# independent expectations; never strip casts, literals or boolean clauses.
def member_spec(table, name, column, length, allowed):
    expr = column + " IN (" + ",".join("'" + v + "'" for v in allowed) + ")"
    samples = (None, *allowed, "", "INVALID", "invalid", allowed[0].lower(),
               " "+allowed[0], allowed[0]+" ")
    return table,name,expr,((column,f"varchar({length})",samples),)


CHECK_SPECS = (
    member_spec("evidence_reference_revision","ck_reference_event_type","event_type",16,
                ("RECORDED","CORRECTED","RETRACTED")),
    member_spec("evidence_reference_revision","ck_reference_source_kind","source_kind",32,
                ("KIS_DOCUMENT","EXCHANGE_NOTICE")),
    ("evidence_reference_revision","ck_reference_revision_link",
     "(revision_no = 1 AND previous_event_sha256 IS NULL AND event_type = 'RECORDED') "
     "OR (revision_no > 1 AND previous_event_sha256 IS NOT NULL "
     "AND length(previous_event_sha256) = 64 AND event_type IN ('CORRECTED','RETRACTED'))",
     (("revision_no","integer",(None,-1,0,1,2,2147483647)),
      ("previous_event_sha256","varchar(64)",(None,"","a"*63,"a"*64)),
      ("event_type","varchar(16)",(None,"RECORDED","CORRECTED","RETRACTED","","INVALID")))),
    member_spec("instrument","ck_instrument_asset_type","asset_type",16,("STOCK","ETF")),
    member_spec("instrument","ck_instrument_market","market",8,("KR","US")),
    member_spec("price_bar","ck_price_bar_basis","price_basis",16,("RAW","ADJUSTED")),
    member_spec("price_bar_conflict_resolution","ck_price_conflict_resolution_decision",
                "decision",16,("KEEP_EXISTING","CORRECTED")),
    member_spec("tracked_instrument","ck_tracked_kind","kind",16,("HOLDING","WATCH")),
)

CHECK_CONTEXT = """
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL search_path=pg_catalog,public;
SET LOCAL timezone='UTC';
SET LOCAL datestyle='ISO, YMD';
SET LOCAL standard_conforming_strings=on;
"""


def check_query(cid, statement):
    return q(cid,CHECK_CONTEXT+statement+";\nROLLBACK;\n")


def check_catalog(cid, table, name, columns):
    # table/name come only from CHECK_SPECS. Do not resolve by truncated key.
    raw=check_query(cid,f"""
      SELECT jsonb_build_object(
        'expr',pg_get_expr(k.conbin,k.conrelid,false),
        'digest',encode(sha256(convert_to(
            jsonb_build_array(pg_get_constraintdef(k.oid,false))::text,'UTF8')),'hex'),
        'flags',jsonb_build_array(k.contype::text,k.convalidated,k.connoinherit,
             k.conislocal,k.coninhcount,k.condeferrable,k.condeferred),
        'columns',(SELECT jsonb_agg(a.attname::text ORDER BY a.attname::text)
                    FROM unnest(k.conkey) AS col(attnum)
                    JOIN pg_attribute a ON a.attrelid=k.conrelid AND a.attnum=col.attnum))
      FROM pg_constraint k JOIN pg_class c ON c.oid=k.conrelid
      JOIN pg_namespace n ON n.oid=c.relnamespace
      WHERE n.nspname='public' AND c.relname='{table}' AND k.conname='{name}'
    """.strip())
    rows=raw.splitlines()
    assert len(rows)==1,"F3C3_CHECK_CATALOG_COUNT_MISMATCH:"+name
    fact=json.loads(rows[0])
    assert fact["flags"]==["c",True,False,True,0,False,False], "F3C3_CHECK_FLAGS_MISMATCH:"+name
    assert fact["columns"]==sorted(columns),"F3C3_CHECK_COLUMNS_MISMATCH:"+name
    assert isinstance(fact["expr"],str) and fact["expr"],"F3C3_CHECK_EXPRESSION_MISSING:"+name
    return fact


def planned_expression(cid, table, expression):
    # EXPLAIN only, not ANALYZE. PostgreSQL's own planner folds constant
    # array/cast representations, retaining variable operators and values.
    plan=json.loads(check_query(cid,
        "EXPLAIN (VERBOSE, COSTS OFF, FORMAT JSON) SELECT ("+expression+
        ") AS check_result FROM public."+table))
    assert type(plan) is list and len(plan)==1
    projection=plan[0]["Plan"]["Output"]
    assert type(projection) is list and len(projection)==1 and type(projection[0]) is str
    return projection[0]


def sample_literal(value, datatype):
    # Fixed fixture values and types only, not any operational/user input.
    if value is None:
        literal="NULL"
    elif type(value) is int:
        literal=str(value)
    else:
        assert type(value) is str
        literal="'"+value.replace("'","''")+"'"
    return literal+"::"+datatype


def check_truth_table(cid, actual, expected, spec):
    names=[col[0] for col in spec]
    rows=list(product(*(col[2] for col in spec)))
    values=",".join("("+",".join(sample_literal(v,col[1]) for v,col in zip(row,spec))+")"
                    for row in rows)
    # IS DISTINCT FROM preserves differences between TRUE, FALSE and NULL.
    result=json.loads(check_query(cid,
        "SELECT jsonb_build_array(count(*),"
        "count(*) FILTER (WHERE ("+actual+") IS DISTINCT FROM ("+expected+")),"
        "count(*) FILTER (WHERE ("+expected+") IS TRUE),"
        "count(*) FILTER (WHERE ("+expected+") IS FALSE),"
        "count(*) FILTER (WHERE ("+expected+") IS NULL)) "
        "FROM (VALUES "+values+") AS sample("+",".join(names)+")"))
    assert len(result)==5 and result[0]==len(rows),"F3C3_CHECK_SAMPLE_COUNT_MISMATCH"
    assert result[1]==0,"F3C3_CHECK_TRUTH_MISMATCH"
    assert sum(result[2:])==len(rows) and all(n>0 for n in result[2:]),"F3C3_CHECK_SAMPLE_COVERAGE"
    return result


def proven_check_manifest(cid, manifest, side):
    normalized=manifest.copy()
    for table,name,expected,spec in CHECK_SPECS:
        key=("constraint",table+"."+name)
        # Require precisely one raw manifest entry, with the exact catalog
        # digest. Never collapse multiplicity or permit a missing object.
        matching=[(record,count) for record,count in manifest.items() if record[:2]==key]
        assert len(matching)==1 and matching[0][1]==1,"F3C3_CHECK_MANIFEST_COUNT:"+name
        record=matching[0][0]
        fact=check_catalog(cid,table,name,[col[0] for col in spec])
        assert fact["digest"]==record[2],"F3C3_CHECK_DIGEST_DRIFT:"+name
        canonical=planned_expression(cid,table,expected)
        actual=planned_expression(cid,table,fact["expr"])
        if actual!=canonical:
            print("F3C3_CHECK_PLAN_MISMATCH="+json.dumps({
                "side":side,"object":key[1],
                "actual_sha256":hashlib.sha256(actual.encode()).hexdigest(),
                "expected_sha256":hashlib.sha256(canonical.encode()).hexdigest()
            },sort_keys=True),flush=True)
            raise AssertionError("F3C3_CHECK_PLAN_MISMATCH:"+name)
        truth=check_truth_table(cid,fact["expr"],expected,spec)
        proof=hashlib.sha256(json.dumps([canonical,fact["flags"],fact["columns"],truth],
                                      ensure_ascii=True,separators=(",",":")).encode()).hexdigest()
        del normalized[record]
        normalized[(*key,proof)]+=1
        print("F3C3_CHECK_MIGRATION_PROOF="+json.dumps({
            "side":side,"object":key[1],"truth_cases":truth[0],
            "canonical_sha256":proof},sort_keys=True),flush=True)
    assert sum(normalized.values())==sum(manifest.values())
    return normalized


def negative_check_proof(cid):
    # Actual PG negative control: substituting an allowed market must
    # change the canonical plan and the three-valued truth result.
    table,name,expected,spec=next(s for s in CHECK_SPECS if s[1]=="ck_instrument_market")
    wrong="market IN ('KR','INVALID')"
    assert planned_expression(cid,table,wrong)!=planned_expression(cid,table,expected)
    try:
        check_truth_table(cid,wrong,expected,spec)
    except AssertionError as exc:
        assert str(exc)=="F3C3_CHECK_TRUTH_MISMATCH"
    else:
        raise AssertionError("F3C3_CHANGED_CHECK_NOT_DETECTED")
    print("F3C3_CHECK_NEGATIVE_CONTROL_PASS",flush=True)


def logical_manifest(cid):
    return parse_manifest(q(cid,LOGICAL))


def compare_logical(source,target):
    before, after = logical_manifest(source), logical_manifest(target)
    # Some catalog objects can share a display key. Keep their complete
    # digest multiset and counts; report the collisions on both sides.
    for side, manifest in (("source",before),("restore",after)):
        duplicates = duplicate_keys(manifest)
        print("F3C3_SCHEMA_DUPLICATE_KEY_COUNT="+side+":"+str(len(duplicates)),flush=True)
        for kind,key,count in duplicates[:30]:
            print("F3C3_SCHEMA_DUPLICATE_KEY="+json.dumps(
                {"side":side,"kind":kind,"object":key,"count":count},
                ensure_ascii=True,sort_keys=True),flush=True)
    assert not duplicate_keys(before) and not duplicate_keys(after),"F3C3_FULL_KEY_COLLISION"
    raw_differences = manifest_differences(before,after)
    print("F3C3_SCHEMA_RAW_DIFFERENCE_COUNT="+str(len(raw_differences)),flush=True)
    negative_check_proof(source)
    # Only eight exact migration CHECKs receive a proven canonical digest.
    # Every other raw record and count stays unchanged.
    before = proven_check_manifest(source,before,"source")
    after = proven_check_manifest(target,after,"restore")
    differences = manifest_differences(before,after)
    if differences:
        print("F3C3_SCHEMA_DIFFERENCE_COUNT="+str(len(differences)),flush=True)
        for kind,key,digest,old,new in differences[:30]:
            print("F3C3_SCHEMA_DIFFERENCE="+json.dumps(
                {"kind":kind,"object":key,"sha256":digest,
                 "source_count":old,"restore_count":new},
                ensure_ascii=True,sort_keys=True),flush=True)
        raise AssertionError("F3C3_RESTORED_LOGICAL_SCHEMA_MISMATCH")
    print("F3C3_CHECK_MIGRATION_EQUIVALENCE_PASS=8",flush=True)
    print("F3C3_SCHEMA_OBJECTS_MATCH="+str(sum(before.values())),flush=True)


def synthetic_restore(source, target):
    assert q(target,"SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname='public' AND c.relkind='r';")=="0"
    # Same pg_dump options and Unix role as production backup, but ONLY
    # synthetic bytes in memory; no operational archive or backup file.
    dump=subprocess.run(["docker","exec",source,"pg_dump","--host=/var/run/postgresql",
        "--username=folio","--dbname="+DB,"--format=custom","--no-owner","--no-acl","--no-password"],
        capture_output=True,timeout=45,check=False)
    assert dump.returncode==0 and dump.stdout.startswith(b"PGDMP") and 0<len(dump.stdout)<=ARCHIVE_LIMIT
    archive=dump.stdout
    digest=hashlib.sha256(archive).digest()
    restored=subprocess.run(["docker","exec","-i",target,"pg_restore","--host=/var/run/postgresql",
        "--username=folio","--dbname="+DB,"--no-owner","--no-acl","--no-password","--exit-on-error","--single-transaction"],
        input=archive,capture_output=True,timeout=60,check=False)
    assert restored.returncode==0 and hashlib.sha256(archive).digest()==digest,"F3C3_SYNTHETIC_RESTORE_FAILED"
    assert q(target,"SELECT version_num FROM public.alembic_version;")==REVISION
    compare_logical(source,target)
    assert q(target,acl.DATA)==q(source,acl.DATA)
    for cid in (source,target):
        # Same guarded baseline as F3C1; no mutation in these DO blocks.
        sql(cid,transaction((IDENTITY,PREFLIGHT)))
        assert q(cid,acl.ABSENT)=="t"
        assert q(cid,"SELECT count(*) FROM public.auth_session;")=="0"
        assert q(cid,"SELECT count(*) FROM public.price_bar_conflict_resolution;")=="1"
    acl.denied(target,"DELETE FROM public.price_bar_conflict_resolution;","PRICE_CONFLICT_APPEND_ONLY")
    print("FOLIOSENTRY_MD08C5F3C3_SYNTHETIC_BACKUP_RESTORE_PASS",flush=True)


def main():
    name="folio-md08-f3c3-"+secrets.token_hex(8)
    network=name+"-net"
    owned={}
    nid=None
    with tempfile.TemporaryDirectory(prefix="md08-f3c3-") as tmp:
        try:
            server,client=net.certs(Path(tmp))
            nid=net.out(["docker","network","create","--internal","--label","foliosentry.fixture="+name,network])
            assert len(nid)==64
            assert net.out(["docker","network","inspect","--format",'{{.Id}}|{{.Internal}}|{{index .Labels "foliosentry.fixture"}}',network])==nid+"|true|"+name
            def start(suffix,network_name,args):
                label=name+"-"+suffix
                assert label not in owned
                owned[label]=None
                cid=net.out(["docker","run","--detach","--pull","never","--name",label,
                             "--network",network_name,"--label","foliosentry.fixture="+name,*args])
                assert len(cid)==64
                owned[label]=cid
                return cid
            pg_args=["--tmpfs","/var/lib/postgresql/data:rw,nosuid,nodev,size=256m",
                "-e","POSTGRES_USER=folio","-e","POSTGRES_DB="+DB,
                "-e","POSTGRES_PASSWORD="+APP_PASSWORD]
            db=start("db",network,[*pg_args,"--mount",f"type=bind,src={server},dst=/fixture,readonly",
                "--entrypoint","sh","postgres:17-alpine","-ec",
                'mkdir -m 700 /tmp/f3c2-server; cp /fixture/* /tmp/f3c2-server/; '
                'chown -R postgres:postgres /tmp/f3c2-server; chmod 600 /tmp/f3c2-server/server.key; '
                'exec docker-entrypoint.sh postgres -c listen_addresses="*" '
                '-c hba_file=/tmp/f3c2-server/pg_hba.conf '
                '-c ssl_cert_file=/tmp/f3c2-server/server.crt '
                '-c ssl_key_file=/tmp/f3c2-server/server.key '
                '-c ssl_min_protocol_version=TLSv1.2 -c password_encryption=scram-sha-256'])
            peer=start("writer",network,["--mount",f"type=bind,src={client},dst=/fixture,readonly",
                       "--entrypoint","sh","postgres:17-alpine","-ec","exec sleep 600"])
            pins={c:net.endpoint(c,network,nid) for c in (db,peer)}
            address,source=pins[db][2],pins[peer][2]
            assert address!=source
            wait_ready(db)
            # Re-pin before any host-side application connection.
            assert all(net.endpoint(c,network,nid)==pins[c] for c in pins)
            migrate(db)
            sql(db,acl.SEED)
            baseline= q(db,acl.SNAPSHOT)
            baseline_hash=net.cfg_hash(db)
            ssl_setting=q(db,"SELECT setting||'|'||source FROM pg_settings WHERE name='ssl';")
            started=q(db,"SELECT pg_postmaster_start_time();")
            assert q(db,"SHOW ssl;")=="off" and q(db,acl.ABSENT)=="t"
            assert baseline_hash==hashlib.sha256(BASE_HBA.encode()).hexdigest()

            with actual_backend(address,db) as (check,md06_replay):
                original=check(fresh_ssl=False)
                data=q(db,acl.DATA)
                # Cross-layer failure after ACL + TLS/HBA applied but before
                # any credential. Run the same explicit inverse, then verify.
                sql(db,transaction(INSTALL))
                activate_transport(db,source)
                try:
                    raise InjectedFailure("F3C3_BEFORE_CREDENTIAL")
                except InjectedFailure:
                    restore_transport_and_acl(db,baseline_hash,ssl_setting)
                assert q(db,acl.SNAPSHOT)==baseline and q(db,acl.DATA)==data
                assert check(fresh_ssl=False)==original
                print("FOLIOSENTRY_MD08C5F3C3_PRE_CREDENTIAL_FAULT_RECOVERY_PASS",flush=True)

                sql(db,transaction(INSTALL))
                activate_transport(db,source)
                assert check()==original
                assert check(fresh_ssl=True)==original
                md06_replay()
                def check_active():
                    assert check()==original
                writer_session(db,peer,address,source,check_active)
                assert check()==original and q(db,acl.DATA)==data
                # One representative existing trigger denial, not the full
                # previously passed C1 trigger matrix.
                acl.denied(db,"DELETE FROM public.price_bar_conflict_resolution;","PRICE_CONFLICT_APPEND_ONLY")
                restore_transport_and_acl(db,baseline_hash,ssl_setting)
                assert check()==original and check(fresh_ssl=False)==original
                assert q(db,acl.DATA)==data and q(db,acl.SNAPSHOT)==baseline
                assert q(db,"SELECT pg_postmaster_start_time();")==started
                assert all(net.endpoint(c,network,nid)==pins[c] for c in pins)
                print("FOLIOSENTRY_MD08C5F3C3_BACKEND_MD06_AND_INVERSE_PASS",flush=True)

            assert q(db,"SELECT count(*) FROM public.auth_session;")=="0"
            restored=start("restore","none",[*pg_args,"postgres:17-alpine"])
            assert net.out(["docker","inspect","--format","{{.HostConfig.NetworkMode}}|{{len .HostConfig.PortBindings}}",restored])=="none|0"
            wait_ready(restored)
            synthetic_restore(db,restored)
        finally:
            # Exact owned IDs/labels only, never global prune. Temporary certs
            # removed by TemporaryDirectory; archive bytes never written.
            for label,cid in reversed(tuple(owned.items())):
                p=net.run(["docker","inspect","--format",'{{.Id}}|{{index .Config.Labels "foliosentry.fixture"}}',label],check=False)
                if p.returncode==0:
                    found,tag=p.stdout.strip().split("|")
                    assert tag==name and (cid is None or cid==found)
                    net.run(["docker","rm","-f","-v",found],timeout=20)
                assert net.run(["docker","inspect",label],check=False).returncode!=0
            p=net.run(["docker","network","inspect","--format",'{{.Id}}|{{index .Labels "foliosentry.fixture"}}|{{len .Containers}}',network],check=False)
            if p.returncode==0:
                found,tag,count=p.stdout.strip().split("|")
                assert tag==name and (nid is None or nid==found) and count=="0"
                net.run(["docker","network","rm",found],timeout=20)
            assert net.run(["docker","network","inspect",network],check=False).returncode!=0
    print("FOLIOSENTRY_MD08C5F3C3_ISOLATED_INTEGRATED_RECOVERY_PASS",flush=True)


if __name__=="__main__":
    main()
