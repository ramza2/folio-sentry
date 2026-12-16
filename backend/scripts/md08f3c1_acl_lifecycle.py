"""F3C1 disposable CI SQL lifecycle candidate. No connection or runtime hook.

Only the test harness executes these statements, in a separately owned PG17
container. Production installation and rollback are NOT authorized by this.
"""
from app.md08_c5f2c2_restricted_db import CANDIDATE_SQL

DB = "folio_md08_f3c1_ci"
REVISION = "20261210_conflict01"
WRITER = "folio_md08_writer"
DEFINER = "folio_md08_definer"
GUARDS = (
    "public.folio_md04c4_block_reference_mutation()",
    "public.folio_md06_block_conflict_mutation()",
)

# Fixed identity and route, no arbitrary SQL target, no production DB name.
IDENTITY = """
DO $guard$
BEGIN
    IF current_database() <> 'folio_md08_f3c1_ci' OR current_user <> 'folio'
       OR session_user <> 'folio' OR inet_client_addr() IS NOT NULL
       OR current_setting('server_version_num')::int / 10000 <> 17
       OR (SELECT count(*) FROM public.alembic_version) <> 1
       OR NOT EXISTS (SELECT 1 FROM public.alembic_version
                       WHERE version_num='20261210_conflict01') THEN
        RAISE EXCEPTION 'F3C1_FIXTURE_IDENTITY_DENIED';
    END IF;
END
$guard$
"""

PREFLIGHT = """
DO $guard$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname IN
               ('folio_md08_writer','folio_md08_definer'))
       OR EXISTS (SELECT 1 FROM pg_namespace WHERE nspname='md08_restricted')
       OR EXISTS (SELECT 1 FROM pg_default_acl) THEN
        RAISE EXCEPTION 'F3C1_BASELINE_DRIFT';
    END IF;
    -- Match the material F3B3 ACL baseline; do not tighten broad PUBLIC
    -- permissions merely to make the writer checks succeed.
    IF (SELECT array_agg(a.privilege_type ORDER BY a.privilege_type)
        FROM pg_database d
        CROSS JOIN LATERAL aclexplode(coalesce(d.datacl,acldefault('d',d.datdba))) a
        WHERE d.datname=current_database() AND a.grantee=0)
        IS DISTINCT FROM ARRAY['CONNECT','TEMPORARY']::text[]
       OR (SELECT array_agg(a.privilege_type ORDER BY a.privilege_type)
        FROM pg_namespace n
        CROSS JOIN LATERAL aclexplode(coalesce(n.nspacl,acldefault('n',n.nspowner))) a
        WHERE n.nspname='public' AND a.grantee=0)
        IS DISTINCT FROM ARRAY['USAGE']::text[]
       OR EXISTS (SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
          CROSS JOIN LATERAL aclexplode(coalesce(c.relacl,acldefault(
            CASE WHEN c.relkind='S' THEN 's' ELSE 'r' END::"char",c.relowner))) a
          WHERE n.nspname='public' AND c.relkind IN ('r','p','v','m','f','S') AND a.grantee=0)
       OR EXISTS (SELECT 1 FROM pg_attribute c JOIN pg_class t ON t.oid=c.attrelid
          JOIN pg_namespace n ON n.oid=t.relnamespace
          CROSS JOIN LATERAL aclexplode(c.attacl) a
          WHERE n.nspname='public' AND c.attnum>0 AND NOT c.attisdropped AND a.grantee=0) THEN
        RAISE EXCEPTION 'F3C1_PUBLIC_ACL_DRIFT';
    END IF;
    -- Exactly the two known invoker trigger routines, with implicit or
    -- equivalent owner/PUBLIC ACL. No other grantee or grant option.
    IF (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
        WHERE n.nspname='public' AND EXISTS (
          SELECT 1 FROM aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
          WHERE a.grantee=0 AND a.privilege_type='EXECUTE')) <> 2
       OR EXISTS (
          SELECT 1 FROM (VALUES
              ('public.folio_md04c4_block_reference_mutation()',1),
              ('public.folio_md06_block_conflict_mutation()',4)
          ) w(signature,expected_triggers)
          LEFT JOIN pg_proc p ON p.oid=to_regprocedure(w.signature)
          WHERE p.oid IS NULL OR p.prosecdef OR p.prorettype<>'trigger'::regtype
             OR p.proowner<>(SELECT oid FROM pg_roles WHERE rolname='folio')
             OR NOT EXISTS (
                 SELECT 1 FROM aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
                 WHERE a.grantee=0 AND a.privilege_type='EXECUTE' AND NOT a.is_grantable)
             OR EXISTS (
                 SELECT 1 FROM aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
                 WHERE a.grantee NOT IN (0,p.proowner)
                    OR (a.grantee=0 AND (a.is_grantable OR a.privilege_type<>'EXECUTE')))
             OR (SELECT count(*) FROM pg_trigger t WHERE t.tgfoid=p.oid
                 AND NOT t.tgisinternal AND t.tgenabled='O')<>w.expected_triggers
       ) THEN
        RAISE EXCEPTION 'F3C1_PUBLIC_ROUTINE_DRIFT';
    END IF;
    -- Preserve the five existing named trigger attachments exactly.
    IF EXISTS (
       SELECT 1 FROM (VALUES
          ('evidence_reference_revision','tr_evidence_reference_append_only',27,
           'public.folio_md04c4_block_reference_mutation()'),
          ('price_bar_conflict','tr_price_bar_conflict_immutable',27,
           'public.folio_md06_block_conflict_mutation()'),
          ('price_bar_conflict','tr_price_bar_conflict_no_truncate',34,
           'public.folio_md06_block_conflict_mutation()'),
          ('price_bar_conflict_resolution','tr_price_bar_conflict_resolution_immutable',27,
           'public.folio_md06_block_conflict_mutation()'),
          ('price_bar_conflict_resolution','tr_price_bar_conflict_resolution_no_truncate',34,
           'public.folio_md06_block_conflict_mutation()')
       ) w(rel,trg,kind,signature)
       WHERE NOT EXISTS (SELECT 1 FROM pg_trigger t
         WHERE t.tgrelid=to_regclass('public.'||w.rel) AND t.tgname=w.trg
           AND t.tgtype=w.kind AND t.tgfoid=to_regprocedure(w.signature)
           AND t.tgenabled='O' AND NOT t.tgisinternal)
    ) THEN RAISE EXCEPTION 'F3C1_PROTECTED_TRIGGER_DRIFT'; END IF;
END
$guard$
"""

