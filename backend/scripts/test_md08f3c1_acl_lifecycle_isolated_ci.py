"""F3C1 lifecycle acceptance on a uniquely owned, network-none PG17.

Applies the real migrations offline to an empty disposable cluster. No
production endpoint, credentials, KIS, relay activation or backup.
"""
from __future__ import annotations

import os
import secrets
import subprocess
import sys
import time
from pathlib import Path

if not (
    os.environ.get("GITHUB_ACTIONS") == "true"
    and os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
    and os.environ.get("FOLIOSENTRY_MD08F3C1_ISOLATED_LIFECYCLE_TEST") == "yes"
    and os.environ.get("FOLIOSENTRY_DB_NAME") == "folio_ci"
    and os.environ.get("FOLIOSENTRY_DB_USER") == "folio_ci"
    and os.environ.get("FOLIOSENTRY_DB_HOST") == "127.0.0.1"
    and os.environ.get("FOLIOSENTRY_DB_PORT") == "5432"
    and os.environ.get("FOLIOSENTRY_DB_PASSWORD") == "ci-only-not-a-real-secret"
    and not os.environ.get("FOLIOSENTRY_DB_PASSWORD_FILE")
    and not any(k.startswith("PG") for k in os.environ)
):
    raise SystemExit("F3C1_ISOLATED_CI_GUARD_REQUIRED")

from md08f3c1_acl_lifecycle import DB, REVISION, WRITER, DEFINER, INSTALL, REMOVE, transaction

ROOT = Path(__file__).resolve().parents[1]
SYNTHETIC_PASSWORD = "ci-only-f3c1-synthetic"


def run(args, *, input=None, env=None, timeout=30, check=True):
    p = subprocess.run(args, input=input, env=env, text=True, capture_output=True,
                       timeout=timeout, check=False)
    if check and p.returncode:
        # Only known fixed diagnostic classes, never echo SQL or raw errors.
        known = ("F3C1_FIXTURE_IDENTITY_DENIED", "F3C1_BASELINE_DRIFT",
                 "F3C1_PUBLIC_ROUTINE_DRIFT", "F3C1_PROTECTED_TRIGGER_DRIFT",
                 "F3C1_PUBLIC_ACL_DRIFT",
                 "F3C1_REVOKE_PRECONDITION_DENIED", "permission denied",
                 "division by zero", "syntax error", "does not exist")
        category = next((k for k in known if k in p.stderr), "UNCLASSIFIED")
        raise AssertionError("F3C1_COMMAND_FAILED:" + args[0] + ":" + category)
    return p


def sql(cid, text, *, role="folio", db=DB, check=True, timeout=45):
    return run(["docker", "exec", "-i", cid, "env", "-i",
                "PATH=/usr/local/bin:/usr/bin:/bin",
                "PGOPTIONS=-c statement_timeout=5000 -c lock_timeout=1000",
                "psql", "-X", "-w", "-qAt", "-v", "ON_ERROR_STOP=1",
                "-h", "/var/run/postgresql", "-U", role, "-d", db],
               input=text, check=check, timeout=timeout)


def value(cid, query, **kwargs):
    return sql(cid, query, **kwargs).stdout.strip()


def denied(cid, statement, expected, **kwargs):
    p = sql(cid, statement, check=False, **kwargs)
    assert p.returncode != 0 and expected in p.stderr, "F3C1_EXPECTED_DENIAL_MISSING:" + expected


