"""F2-D4 restricted worker connection candidate; isolated CI only.

Explicit one physical libpq connection through the fixed local relay. No
production DB settings, password env, pg service file or retry fallback.
"""
from contextlib import contextmanager
import os
from pathlib import Path
import re
import socket
import stat
import time

import psycopg
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL
from sqlalchemy.pool import NullPool

from app.md08_c5f2a_unix_relay import _directory_identity, _peer_uid, RelayError
from app.md08_c5f2c2_restricted_db import WORKER_ROLE
from app.md08_c5f2d3_protocol import require_fixture, require_time
from app.price_repository import PriceBarStorageError

DB_NAME = "folio_md08_c2_ci"
SECRET_NAME = "worker-secret"
SOCKET_NAME = ".s.PGSQL.5432"
PRODUCTION_SECRET_TARGET = "/run/md08-db/worker-secret"


def _secret_identity(info):
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or stat.S_IMODE(info.st_mode) != 0o600 or info.st_nlink != 1
            or not 32 <= info.st_size <= 128):
        raise PriceBarStorageError("MD08_F2D4_SECRET_INVALID")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def read_private_worker_secret(directory: Path) -> str:
    """Read only the fixed filename in a canonical 0700 directory."""
    try:
        directory_id = _directory_identity(directory)
        path = directory / SECRET_NAME
        before = _secret_identity(path.lstat())
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
        with os.fdopen(fd, "rb") as stream:
            if _secret_identity(os.fstat(stream.fileno())) != before:
                raise PriceBarStorageError("MD08_F2D4_SECRET_INVALID")
            value = stream.read(129)
            if (_secret_identity(os.fstat(stream.fileno())) != before
                    or _secret_identity(path.lstat()) != before
                    or _directory_identity(directory) != directory_id):
                raise PriceBarStorageError("MD08_F2D4_SECRET_INVALID")
        if not re.fullmatch(rb"[A-Za-z0-9_-]{32,128}", value):
            raise PriceBarStorageError("MD08_F2D4_SECRET_INVALID")
        return value.decode("ascii")
    except (OSError, RelayError):
        raise PriceBarStorageError("MD08_F2D4_SECRET_INVALID") from None


def _socket_identity(directory: Path):
    try:
        did = _directory_identity(directory)
        path = directory / SOCKET_NAME
        info = path.lstat()
        if (len(os.fsencode(path)) >= 108 or not stat.S_ISSOCK(info.st_mode)
                or info.st_uid != os.geteuid() or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o600):
            raise PriceBarStorageError("MD08_F2D4_DB_SOCKET_INVALID")
        return did, info.st_dev, info.st_ino
    except (OSError, RelayError):
        raise PriceBarStorageError("MD08_F2D4_DB_SOCKET_INVALID") from None


@contextmanager
def open_ci_worker_connection(*, directory: Path, secret_directory: Path, deadline: float):
    """Yield a single bound SQLAlchemy Connection, never an engine fallback.

    CI guards are checked before secret access or socket connection. Reject
    libpq environment overrides. The actual connection uses one fixed Unix
    address, explicit user/DB/password, bounded statement/lock timeouts.
    """
    require_fixture()
    require_time(deadline)
    if any(name.startswith("PG") for name in os.environ):
        raise PriceBarStorageError("MD08_F2D4_LIBPQ_ENV_FORBIDDEN")
    pin = _socket_identity(directory)
    password = read_private_worker_secret(secret_directory)
    attempted = False

    def connect_once():
        nonlocal attempted
        require_fixture()
        require_time(deadline)
        if attempted:
            raise PriceBarStorageError("MD08_F2D4_DB_RECONNECT_FORBIDDEN")
        attempted = True
        raw = None
        try:
            if _socket_identity(directory) != pin:
                raise PriceBarStorageError("MD08_F2D4_DB_SOCKET_INVALID")
            if require_time(deadline) < 2:
                raise PriceBarStorageError("MD08_F2D4_DB_BUDGET_EXHAUSTED")
            raw = psycopg.connect(
                host=str(directory), port=5432, dbname=DB_NAME, user=WORKER_ROLE,
                password=password, connect_timeout=2, sslmode="disable",
                gssencmode="disable", passfile="/dev/null",
                options="-c statement_timeout=5000 -c lock_timeout=1000",
            )
            require_time(deadline)
            with socket.fromfd(raw.pgconn.socket, socket.AF_UNIX, socket.SOCK_STREAM) as peer:
                if (_peer_uid(peer) != os.geteuid()
                        or _socket_identity(directory) != pin):
                    raise PriceBarStorageError("MD08_F2D4_DB_SOCKET_INVALID")
            result, raw = raw, None
            return result
        except (psycopg.Error, OSError, RelayError):
            raise PriceBarStorageError("MD08_F2D4_DB_CONNECT_FAILED") from None
        finally:
            if raw is not None:
                raw.close()

    engine = create_engine(
        URL.create("postgresql+psycopg", username=WORKER_ROLE,
                   host=str(directory), port=5432, database=DB_NAME),
        creator=connect_once, poolclass=NullPool, hide_parameters=True,
    )
    try:
        with engine.connect() as conn:
            with conn.begin():
                row = conn.execute(text("SELECT current_database(), current_user, session_user")).one()
                if tuple(row) != (DB_NAME, WORKER_ROLE, WORKER_ROLE):
                    raise PriceBarStorageError("MD08_F2D4_DB_IDENTITY_INVALID")
            require_time(deadline)
            yield conn
    finally:
        engine.dispose()