INSTALL = (
    IDENTITY, PREFLIGHT,
    "CREATE ROLE folio_md08_writer NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS CONNECTION LIMIT 1",
    "CREATE ROLE folio_md08_definer NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE NOREPLICATION NOBYPASSRLS",
    # Exact signatures only, not ALL ROUTINES. No DB PUBLIC CONNECT/TEMP,
    # schema-wide PUBLIC revoke, role membership or existing folio changes.
    *(f"REVOKE EXECUTE ON FUNCTION {signature} FROM PUBLIC" for signature in GUARDS),
    *CANDIDATE_SQL,
)

REVOKE_GUARD = """
DO $guard$
BEGIN
    IF (SELECT count(*) FROM pg_roles WHERE rolname IN
        ('folio_md08_writer','folio_md08_definer') AND NOT rolcanlogin
        AND NOT rolsuper AND NOT rolinherit AND NOT rolcreatedb
        AND NOT rolcreaterole AND NOT rolreplication AND NOT rolbypassrls) <> 2
       OR EXISTS (SELECT 1 FROM pg_auth_members
          WHERE member IN (SELECT oid FROM pg_roles WHERE rolname IN ('folio_md08_writer','folio_md08_definer'))
             OR roleid IN (SELECT oid FROM pg_roles WHERE rolname IN ('folio_md08_writer','folio_md08_definer')))
       OR EXISTS (SELECT 1 FROM pg_stat_activity
                  WHERE usename IN ('folio_md08_writer','folio_md08_definer'))
       OR EXISTS (SELECT 1 FROM md08_restricted.approved_window)
       OR (SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
           WHERE n.nspname='md08_restricted')<>2
       OR (SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
           WHERE n.nspname='md08_restricted' AND c.relkind='r')<>1 THEN
        RAISE EXCEPTION 'F3C1_REVOKE_PRECONDITION_DENIED';
    END IF;
END
$guard$
"""

# Explicit inverse, RESTRICT only. No DROP OWNED, CASCADE or schema downgrade.
# Restore effective ACLs, not necessarily the original NULL ACL representation.
REMOVE = (
    IDENTITY, REVOKE_GUARD,
    "DROP FUNCTION md08_restricted.write_bar(text,uuid,uuid,date,date,text,uuid,date,numeric,numeric,numeric,numeric,numeric,timestamptz) RESTRICT",
    "DROP FUNCTION md08_restricted.scope_matches(text,uuid,uuid,text,uuid,date,date) RESTRICT",
    "DROP TABLE md08_restricted.approved_window RESTRICT",
    "DROP SCHEMA md08_restricted RESTRICT",
    "REVOKE SELECT (id, market, exchange_mic, normalized_symbol, currency, active) ON public.instrument FROM folio_md08_writer, folio_md08_definer",
    "REVOKE SELECT (instrument_id) ON public.tracked_instrument FROM folio_md08_writer, folio_md08_definer",
    "REVOKE UPDATE (id) ON public.instrument FROM folio_md08_definer",
    "REVOKE SELECT, INSERT ON public.price_bar FROM folio_md08_definer",
    "REVOKE USAGE ON SCHEMA public FROM folio_md08_writer, folio_md08_definer",
    *(f"GRANT EXECUTE ON FUNCTION {signature} TO PUBLIC" for signature in GUARDS),
    "DROP ROLE folio_md08_writer",
    "DROP ROLE folio_md08_definer",
)


def transaction(statements):
    """Compose only fixed fixture statements; caller owns psql fail-fast."""
    return ("BEGIN;\nSET LOCAL lock_timeout='1s';\n"
            "SET LOCAL statement_timeout='5s';\n"
            "SET LOCAL search_path=pg_catalog,pg_temp;\n"
            + ";\n".join(s.strip().rstrip(";") for s in statements)
            + ";\nCOMMIT;\n")
