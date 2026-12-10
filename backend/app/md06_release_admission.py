"""MD06 release candidate admission; no admission file is shipped.

A private, read-only bind-mounted, operator-approved manifest is required
in addition to explicit flags and exact production DB identity. This is an
operator change-control boundary, not a security boundary against host root
or the PostgreSQL owner. CI admission remains separate.
"""
import json
import os
from pathlib import Path
import stat

from sqlalchemy import text

PATH = Path("/run/md06-release/admission.json")
CONTRACT = "MD06_R4C3E1"
REVISION = "20261210_conflict01"
COLLECT_FLAG = "FOLIOSENTRY_MD06_CONFLICT_LEDGER_ENABLED"
RESOLVE_FLAG = "FOLIOSENTRY_MD06_CONFLICT_RESOLUTION_ENABLED"
READ_FLAG = "FOLIOSENTRY_MD06_CONFLICT_REVIEW_ENABLED"
KEYS = {"contract", "revision", "collection", "resolution"}
DB_IDENTITY = ("folio", "folio", "folio")
TABLES = ("price_bar_conflict", "price_bar_conflict_resolution")


def _unique_pairs(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("MD06_ADMISSION_INVALID")
        result[key] = value
    return result


def parse_manifest(raw):
    if not isinstance(raw, bytes) or not 1 <= len(raw) <= 1024:
        raise ValueError("MD06_ADMISSION_INVALID")
    value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_pairs)
    if (not isinstance(value, dict) or set(value) != KEYS
            or value["contract"] != CONTRACT or value["revision"] != REVISION
            or type(value["collection"]) is not bool
            or type(value["resolution"]) is not bool):
        raise ValueError("MD06_ADMISSION_INVALID")
    return value


def read_manifest():
    # A regular file on a read-only bind mount, owned by runtime uid, 0400.
    # O_NONBLOCK also prevents opening an unexpected FIFO from hanging.
    uid = os.geteuid()
    if uid == 0:
        raise ValueError("MD06_ADMISSION_INVALID")
    fd = os.open(PATH, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != uid
                or stat.S_IMODE(info.st_mode) != 0o400
                or not 1 <= info.st_size <= 1024
                or not os.fstatvfs(fd).f_flag & os.ST_RDONLY):
            raise ValueError("MD06_ADMISSION_INVALID")
        with os.fdopen(os.dup(fd), "rb") as stream:
            raw = stream.read(1025)
        if len(raw) != info.st_size:
            raise ValueError("MD06_ADMISSION_INVALID")
        return parse_manifest(raw)
    finally:
        os.close(fd)


def configured(scope):
    if scope not in ("collection", "resolution"):
        return False
    if (os.getenv("GITHUB_ACTIONS") == "true"
            or os.getenv("FOLIOSENTRY_MD06_R4C2_ISOLATED_DB_TEST") == "yes"
            or os.getenv("FOLIOSENTRY_MD06_R4C3B_ISOLATED_API_TEST") == "yes"
            or tuple(os.getenv(k) for k in ("FOLIOSENTRY_DB_HOST",
                "FOLIOSENTRY_DB_NAME", "FOLIOSENTRY_DB_USER")) != ("db", "folio", "folio")):
        return False
    if os.getenv(COLLECT_FLAG if scope == "collection" else RESOLVE_FLAG) != "yes":
        return False
    if scope == "resolution":
        # Process-local approval registry: only the PID 1 single-worker API
        # process can serve writes. Supervisor/worker forks fail closed.
        if (os.getpid() != 1 or os.getenv(READ_FLAG) != "yes"
                or os.getenv("FOLIOSENTRY_AUTH_COOKIE_SECURE") != "true"
                or os.getenv("FOLIOSENTRY_ALLOW_HTTP_DEV") != "false"):
            return False
    try:
        return read_manifest()[scope] is True
    except (OSError, ValueError, UnicodeError):
        return False


def require_database(session, scope):
    """Recheck admission and DB/schema guard in every write transaction."""
    if not configured(scope):
        raise ValueError("MD06_RELEASE_ADMISSION_REQUIRED")
    bind = session.get_bind()
    url = getattr(bind, "url", None)
    if url is None:
        url = bind.engine.url
    if (url.get_backend_name(), url.host, url.port, url.database, url.username) != (
            "postgresql", "db", 5432, "folio", "folio"):
        raise ValueError("MD06_RELEASE_DB_IDENTITY")
    if tuple(session.execute(text(
        "SELECT current_database(), current_user, session_user"
    )).one()) != DB_IDENTITY:
        raise ValueError("MD06_RELEASE_DB_IDENTITY")
    require_schema(session)


def require_schema(session):
    if session.execute(text("SELECT version_num FROM alembic_version")).scalars().all() != [REVISION]:
        raise ValueError("MD06_RELEASE_SCHEMA_REQUIRED")
    # Verify visible ledger tables are the public relations and all four
    # append-only triggers are active. No DDL or privilege changes here.
    for table in TABLES:
        if session.execute(text(
            "SELECT to_regclass(:name) = to_regclass(:qualified)"
        ), {"name": table, "qualified": "public." + table}).scalar_one() is not True:
            raise ValueError("MD06_RELEASE_SCHEMA_REQUIRED")
        triggers = session.execute(text("""
            SELECT t.tgname, t.tgtype, t.tgenabled, p.proname, n.nspname
            FROM pg_trigger t JOIN pg_proc p ON p.oid=t.tgfoid
            JOIN pg_namespace n ON n.oid=p.pronamespace
            WHERE t.tgrelid=to_regclass(:qualified) AND NOT t.tgisinternal
            AND t.tgname IN (:immutable,:truncate)
        """), {"qualified": "public." + table,
               "immutable": "tr_" + table + "_immutable",
               "truncate": "tr_" + table + "_no_truncate"}).all()
        expected = {
            ("tr_" + table + "_immutable", 27, "O", "folio_md06_block_conflict_mutation", "public"),
            ("tr_" + table + "_no_truncate", 34, "O", "folio_md06_block_conflict_mutation", "public"),
        }
        if {tuple(row) for row in triggers} != expected:
            raise ValueError("MD06_RELEASE_AUDIT_GUARD")
