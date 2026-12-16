"""F3B3 inventory SQL exercised on disposable, network-none PG17 only."""
from __future__ import annotations

import os
from pathlib import Path
import secrets
import subprocess
import time

assert os.environ.get("GITHUB_ACTIONS") == "true"
assert os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
assert os.environ.get("FOLIOSENTRY_MD08F3B3_ISOLATED_INVENTORY_TEST") == "yes"
assert os.environ.get("FOLIOSENTRY_DB_NAME") == "folio_ci"
assert os.environ.get("FOLIOSENTRY_DB_HOST") == "127.0.0.1"
assert os.environ.get("FOLIOSENTRY_DB_PORT") == "5432"
assert os.environ.get("FOLIOSENTRY_DB_USER") == "folio_ci"

ROOT = Path(__file__).resolve().parents[2]
SQL = ROOT / "scripts/md08f3b3-db-inventory.sql"
WRAPPER = ROOT / "scripts/md08f3b3-db-inventory.sh"
MARKER = "FOLIOSENTRY_MD08C5F3B3_SQL_INVENTORY_COMPLETE"
SENTINEL = "F3B3_SYNTHETIC_PRIVATE_SENTINEL"


def call(args, *, input=None, timeout=20, check=True):
    proc = subprocess.run(args, input=input, text=True, capture_output=True,
                          timeout=timeout, check=False)
    if check and proc.returncode != 0:
        raise AssertionError("F3B3_FIXTURE_COMMAND_FAILED:" + args[0])
    return proc


def sql(cid, text, *, user="folio", database="folio", check=True, read_only=False):
    args = ["docker", "exec", "-i", cid, "env", "-i",
            "PATH=/usr/local/bin:/usr/bin:/bin"]
    if read_only:
        args.append("PGOPTIONS=-c default_transaction_read_only=on -c statement_timeout=5000 -c lock_timeout=1000")
    return call(args + ["psql", "-X", "-w", "-q",
                        "--csv", "-P", "footer=off", "-v", "ON_ERROR_STOP=1",
                        "-h", "/var/run/postgresql", "-U", user, "-d", database],
                input=text, timeout=60, check=check)


