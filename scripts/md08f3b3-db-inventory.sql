-- F3B3 inventory, operator only. No DDL/DML, grants, reload or application data.
-- Run through the pinned wrapper; CI may use a disposable PG17 named folio.
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SET LOCAL statement_timeout = '5s';
SET LOCAL lock_timeout = '1s';
SET LOCAL search_path = pg_catalog, pg_temp;

DO $guard$
BEGIN
    IF current_database() <> 'folio' OR current_user <> 'folio'
       OR session_user <> 'folio' OR inet_client_addr() IS NOT NULL
       OR current_setting('transaction_read_only') <> 'on'
       OR current_setting('server_version_num')::int / 10000 <> 17 THEN
        RAISE EXCEPTION 'MD08_F3B3_WRONG_DB_ROLE_ROUTE_OR_VERSION';
    END IF;
    IF (SELECT count(*) FROM public.alembic_version) <> 1 OR
       NOT EXISTS (SELECT 1 FROM public.alembic_version
                   WHERE version_num = '20261210_conflict01') THEN
        RAISE EXCEPTION 'MD08_F3B3_REVISION_DRIFT';
    END IF;
    -- No privilege elevation; folio is the existing bootstrap/backup role.
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname=current_user AND rolsuper) THEN
        RAISE EXCEPTION 'MD08_F3B3_HBA_INSPECTION_NOT_AUTHORIZED';
    END IF;
END
$guard$;

SELECT 'identity' AS section, current_database() AS db, current_user AS role,
       current_setting('server_version_num') AS pg_version,
       '20261210_conflict01' AS revision, 'LOCAL_UNIX' AS route,
       current_setting('transaction_read_only') AS read_only;

-- Only allowlisted roles; no role passwords, verifier or validity values.
SELECT 'roles' AS section, w.name, r.oid IS NOT NULL AS present,
       r.rolcanlogin, r.rolsuper, r.rolinherit, r.rolcreatedb,
       r.rolcreaterole, r.rolreplication, r.rolbypassrls, r.rolconnlimit,
       (SELECT count(*) FROM pg_auth_members m WHERE m.member=r.oid) AS memberships,
       (SELECT count(*) FROM pg_auth_members m WHERE m.roleid=r.oid) AS members
FROM (VALUES ('folio'), ('folio_md08_writer'), ('folio_md08_definer')) w(name)
LEFT JOIN pg_roles r ON r.rolname=w.name ORDER BY w.name;