# Compare effective ACL representation rather than NULL-vs-explicit catalog
# storage. Also compare actual function definitions, ownership and triggers.
SNAPSHOT = """
WITH facts AS (
    SELECT 'database:'||a.grantee||':'||a.grantor||':'||a.privilege_type||':'||a.is_grantable AS item
    FROM pg_database d CROSS JOIN LATERAL aclexplode(coalesce(d.datacl,acldefault('d',d.datdba))) a
    WHERE d.datname=current_database()
    UNION ALL
    SELECT 'schema:'||n.nspname||':'||n.nspowner||':'||a.grantee||':'||a.grantor||':'||a.privilege_type||':'||a.is_grantable
    FROM pg_namespace n CROSS JOIN LATERAL aclexplode(coalesce(n.nspacl,acldefault('n',n.nspowner))) a
    WHERE n.nspname='public'
    UNION ALL
    SELECT 'relation:'||c.relname||':'||c.relowner||':'||a.grantee||':'||a.grantor||':'||a.privilege_type||':'||a.is_grantable
    FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
    CROSS JOIN LATERAL aclexplode(coalesce(c.relacl,acldefault(CASE WHEN c.relkind='S' THEN 's' ELSE 'r' END::"char",c.relowner))) a
    WHERE n.nspname='public' AND c.relkind IN ('r','S','v','m','p','f')
    UNION ALL
    SELECT 'column:'||c.relname||':'||col.attname||':'||a.grantee||':'||a.grantor||':'||a.privilege_type||':'||a.is_grantable
    FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace JOIN pg_attribute col ON col.attrelid=c.oid
    CROSS JOIN LATERAL aclexplode(col.attacl) a
    WHERE n.nspname='public' AND col.attnum>0 AND NOT col.attisdropped
    UNION ALL
    SELECT 'routine:'||p.oid||':'||p.proowner||':'||md5(pg_get_functiondef(p.oid))||':'||a.grantee||':'||a.grantor||':'||a.privilege_type||':'||a.is_grantable
    FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
    CROSS JOIN LATERAL aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
    WHERE n.nspname='public'
    UNION ALL
    SELECT 'trigger:'||t.oid||':'||t.tgenabled::text||':'||md5(pg_get_triggerdef(t.oid))
    FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid JOIN pg_namespace n ON n.oid=c.relnamespace
    WHERE n.nspname='public' AND NOT t.tgisinternal
)
SELECT md5(string_agg(item, E'\\n' ORDER BY item)) FROM facts;
"""
ABSENT = """
SELECT (SELECT count(*) FROM pg_roles WHERE rolname IN ('folio_md08_writer','folio_md08_definer'))=0
   AND NOT EXISTS (SELECT 1 FROM pg_namespace WHERE nspname='md08_restricted');
"""
SEED = """
INSERT INTO public.auth_owner(id,username,password_hash) VALUES (1,'ci-synthetic','ci-synthetic-not-a-hash');
INSERT INTO public.instrument(id,market,exchange_mic,symbol,normalized_symbol,name,currency,asset_type,timezone)
VALUES ('11111111-1111-4111-8111-111111111111','KR','XKRX','005930','005930','Synthetic','KRW','STOCK','Asia/Seoul');
INSERT INTO public.tracked_instrument(id,instrument_id,kind,quantity,average_cost,memo)
SELECT gen_random_uuid(),id,'HOLDING',2,100,'synthetic-private' FROM public.instrument;
INSERT INTO public.price_bar(id,instrument_id,timeframe,session_date,price_basis,open,high,low,close,volume,source,fetched_at)
SELECT gen_random_uuid(),id,'1d','2026-11-19','RAW',100,110,90,105,123,'KIS','2026-11-20T02:00:00Z' FROM public.instrument;
INSERT INTO public.price_quality_evidence(id,price_bar_id,policy_version,reviewed_at,reviewed_rows,evidence_status,provider_finality,basis_attested,correction_attested,corporate_action_attested,is_final,publication_allowed,analysis_allowed,blocker_codes)
SELECT gen_random_uuid(),id,'MD04C3_V1','2026-11-20T02:01:00Z',1,'UNVERIFIED','UNATTESTED',false,false,false,false,false,false,'[]'::json FROM public.price_bar;
INSERT INTO public.evidence_reference_revision(id,quality_evidence_id,revision_no,event_type,source_kind,reference_url,document_version,document_sha256,recorded_at,event_sha256,verification_status,publication_allowed)
SELECT gen_random_uuid(),id,1,'RECORDED','KIS_DOCUMENT','https://fixture.invalid','ci',repeat('a',64),'2026-11-20T02:02:00Z',repeat('b',64),'UNVERIFIED_REFERENCE',false FROM public.price_quality_evidence;
INSERT INTO public.price_bar_conflict(id,price_bar_id,old_fetched_at,incoming_fetched_at,detected_at,old_open,old_high,old_low,old_close,old_volume,incoming_open,incoming_high,incoming_low,incoming_close,incoming_volume)
SELECT gen_random_uuid(),id,fetched_at,'2026-11-20T03:00:00Z','2026-11-20T03:01:00Z',100,110,90,105,123,100,110,90,106,123 FROM public.price_bar;
INSERT INTO public.price_bar_conflict_resolution(conflict_id,approval_id,decision,evidence_sha256,resolved_at)
SELECT id,gen_random_uuid(),'KEEP_EXISTING',repeat('c',64),'2026-11-20T03:02:00Z' FROM public.price_bar_conflict;
"""
DATA = """
SELECT md5(concat_ws('|',
 (SELECT row_to_json(t)::text FROM public.auth_owner t),
 (SELECT row_to_json(t)::text FROM public.instrument t),
 (SELECT row_to_json(t)::text FROM public.tracked_instrument t),
 (SELECT row_to_json(t)::text FROM public.price_bar t),
 (SELECT row_to_json(t)::text FROM public.price_quality_evidence t),
 (SELECT row_to_json(t)::text FROM public.evidence_reference_revision t),
 (SELECT row_to_json(t)::text FROM public.price_bar_conflict t),
 (SELECT row_to_json(t)::text FROM public.price_bar_conflict_resolution t)));
"""