def main():
    call(["bash", "-n", str(WRAPPER)])
    refused = call(["bash", str(WRAPPER)], check=False)
    assert refused.returncode != 0
    assert "EXPLICIT_CONFIRMATION_REQUIRED" in refused.stderr
    text = SQL.read_text(encoding="utf-8")
    assert text.count("BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;") == 1
    assert text.count("ROLLBACK;") == 1
    name = "folio-md08-f3b3-" + secrets.token_hex(8)
    cid = None
    try:
        cid = call(["docker", "run", "--detach", "--pull", "never",
                    "--name", name, "--network", "none",
                    "--label", "foliosentry.fixture="+name,
                    "--tmpfs", "/var/lib/postgresql/data:rw,nosuid,nodev,size=256m",
                    "-e", "POSTGRES_USER=folio", "-e", "POSTGRES_DB=folio",
                    "-e", "POSTGRES_PASSWORD=ci-only-f3b3-synthetic",
                    "postgres:17-alpine"], timeout=30).stdout.strip()
        assert len(cid) == 64
        assert call(["docker", "inspect", "--format",
                     "{{.HostConfig.NetworkMode}}|{{len .HostConfig.PortBindings}}", cid]
                    ).stdout.strip() == "none|0"
        deadline = time.monotonic()+45
        while True:
            ready = call(["docker", "exec", cid, "sh", "-ec",
                          'test "$(cat /proc/1/comm)" = postgres && pg_isready -U folio -d folio'],
                         check=False, timeout=5)
            if ready.returncode == 0:
                break
            assert time.monotonic() < deadline, "F3B3_FIXTURE_STARTUP_TIMEOUT"
            time.sleep(0.2)

        # Synthetic metadata only. These are not application migrations,
        # operational tables or any copied production rows.
        sql(cid, """
            CREATE TABLE public.alembic_version(version_num text NOT NULL);
            INSERT INTO public.alembic_version VALUES ('20261210_conflict01');
            CREATE TABLE public.auth_owner(private_marker text);
            INSERT INTO public.auth_owner VALUES ('F3B3_SYNTHETIC_PRIVATE_SENTINEL');
            CREATE TABLE public.instrument(id int, hidden text);
            CREATE TABLE public.price_bar(id int);
            CREATE TABLE public.price_bar_conflict(id int);
            CREATE TABLE public.price_bar_conflict_resolution(id int);
            CREATE ROLE folio_md08_writer NOLOGIN NOINHERIT;
            CREATE ROLE folio_md08_definer NOLOGIN NOINHERIT;
            CREATE ROLE f3b3_unrelated_role LOGIN;
            GRANT SELECT (id) ON public.instrument TO folio_md08_writer;
            CREATE FUNCTION public.folio_md06_block_conflict_mutation()
                RETURNS text LANGUAGE sql AS
                $$ SELECT 'F3B3_SYNTHETIC_PRIVATE_SENTINEL'::text $$;
            CREATE FUNCTION public.f3b3_unrelated_routine()
                RETURNS int LANGUAGE sql AS $$ SELECT 1 $$;
        """)
        report = sql(cid, text, read_only=True).stdout
        for expected in (
            MARKER, "identity,folio,folio,",
            "20261210_conflict01,LOCAL_UNIX,on",
            "f3a_delta,candidate_roles,0,2,2",
            "f3a_delta,public_routine_execute,1,2,1",
            "candidate_effective,folio_md08_writer,instrument,f,t,",
            "MD06_CONFLICT_GUARD", "OTHER_REVIEW_REQUIRED",
            "hba_summary", "hba_order", "tls_config",
            "NOT_VERIFIED", "config_pending_restart",
        ):
            assert expected in report, "F3B3_EXPECTED_METADATA_MISSING:" + expected
        for forbidden in (SENTINEL, "f3b3_unrelated_role", "f3b3_unrelated_routine",
                          "ci-only-f3b3-synthetic"):
            assert forbidden not in report, "F3B3_REPORT_DISCLOSED_RAW_CONTENT"

        for user, database in (("f3b3_unrelated_role", "folio"), ("folio", "postgres")):
            rejected = sql(cid, text, user=user, database=database, check=False, read_only=True)
            assert rejected.returncode != 0
            assert "MD08_F3B3_WRONG_DB_ROLE_ROUTE_OR_VERSION" in rejected.stderr
            assert MARKER not in rejected.stdout

        blocked_write = sql(cid, "UPDATE public.auth_owner SET private_marker='changed';",
                            check=False, read_only=True)
        assert blocked_write.returncode != 0
        assert "read-only transaction" in blocked_write.stderr
        assert SENTINEL in sql(cid, "SELECT private_marker FROM public.auth_owner;").stdout

        # A wrong revision cannot generate an inventory-complete marker.
        sql(cid, "UPDATE public.alembic_version SET version_num='wrong_fixture_revision';")
        rejected = sql(cid, text, check=False, read_only=True)
        assert rejected.returncode != 0
        assert "MD08_F3B3_REVISION_DRIFT" in rejected.stderr
        assert MARKER not in rejected.stdout
        # Catalog/data unchanged by inventory itself, except our deliberate
        # synthetic revision change for the denial test.
        assert SENTINEL in sql(cid, "SELECT private_marker FROM public.auth_owner;").stdout
        print("FOLIOSENTRY_MD08C5F3B3_SQL_AND_GUARDS_ISOLATED_PASS", flush=True)
    finally:
        found = call(["docker", "inspect", "--format",
                      '{{.Id}} {{index .Config.Labels "foliosentry.fixture"}}', name],
                     check=False)
        if found.returncode == 0:
            ident, label = found.stdout.strip().split()
            assert label == name and (cid is None or ident == cid)
            call(["docker", "rm", "-f", "-v", ident], timeout=20)
        assert call(["docker", "inspect", name], check=False).returncode != 0
    print("FOLIOSENTRY_MD08C5F3B3_ISOLATED_INVENTORY_PASS", flush=True)


if __name__ == "__main__":
    main()