-- Delta compared with the December 8 F3A inventory (historic, not a gate).
WITH db_acl AS (
    SELECT d.datname, d.datallowconn, a.privilege_type
    FROM pg_database d
    CROSS JOIN LATERAL aclexplode(coalesce(d.datacl, acldefault('d',d.datdba))) a
    WHERE a.grantee=0
), schema_acl AS (
    SELECT n.nspname,a.privilege_type
    FROM pg_namespace n
    CROSS JOIN LATERAL aclexplode(coalesce(n.nspacl,acldefault('n',n.nspowner))) a
    WHERE a.grantee=0 AND n.nspname IN ('public','md08_restricted')
), relation_acl AS (
    SELECT a.privilege_type
    FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
    CROSS JOIN LATERAL aclexplode(coalesce(c.relacl,acldefault('r',c.relowner))) a
    WHERE a.grantee=0 AND n.nspname IN ('public','md08_restricted')
      AND c.relkind IN ('r','p','v','m','f')
), col_acl AS (
    SELECT a.privilege_type
    FROM pg_attribute c JOIN pg_class t ON t.oid=c.attrelid
    JOIN pg_namespace n ON n.oid=t.relnamespace
    CROSS JOIN LATERAL aclexplode(c.attacl) a
    WHERE a.grantee=0 AND n.nspname IN ('public','md08_restricted')
      AND c.attnum>0 AND NOT c.attisdropped
), routine_acl AS (
    SELECT p.prosecdef FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
    CROSS JOIN LATERAL aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
    WHERE a.grantee=0 AND a.privilege_type='EXECUTE'
      AND n.nspname IN ('public','md08_restricted')
), facts AS (
    SELECT 'db_public_connect' AS metric, 1::bigint AS prior,
           (SELECT count(*) FROM db_acl WHERE datname='folio' AND privilege_type='CONNECT') AS now
    UNION ALL SELECT 'db_public_temp',1,(SELECT count(*) FROM db_acl WHERE datname='folio' AND privilege_type='TEMPORARY')
    UNION ALL SELECT 'db_public_create',0,(SELECT count(*) FROM db_acl WHERE datname='folio' AND privilege_type='CREATE')
    UNION ALL SELECT 'other_db_public_connect',2,(SELECT count(*) FROM db_acl WHERE datname<>'folio' AND datallowconn AND privilege_type='CONNECT')
    UNION ALL SELECT 'public_schema_usage',1,(SELECT count(*) FROM schema_acl WHERE nspname='public' AND privilege_type='USAGE')
    UNION ALL SELECT 'public_relation_select',0,(SELECT count(*) FROM relation_acl WHERE privilege_type='SELECT')
    UNION ALL SELECT 'public_relation_write',0,(SELECT count(*) FROM relation_acl WHERE privilege_type IN ('INSERT','UPDATE','DELETE','TRUNCATE'))
    UNION ALL SELECT 'public_column_grants',0,(SELECT count(*) FROM col_acl)
    UNION ALL SELECT 'public_routine_execute',1,(SELECT count(*) FROM routine_acl)
    UNION ALL SELECT 'public_security_definer_execute',0,(SELECT count(*) FROM routine_acl WHERE prosecdef)
    UNION ALL SELECT 'explicit_default_acl',0,(SELECT count(*) FROM pg_default_acl)
    UNION ALL SELECT 'restricted_schema',0,(SELECT count(*) FROM pg_namespace WHERE nspname='md08_restricted')
    UNION ALL SELECT 'candidate_roles',0,(SELECT count(*) FROM pg_roles WHERE rolname IN ('folio_md08_writer','folio_md08_definer'))
)
SELECT 'f3a_delta' AS section, metric, prior, now, now-prior AS delta
FROM facts ORDER BY metric;

SELECT 'ownership' AS section, 'database' AS object,
       d.datdba=(SELECT oid FROM pg_roles WHERE rolname='folio') AS folio_owner
FROM pg_database d WHERE d.datname='folio'
UNION ALL
SELECT 'ownership','schema:'||n.nspname,n.nspowner=(SELECT oid FROM pg_roles WHERE rolname='folio')
FROM pg_namespace n WHERE n.nspname IN ('public','md08_restricted');

-- Catalog only: never SELECT application rows or dump routine bodies.
SELECT 'protected_objects' AS section, w.name,
       c.oid IS NOT NULL AS present,
       c.relowner=(SELECT oid FROM pg_roles WHERE rolname='folio') AS folio_owner,
       c.relrowsecurity, c.relforcerowsecurity,
       (SELECT count(*) FROM pg_trigger t WHERE t.tgrelid=c.oid AND NOT t.tgisinternal AND t.tgenabled<>'D') AS enabled_user_triggers
FROM (VALUES ('auth_owner'),('auth_session'),('instrument'),('tracked_instrument'),
    ('price_bar'),('price_quality_evidence'),('evidence_reference_revision'),
    ('price_bar_conflict'),('price_bar_conflict_resolution')) w(name)
LEFT JOIN pg_class c ON c.oid=to_regclass('public.'||w.name)
ORDER BY w.name;

