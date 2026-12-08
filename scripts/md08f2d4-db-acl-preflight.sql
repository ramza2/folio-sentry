-- MD08C5-F2-D4: operator-reviewed read-only ACL inventory.
-- Not executed by application or migrations. Run only in the approved
-- FolioSentry PostgreSQL container, database folio, existing owner role.
-- No credentials, holdings, auth data, price data or unrelated DB names.
BEGIN TRANSACTION READ ONLY;
SET LOCAL statement_timeout = '5000ms';
SET LOCAL lock_timeout = '1000ms';

DO $guard$
BEGIN
    IF current_database() <> 'folio' OR current_user <> 'folio'
       OR session_user <> 'folio' THEN
        RAISE EXCEPTION 'MD08_F2D4_PREFLIGHT_WRONG_DATABASE_OR_USER';
    END IF;
END
$guard$;

SELECT current_database() AS database_name,
       current_user AS inspection_user,
       current_setting('server_version_num') AS server_version_num;

SELECT version_num FROM public.alembic_version ORDER BY version_num;

SELECT wanted.name,
       r.oid IS NOT NULL AS exists,
       r.rolcanlogin, r.rolsuper, r.rolinherit, r.rolcreaterole,
       r.rolcreatedb, r.rolreplication, r.rolbypassrls,
       (SELECT count(*) FROM pg_catalog.pg_auth_members m WHERE m.member=r.oid)
           AS direct_memberships,
       (SELECT count(*) FROM pg_catalog.pg_auth_members m WHERE m.roleid=r.oid)
           AS members
  FROM (VALUES ('folio_md08_writer'), ('folio_md08_definer')) wanted(name)
  LEFT JOIN pg_catalog.pg_roles r ON r.rolname=wanted.name
 ORDER BY wanted.name;

-- PUBLIC privileges are effective for newly created users too. Do not
-- globally revoke these automatically; review other service dependencies.
SELECT count(*) FILTER (WHERE d.datname=current_database() AND a.privilege_type='CONNECT')
           AS current_db_public_connect,
       count(*) FILTER (WHERE d.datname=current_database() AND a.privilege_type='TEMPORARY')
           AS current_db_public_temp,
       count(*) FILTER (WHERE d.datname=current_database() AND a.privilege_type='CREATE')
           AS current_db_public_create,
       count(*) FILTER (WHERE d.datname<>current_database() AND d.datallowconn AND a.privilege_type='CONNECT')
           AS other_connectable_db_public_connect_count
  FROM pg_catalog.pg_database d
 CROSS JOIN LATERAL pg_catalog.aclexplode(
     coalesce(d.datacl, pg_catalog.acldefault('d', d.datdba))) a
 WHERE a.grantee=0;

SELECT n.nspname AS schema_name, a.privilege_type
  FROM pg_catalog.pg_namespace n
 CROSS JOIN LATERAL pg_catalog.aclexplode(
     coalesce(n.nspacl, pg_catalog.acldefault('n', n.nspowner))) a
 WHERE a.grantee=0 AND n.nspname IN ('public','md08_restricted')
 ORDER BY n.nspname,a.privilege_type;

-- Report counts, not relation contents or unrelated names.
SELECT count(*) FILTER (WHERE c.relkind IN ('r','p','v','m','f') AND a.privilege_type='SELECT')
           AS public_relation_select_grants,
       count(*) FILTER (WHERE c.relkind IN ('r','p','v','m','f') AND a.privilege_type IN ('INSERT','UPDATE','DELETE','TRUNCATE'))
           AS public_relation_write_grants
  FROM pg_catalog.pg_class c
  JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
 CROSS JOIN LATERAL pg_catalog.aclexplode(
     coalesce(c.relacl, pg_catalog.acldefault('r', c.relowner))) a
 WHERE n.nspname IN ('public','md08_restricted') AND a.grantee=0
   AND c.relkind IN ('r','p','v','m','f');

SELECT count(*) AS public_column_grants
  FROM pg_catalog.pg_attribute col
  JOIN pg_catalog.pg_class c ON c.oid=col.attrelid
  JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
 CROSS JOIN LATERAL pg_catalog.aclexplode(col.attacl) a
 WHERE n.nspname IN ('public','md08_restricted') AND a.grantee=0
   AND col.attnum>0 AND NOT col.attisdropped;

SELECT count(*) FILTER (WHERE p.prosecdef) AS public_security_definer_execute_count,
       count(*) AS public_user_routine_execute_count
  FROM pg_catalog.pg_proc p
  JOIN pg_catalog.pg_namespace n ON n.oid=p.pronamespace
 CROSS JOIN LATERAL pg_catalog.aclexplode(
     coalesce(p.proacl, pg_catalog.acldefault('f', p.proowner))) a
 WHERE n.nspname IN ('public','md08_restricted')
   AND a.grantee=0 AND a.privilege_type='EXECUTE';

SELECT count(*) AS explicit_default_acl_count
  FROM pg_catalog.pg_default_acl;

SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_namespace WHERE nspname='md08_restricted')
           AS restricted_schema_exists;

ROLLBACK;
