"""Pinned F3 restricted statements for folio. No connection on import."""

CANDIDATE_SQL = (
    "CREATE SCHEMA md08_restricted",
    "REVOKE ALL ON SCHEMA md08_restricted FROM PUBLIC",
    "GRANT USAGE ON SCHEMA public TO folio_md08_writer, folio_md08_definer",
    "GRANT USAGE ON SCHEMA md08_restricted TO folio_md08_writer, folio_md08_definer",
    "GRANT CREATE ON SCHEMA md08_restricted TO folio_md08_definer",
    """GRANT SELECT (id, market, exchange_mic, normalized_symbol, currency, active)
       ON public.instrument TO folio_md08_writer, folio_md08_definer""",
    "GRANT SELECT (instrument_id) ON public.tracked_instrument TO folio_md08_writer, folio_md08_definer",
    # PostgreSQL row locking requires UPDATE privilege on at least one column.
    # Only the non-login definer gets this narrow grant, never the collector.
    "GRANT UPDATE (id) ON public.instrument TO folio_md08_definer",
    "GRANT SELECT, INSERT ON public.price_bar TO folio_md08_definer",
    # Owner/admin alone installs or replaces the single authorized window.
    # No grant to writer; definer may only read and lock the scope row.
    """CREATE TABLE md08_restricted.approved_window (
        singleton boolean PRIMARY KEY CHECK (singleton IS TRUE),
        approval_id text NOT NULL CHECK (length(approval_id) BETWEEN 1 AND 128),
        job_id uuid NOT NULL,
        attempt_id uuid NOT NULL,
        instrument_key text NOT NULL CHECK (instrument_key IN ('KR:005930','US:AAPL')),
        instrument_id uuid NOT NULL REFERENCES public.instrument(id),
        target_start date NOT NULL,
        target_end date NOT NULL,
        window_start date NOT NULL,
        window_end date NOT NULL,
        expires_at timestamptz NOT NULL,
        CHECK (isfinite(target_start) AND isfinite(target_end)
            AND isfinite(window_start) AND isfinite(window_end)
            AND isfinite(expires_at)),
        CHECK (target_end - target_start = 364),
        CHECK (window_start >= target_start AND window_end <= target_end
            AND window_end - window_start BETWEEN 0 AND 99
            AND (target_end - window_end) % 100 = 0
            AND window_start = greatest(target_start, window_end - 99))
    )""",
    "REVOKE ALL ON TABLE md08_restricted.approved_window FROM PUBLIC",
    "GRANT SELECT, UPDATE (singleton) ON md08_restricted.approved_window TO folio_md08_definer",
    """
CREATE FUNCTION md08_restricted.write_bar(
    p_approval text, p_job uuid, p_attempt uuid, p_start date, p_end date,
    p_key text, p_instrument uuid, p_day date, p_open numeric, p_high numeric,
    p_low numeric, p_close numeric, p_volume numeric, p_fetched timestamptz
) RETURNS boolean
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = pg_catalog, pg_temp
AS $body$
DECLARE
    locked_id uuid;
    market_zone text;
    inserted_id uuid;
    scope_id boolean;
BEGIN
    IF p_key IS NULL OR p_key NOT IN ('KR:005930', 'US:AAPL') THEN
        RAISE EXCEPTION 'MD08_F2C2_PILOT_DENIED';
    END IF;

    -- The writer cannot read, create, extend or replace this owner-issued
    -- scope. Bind the exact approval/job/attempt/window on every direct call.
    -- Lock it before the instrument; a scope replacement waits for the
    -- enclosing transaction. Matching identifiers are not session authentication.
    SELECT w.singleton INTO scope_id
      FROM md08_restricted.approved_window AS w
     WHERE w.singleton IS TRUE AND w.expires_at > clock_timestamp()
       AND w.approval_id = p_approval AND w.job_id = p_job
       AND w.attempt_id = p_attempt
       AND w.window_start = p_start AND w.window_end = p_end
       AND w.instrument_key = p_key AND w.instrument_id = p_instrument
     FOR SHARE OF w;
    IF scope_id IS DISTINCT FROM true THEN
        RAISE EXCEPTION 'MD08_F2D4_WINDOW_DENIED';
    END IF;

    -- Preserve the instrument row lock until the enclosing transaction ends.
    -- Recheck tracking existence as well as active identity at persistence time.
    SELECT i.id INTO locked_id
      FROM public.instrument AS i
     WHERE i.id = p_instrument AND i.active IS TRUE
       AND ((p_key = 'KR:005930' AND i.market = 'KR' AND i.exchange_mic = 'XKRX'
             AND i.normalized_symbol = '005930' AND i.currency = 'KRW')
         OR (p_key = 'US:AAPL' AND i.market = 'US' AND i.exchange_mic = 'XNAS'
             AND i.normalized_symbol = 'AAPL' AND i.currency = 'USD'))
       AND EXISTS (SELECT 1 FROM public.tracked_instrument AS t WHERE t.instrument_id = i.id)
     FOR UPDATE OF i;
    IF locked_id IS NULL THEN
        RAISE EXCEPTION 'MD08_F2C2_PILOT_DENIED';
    END IF;
    market_zone := CASE p_key WHEN 'KR:005930' THEN 'Asia/Seoul' ELSE 'America/New_York' END;

    -- All classification values are fixed by this function, not caller inputs.
    -- Existing Python policy is also required; SQL repeats essential bounds.
    IF p_day IS NULL OR p_fetched IS NULL OR NOT isfinite(p_day) OR NOT isfinite(p_fetched)
       OR p_fetched > statement_timestamp() + interval '5 seconds'
       OR p_fetched < statement_timestamp() - interval '24 hours'
       OR p_day >= (p_fetched AT TIME ZONE market_zone)::date
       OR p_day >= (statement_timestamp() AT TIME ZONE market_zone)::date
       OR extract(isodow from p_day) NOT BETWEEN 1 AND 5
       OR p_open IS NULL OR p_high IS NULL OR p_low IS NULL OR p_close IS NULL
       OR p_volume IS NULL
       OR NOT (p_open > 0 AND p_open < 10000000000000000
           AND p_high > 0 AND p_high < 10000000000000000
           AND p_low > 0 AND p_low < 10000000000000000
           AND p_close > 0 AND p_close < 10000000000000000
           AND scale(p_open) <= 8 AND scale(p_high) <= 8
           AND scale(p_low) <= 8 AND scale(p_close) <= 8
           AND p_low <= least(p_open, p_close) AND p_high >= greatest(p_open, p_close)
           AND p_low <= p_high
           AND p_volume >= 0 AND p_volume < 10000000000000000000000000000
           AND p_volume = trunc(p_volume)) THEN
        RAISE EXCEPTION 'MD08_F2C2_BAR_DENIED';
    END IF;

    -- Recheck expiry after any lock wait and validation, before insertion.
    IF NOT EXISTS (
        SELECT 1 FROM md08_restricted.approved_window AS w
         WHERE w.singleton IS TRUE AND w.instrument_key = p_key
           AND w.instrument_id = p_instrument
           AND w.approval_id = p_approval AND w.job_id = p_job
           AND w.attempt_id = p_attempt
           AND w.window_start = p_start AND w.window_end = p_end
           AND p_day BETWEEN w.window_start AND w.window_end
           AND w.expires_at > clock_timestamp()
    ) THEN
        RAISE EXCEPTION 'MD08_F2D4_WINDOW_DENIED';
    END IF;
    INSERT INTO public.price_bar (
        id, instrument_id, timeframe, session_date, price_basis,
        open, high, low, close, volume, source, source_observed_at,
        fetched_at, is_final, quality_status
    ) VALUES (
        gen_random_uuid(), locked_id, '1d', p_day, 'RAW',
        p_open, p_high, p_low, p_close, p_volume, 'KIS', NULL,
        p_fetched, false, 'PARTIAL'
    )
    ON CONFLICT ON CONSTRAINT uq_price_bar_identity_session_source
    DO NOTHING RETURNING id INTO inserted_id;
    IF inserted_id IS NOT NULL THEN
        RETURN true;
    END IF;
    IF EXISTS (
        SELECT 1 FROM public.price_bar AS b
         WHERE b.instrument_id = locked_id AND b.timeframe = '1d'
           AND b.session_date = p_day AND b.price_basis = 'RAW' AND b.source = 'KIS'
           AND b.open = p_open AND b.high = p_high AND b.low = p_low
           AND b.close = p_close AND b.volume = p_volume
           AND b.quality_status = 'PARTIAL' AND b.is_final IS FALSE
           AND b.source_observed_at IS NULL
    ) THEN
        RETURN false;
    END IF;
    RAISE EXCEPTION 'PRICE_BAR_CONFLICT_NEEDS_REVIEW';
END;
$body$
""",
    """REVOKE ALL ON FUNCTION md08_restricted.write_bar(
        text, uuid, uuid, date, date, text, uuid, date, numeric, numeric, numeric, numeric, numeric, timestamptz) FROM PUBLIC""",
    """ALTER FUNCTION md08_restricted.write_bar(
        text, uuid, uuid, date, date, text, uuid, date, numeric, numeric, numeric, numeric, numeric, timestamptz)
        OWNER TO folio_md08_definer""",
    """CREATE FUNCTION md08_restricted.scope_matches(
        p_approval text, p_job uuid, p_attempt uuid, p_key text,
        p_instrument uuid, p_start date, p_end date
    ) RETURNS boolean LANGUAGE sql SECURITY DEFINER
    SET search_path = pg_catalog, pg_temp
    AS $body$
        SELECT EXISTS (
            SELECT 1 FROM md08_restricted.approved_window w
            WHERE w.singleton IS TRUE AND w.approval_id = p_approval
              AND w.job_id = p_job AND w.attempt_id = p_attempt
              AND w.instrument_key = p_key AND w.instrument_id = p_instrument
              AND w.window_start = p_start AND w.window_end = p_end
              AND w.expires_at > clock_timestamp()
            FOR SHARE OF w
        )
    $body$""",
    """ALTER FUNCTION md08_restricted.scope_matches(text,uuid,uuid,text,uuid,date,date)
        OWNER TO folio_md08_definer""",
    """REVOKE ALL ON FUNCTION md08_restricted.scope_matches(text,uuid,uuid,text,uuid,date,date)
        FROM PUBLIC""",
    """GRANT EXECUTE ON FUNCTION md08_restricted.scope_matches(text,uuid,uuid,text,uuid,date,date)
        TO folio_md08_writer""",
    "REVOKE CREATE ON SCHEMA md08_restricted FROM folio_md08_definer",
    """GRANT EXECUTE ON FUNCTION md08_restricted.write_bar(
        text, uuid, uuid, date, date, text, uuid, date, numeric, numeric, numeric, numeric, numeric, timestamptz)
        TO folio_md08_writer""",
)

GUARDS = (
    "public.folio_md04c4_block_reference_mutation()",
    "public.folio_md06_block_conflict_mutation()",
)

# Fixed identity and route, no arbitrary SQL target.
IDENTITY = """
DO $guard$
BEGIN
    IF current_database() <> 'folio' OR current_user <> 'folio'
       OR session_user <> 'folio' OR inet_client_addr() IS NOT NULL
       OR current_setting('server_version_num')::int / 10000 <> 17
       OR (SELECT count(*) FROM public.alembic_version) <> 1
       OR NOT EXISTS (SELECT 1 FROM public.alembic_version
                       WHERE version_num='20261210_conflict01') THEN
        RAISE EXCEPTION 'F3C1_OPS_IDENTITY_DENIED';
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