-- If candidates unexpectedly exist, report effective permissions, never change them.
SELECT 'candidate_effective' AS section, r.rolname, w.name,
       has_table_privilege(r.oid,c.oid,'SELECT') AS table_select,
       has_any_column_privilege(r.oid,c.oid,'SELECT') AS any_column_select,
       has_table_privilege(r.oid,c.oid,'INSERT') AS table_insert,
       has_any_column_privilege(r.oid,c.oid,'INSERT') AS any_column_insert,
       has_table_privilege(r.oid,c.oid,'UPDATE') AS table_update,
       has_any_column_privilege(r.oid,c.oid,'UPDATE') AS any_column_update,
       has_table_privilege(r.oid,c.oid,'DELETE,TRUNCATE') AS delete_or_truncate
FROM pg_roles r CROSS JOIN (VALUES ('auth_owner'),('auth_session'),('tracked_instrument'),
    ('instrument'),('price_bar'),('price_quality_evidence'),('evidence_reference_revision'),
    ('price_bar_conflict'),('price_bar_conflict_resolution')) w(name)
JOIN pg_class c ON c.oid=to_regclass('public.'||w.name)
WHERE r.rolname IN ('folio_md08_writer','folio_md08_definer')
ORDER BY r.rolname,w.name;

SELECT 'candidate_db_schema' AS section, r.rolname,
       has_database_privilege(r.oid,current_database(),'CONNECT') AS db_connect,
       has_database_privilege(r.oid,current_database(),'TEMPORARY') AS db_temp,
       has_database_privilege(r.oid,current_database(),'CREATE') AS db_create,
       has_schema_privilege(r.oid,'public','CREATE') AS public_create,
       has_schema_privilege(r.oid,'public','USAGE') AS public_usage,
       (SELECT count(*) FROM pg_database d WHERE d.datname<>'folio' AND d.datallowconn
        AND has_database_privilege(r.oid,d.oid,'CONNECT')) AS other_db_connect
FROM pg_roles r WHERE r.rolname IN ('folio_md08_writer','folio_md08_definer')
ORDER BY r.rolname;

-- Routine classification: only known MD06 routine name, otherwise opaque OID.
-- pg_depend is catalog dependency evidence, not proof of application usage.
SELECT 'public_routine' AS section, p.oid,
       CASE WHEN p.proname='folio_md06_block_conflict_mutation' AND n.nspname='public'
            THEN 'MD06_CONFLICT_GUARD' ELSE 'OTHER_REVIEW_REQUIRED' END AS kind,
       p.prosecdef, p.prokind, l.lanname AS language,
       p.proowner=(SELECT oid FROM pg_roles WHERE rolname='folio') AS folio_owner,
       (SELECT count(*) FROM pg_depend d WHERE d.refclassid='pg_proc'::regclass AND d.refobjid=p.oid) AS incoming_dependencies,
       (SELECT count(*) FROM pg_trigger t WHERE t.tgfoid=p.oid AND NOT t.tgisinternal) AS trigger_dependencies
FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace JOIN pg_language l ON l.oid=p.prolang
WHERE n.nspname IN ('public','md08_restricted') AND EXISTS (
    SELECT 1 FROM aclexplode(coalesce(p.proacl,acldefault('f',p.proowner))) a
    WHERE a.grantee=0 AND a.privilege_type='EXECUTE')
ORDER BY p.oid;

-- HBA view reads the current files, not a proof of currently loaded rules.
-- Never output raw options, errors, database/user lists or file contents.
SELECT 'hba_summary' AS section, count(*) AS entries,
       count(*) FILTER (WHERE error IS NOT NULL) AS parse_errors,
       count(DISTINCT file_name) AS source_files,
       current_setting('hba_file')=current_setting('data_directory')||'/pg_hba.conf' AS default_data_path,
       CASE WHEN current_setting('hba_file')='/var/lib/postgresql/data/pg_hba.conf'
            THEN '/var/lib/postgresql/data/pg_hba.conf' ELSE 'CUSTOM_REVIEW_LOCALLY' END AS hba_path
FROM pg_hba_file_rules;