def protection(cid):
    # Existing folio owner/backup path still reads; exercise all five existing
    # trigger attachments against seeded rows. No real backup generated.
    assert value(cid, "SELECT count(*) FROM public.price_bar_conflict_resolution;") == "1"
    denied(cid, "UPDATE public.evidence_reference_revision SET revision_no=revision_no;",
           "EVIDENCE_REFERENCE_APPEND_ONLY")
    denied(cid, "DELETE FROM public.evidence_reference_revision;", "EVIDENCE_REFERENCE_APPEND_ONLY")
    for table in ("price_bar_conflict", "price_bar_conflict_resolution"):
        denied(cid, f"UPDATE public.{table} SET id=id;" if table=="price_bar_conflict"
               else f"UPDATE public.{table} SET conflict_id=conflict_id;", "PRICE_CONFLICT_APPEND_ONLY")
        denied(cid, f"DELETE FROM public.{table};", "PRICE_CONFLICT_APPEND_ONLY")
        # FK from resolution prevents plain TRUNCATE of conflict alone.
        target = "public.price_bar_conflict, public.price_bar_conflict_resolution" if table=="price_bar_conflict" else "public.price_bar_conflict_resolution"
        denied(cid, f"TRUNCATE {target};", "PRICE_CONFLICT_APPEND_ONLY")
    sql(cid, "BEGIN; UPDATE public.price_bar SET close=106; ROLLBACK;")