SELECT 'hba_order' AS section, rule_number, line_number,
       dense_rank() OVER (ORDER BY file_name) AS source_file_id,
       type,
       CASE WHEN database=ARRAY['all'] THEN 'ALL'
            WHEN database=ARRAY['folio'] THEN 'FOLIO_ONLY'
            WHEN database=ARRAY['replication'] THEN 'REPLICATION_ONLY'
            WHEN database && ARRAY['all','folio','sameuser','samerole','samegroup','replication']
                 THEN 'MIXED_OR_SPECIAL' ELSE 'OTHER_OR_COMPLEX' END AS database_scope,
       CASE WHEN user_name=ARRAY['all'] THEN 'ALL'
            WHEN user_name=ARRAY['folio'] THEN 'FOLIO_ONLY'
            WHEN user_name=ARRAY['folio_md08_writer'] THEN 'WRITER_ONLY'
            WHEN user_name=ARRAY['folio_md08_definer'] THEN 'DEFINER_ONLY'
            WHEN user_name && ARRAY['all','folio','folio_md08_writer','folio_md08_definer']
                 THEN 'MIXED' ELSE 'OTHER_OR_COMPLEX' END AS user_scope,
       CASE WHEN address IS NULL THEN 'LOCAL_OR_UNKNOWN'
            WHEN address IN ('all','samehost','samenet') THEN address
            WHEN address ~ '^[0-9.]+$' OR address ~ '^[0-9a-fA-F:]+$'
                 THEN address ELSE 'HOSTNAME_OR_COMPLEX' END AS address_class,
       CASE WHEN netmask ~ '^[0-9.]+$' OR netmask ~ '^[0-9a-fA-F:]+$'
            THEN netmask ELSE NULL END AS numeric_netmask,
       auth_method, coalesce(cardinality(options),0) AS option_count,
       error IS NOT NULL AS parse_error
FROM pg_hba_file_rules ORDER BY rule_number NULLS LAST, file_name,line_number;

SELECT 'tls_config' AS section, current_setting('ssl') AS ssl,
       current_setting('ssl_min_protocol_version') AS minimum_protocol,
       current_setting('ssl_max_protocol_version') AS maximum_protocol,
       current_setting('password_encryption') AS password_encryption,
       current_setting('ssl_cert_file')<>'' AS cert_path_configured,
       current_setting('ssl_ca_file')<>'' AS ca_path_configured,
       current_setting('ssl_cert_file')='server.crt' AS default_cert_path,
       'NOT_VERIFIED' AS certificate_validity,
       'NOT_VERIFIED' AS loaded_hba_equivalence;

SELECT 'config_pending_restart' AS section, name, pending_restart
FROM pg_settings WHERE name IN ('hba_file','ssl','ssl_cert_file','ssl_ca_file',
    'ssl_min_protocol_version','ssl_max_protocol_version','listen_addresses','port')
ORDER BY name;

-- Point-in-time, scoped session counts; no SQL text, client hostname or user data.
SELECT 'session_routes' AS section,
       CASE WHEN a.usename='folio' THEN 'FOLIO'
            WHEN a.usename='folio_md08_writer' THEN 'WRITER'
            WHEN a.usename='folio_md08_definer' THEN 'DEFINER' ELSE 'OTHER' END AS role_class,
       CASE WHEN a.client_addr IS NULL THEN 'LOCAL_UNIX'
            WHEN family(a.client_addr)=4 THEN 'TCP4' ELSE 'TCP6' END AS route,
       coalesce(s.ssl,false) AS ssl,
       CASE WHEN a.usename IN ('folio','folio_md08_writer','folio_md08_definer')
            THEN host(a.client_addr) ELSE NULL END AS scoped_peer_ip,
       count(*) AS sessions
FROM pg_stat_activity a LEFT JOIN pg_stat_ssl s ON s.pid=a.pid
WHERE a.datname='folio' AND a.backend_type='client backend' AND a.pid<>pg_backend_pid()
GROUP BY 2,3,4,5 ORDER BY 2,3,4,5;

ROLLBACK;
SELECT 'FOLIOSENTRY_MD08C5F3B3_SQL_INVENTORY_COMPLETE' AS marker;