def installed(cid):
    assert value(cid, """
        SELECT count(*)=2 FROM pg_roles WHERE rolname IN ('folio_md08_writer','folio_md08_definer')
        AND NOT rolcanlogin AND NOT rolsuper AND NOT rolinherit AND NOT rolcreatedb
        AND NOT rolcreaterole AND NOT rolreplication AND NOT rolbypassrls
        AND (rolname<>'folio_md08_writer' OR rolconnlimit=1);
    """) == "t"
    assert value(cid, """
        SELECT count(*)=0 FROM pg_auth_members WHERE member IN
        (SELECT oid FROM pg_roles WHERE rolname IN ('folio_md08_writer','folio_md08_definer'))
        OR roleid IN (SELECT oid FROM pg_roles WHERE rolname IN ('folio_md08_writer','folio_md08_definer'));
    """) == "t"
    assert value(cid, """
        SELECT count(*)=2 FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
        WHERE n.nspname='md08_restricted' AND p.prosecdef
        AND pg_get_userbyid(p.proowner)='folio_md08_definer'
        AND p.proconfig=ARRAY['search_path=pg_catalog, pg_temp']
        AND has_function_privilege('folio_md08_writer',p.oid,'EXECUTE')
        AND NOT EXISTS (SELECT 1 FROM aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
          WHERE a.grantee=0 AND a.privilege_type='EXECUTE');
    """) == "t"
    for role in (WRITER, DEFINER):
        assert value(cid, f"""
            SELECT has_database_privilege('{role}',current_database(),'CONNECT')
               AND has_database_privilege('{role}',current_database(),'TEMP')
               AND NOT has_database_privilege('{role}',current_database(),'CREATE')
               AND NOT has_schema_privilege('{role}','public','CREATE')
               AND NOT has_schema_privilege('{role}','md08_restricted','CREATE')
               AND NOT EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
                   WHERE n.nspname='public' AND has_function_privilege('{role}',p.oid,'EXECUTE'));
        """) == "t"
        for table in ("auth_owner","auth_session","price_bar_conflict","price_bar_conflict_resolution",
                      "price_quality_evidence","evidence_reference_revision"):
            assert value(cid, f"""
                SELECT NOT has_table_privilege('{role}','public.{table}','SELECT,INSERT,UPDATE,DELETE,TRUNCATE,REFERENCES,TRIGGER')
                AND NOT has_any_column_privilege('{role}','public.{table}','SELECT,INSERT,UPDATE,REFERENCES');
            """) == "t"
    assert value(cid, """
        SELECT NOT has_any_column_privilege('folio_md08_writer','public.price_bar','SELECT,INSERT,UPDATE,REFERENCES')
           AND NOT has_table_privilege('folio_md08_writer','public.price_bar','DELETE,TRUNCATE,TRIGGER')
           AND has_table_privilege('folio_md08_definer','public.price_bar','SELECT')
           AND has_table_privilege('folio_md08_definer','public.price_bar','INSERT')
           AND NOT has_table_privilege('folio_md08_definer','public.price_bar','UPDATE,DELETE,TRUNCATE');
    """) == "t"
    assert value(cid, "SELECT count(*) FROM md08_restricted.approved_window;") == "0"


def main():
    name = "folio-md08-f3c1-"+secrets.token_hex(8)
    cid = None
    try:
        cid = run(["docker","run","--detach","--pull","never","--name",name,
                   "--network","none","--label","foliosentry.fixture="+name,
                   "--tmpfs","/var/lib/postgresql/data:rw,nosuid,nodev,size=256m",
                   "-e","POSTGRES_USER=folio","-e","POSTGRES_DB="+DB,
                   "-e","POSTGRES_PASSWORD="+SYNTHETIC_PASSWORD,
                   "postgres:17-alpine"], timeout=30).stdout.strip()
        assert len(cid)==64
        assert run(["docker","inspect","--format","{{.HostConfig.NetworkMode}}|{{len .HostConfig.PortBindings}}",cid]).stdout.strip()=="none|0"
        deadline=time.monotonic()+45
        while True:
            p=run(["docker","exec",cid,"sh","-ec",'test "$(cat /proc/1/comm)" = postgres && pg_isready -U folio -d '+DB],check=False,timeout=5)
            if p.returncode==0:
                break
            assert time.monotonic()<deadline,"F3C1_STARTUP_TIMEOUT"
            time.sleep(.2)

        # Alembic OFFLINE emits actual migrations; no network connection.
        # Clear all inherited application/PG settings for this subprocess.
        env={k:v for k,v in os.environ.items() if not k.startswith(("FOLIOSENTRY_","PG"))}
        env.update(FOLIOSENTRY_DB_HOST="127.0.0.1", FOLIOSENTRY_DB_PORT="5432",
                   FOLIOSENTRY_DB_USER="folio",FOLIOSENTRY_DB_NAME=DB,
                   FOLIOSENTRY_DB_PASSWORD=SYNTHETIC_PASSWORD)
        assert Path.cwd()==ROOT
        migration=run([sys.executable,"-m","alembic","upgrade",REVISION,"--sql"],env=env,timeout=60).stdout
        assert migration.strip()
        sql(cid,migration,timeout=60)
        assert value(cid,"SELECT version_num FROM public.alembic_version;")==REVISION
        sql(cid,SEED)
        baseline=value(cid,SNAPSHOT)
        data=value(cid,DATA)
        assert len(baseline)==32 and len(data)==32 and value(cid,ABSENT)=="t"

        # Unexpected role or routine drift must refuse before any ACL change.
        sql(cid,"CREATE ROLE folio_md08_writer NOLOGIN;")
        denied(cid,transaction(INSTALL),"F3C1_BASELINE_DRIFT")
        sql(cid,"DROP ROLE folio_md08_writer;")
        sql(cid,"CREATE FUNCTION public.f3c1_unexpected() RETURNS int LANGUAGE sql AS $$ SELECT 1 $$;")
        denied(cid,transaction(INSTALL),"F3C1_PUBLIC_ROUTINE_DRIFT")
        sql(cid,"DROP FUNCTION public.f3c1_unexpected();")
        sql(cid,"GRANT SELECT ON public.auth_owner TO PUBLIC;")
        denied(cid,transaction(INSTALL),"F3C1_PUBLIC_ACL_DRIFT")
        sql(cid,"REVOKE SELECT ON public.auth_owner FROM PUBLIC;")
        assert value(cid,SNAPSHOT)==baseline
        sql(cid,"UPDATE public.alembic_version SET version_num='wrong_fixture_revision';")
        denied(cid,transaction(INSTALL),"F3C1_FIXTURE_IDENTITY_DENIED")
        sql(cid,"UPDATE public.alembic_version SET version_num='20261210_conflict01';")
        # Fault after all grants and DDL, before COMMIT, rolls back roles too.
        denied(cid,transaction((*INSTALL,"SELECT 1/0")),"division by zero")
        assert value(cid,ABSENT)=="t" and value(cid,SNAPSHOT)==baseline and value(cid,DATA)==data
        print("FOLIOSENTRY_MD08C5F3C1_ATOMIC_INSTALL_ROLLBACK_PASS",flush=True)

        sql(cid,transaction(INSTALL))
        installed(cid)
        protection(cid)
        denied(cid,transaction(INSTALL),"F3C1_BASELINE_DRIFT")
        denied(cid,"SELECT 1;","is not permitted to log in",role=WRITER)
        denied(cid,"SELECT 1;","is not permitted to log in",role=DEFINER)
        print("FOLIOSENTRY_MD08C5F3C1_INSTALL_AND_EXISTING_TRIGGER_PASS",flush=True)

        # Test-only LOGIN, local socket in network-none cluster. No credential
        # provisioning or HBA/TLS transition; F3C2/F3C3 own those gates.
        sql(cid,"ALTER ROLE folio_md08_writer LOGIN;")
        try:
            assert value(cid,"SELECT count(id) FROM public.instrument;",role=WRITER)=="1"
            denied(cid,"SELECT quantity FROM public.tracked_instrument;","permission denied",role=WRITER)
            denied(cid,"SELECT * FROM public.price_bar_conflict;","permission denied",role=WRITER)
            denied(cid,"CREATE TABLE public.f3c1_forbidden(id int);","permission denied",role=WRITER)
            denied(cid,"SET ROLE folio_md08_definer;","permission denied",role=WRITER)
            denied(cid,"SELECT * FROM md08_restricted.approved_window;","permission denied",role=WRITER)
            # TEMP is intentionally retained. An attacker-controlled shadow
            # table cannot supply an owner-issued scope to qualified routines.
            result=value(cid,"""
                CREATE TEMP TABLE approved_window(singleton boolean);
                INSERT INTO approved_window VALUES(true);
                SELECT md08_restricted.scope_matches('fake',
                  '11111111-1111-4111-8111-111111111111'::uuid,
                  '11111111-1111-4111-8111-111111111111'::uuid,'KR:005930',
                  '11111111-1111-4111-8111-111111111111'::uuid,'2026-11-01','2026-11-19');
            """,role=WRITER)
            assert result=="f"
            denied(cid,"CREATE TEMP TABLE t(id int); CREATE TRIGGER t BEFORE UPDATE ON t FOR EACH ROW EXECUTE FUNCTION public.folio_md06_block_conflict_mutation();","permission denied",role=WRITER)
            denied(cid,"CREATE TEMP TABLE t(id int); CREATE TRIGGER t BEFORE UPDATE ON t FOR EACH ROW EXECUTE FUNCTION public.folio_md04c4_block_reference_mutation();","permission denied",role=WRITER)
            denied(cid,transaction(REMOVE),"F3C1_REVOKE_PRECONDITION_DENIED")
        finally:
            sql(cid,"ALTER ROLE folio_md08_writer NOLOGIN;")
        until=time.monotonic()+2
        while value(cid,"SELECT count(*) FROM pg_stat_activity WHERE usename='folio_md08_writer';")!="0":
            assert time.monotonic()<until,"F3C1_WRITER_SESSION_REMAINS"
            time.sleep(.1)
        print("FOLIOSENTRY_MD08C5F3C1_TEMP_AND_REVOKE_GUARDS_PASS",flush=True)

        # Refuse to remove a nonempty owner-issued scope, even in this fixture.
        sql(cid,"""
            INSERT INTO md08_restricted.approved_window
            (singleton,approval_id,job_id,attempt_id,instrument_key,instrument_id,
             target_start,target_end,window_start,window_end,expires_at)
            VALUES (true,'synthetic-scope',gen_random_uuid(),gen_random_uuid(),
              'KR:005930','11111111-1111-4111-8111-111111111111',
              '2025-11-20','2026-11-19','2026-11-19'::date-99,'2026-11-19',
              clock_timestamp()+interval '1 minute');
        """)
        denied(cid,transaction(REMOVE),"F3C1_REVOKE_PRECONDITION_DENIED")
        sql(cid,"DELETE FROM md08_restricted.approved_window;")
        # Removal is likewise atomic; inject failure after all inverse DDL.
        installed_snapshot=value(cid,SNAPSHOT)
        denied(cid,transaction((*REMOVE,"SELECT 1/0")),"division by zero")
        installed(cid)
        assert value(cid,SNAPSHOT)==installed_snapshot and value(cid,DATA)==data
        sql(cid,transaction(REMOVE))
        assert value(cid,ABSENT)=="t"
        assert value(cid,SNAPSHOT)==baseline and value(cid,DATA)==data
        protection(cid)
        assert value(cid,DATA)==data
        print("FOLIOSENTRY_MD08C5F3C1_EXPLICIT_REVOKE_ROLLBACK_PASS",flush=True)
    finally:
        found=run(["docker","inspect","--format",'{{.Id}} {{index .Config.Labels "foliosentry.fixture"}}',name],check=False)
        if found.returncode==0:
            ident,label=found.stdout.strip().split()
            assert label==name and (cid is None or ident==cid)
            run(["docker","rm","-f","-v",ident],timeout=20)
        assert run(["docker","inspect",name],check=False).returncode!=0
    print("FOLIOSENTRY_MD08C5F3C1_ISOLATED_LIFECYCLE_PASS",flush=True)


if __name__=="__main__":
    main()
