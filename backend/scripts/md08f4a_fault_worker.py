"""Disposable F4A worker: real TLS via loopback-to-Unix bridge, no KIS.

Run only as PID 1 in the dedicated hosted CI network-none container.
Deliberately retain a transaction until the independent supervisor kills it.
"""
from datetime import date
import os
from pathlib import Path
import signal
import socket
import sys
import time
from uuid import UUID

from app.md08_c5f3b2_db_tls import open_ci_tls_worker_connection, require_tls_fixture

INSTRUMENT = "11111111-1111-4111-8111-111111111111"


def main():
    require_tls_fixture()
    if (os.environ.get("RUNNER_ENVIRONMENT") != "github-hosted"
            or os.environ.get("FOLIOSENTRY_MD08F4A_WORKER") != "yes"
            or os.getpid() != 1 or os.geteuid() == 0
            or {name for _, name in socket.if_nameindex()} != {"lo"}
            or Path("/var/run/docker.sock").exists()
            or Path("/run/docker.sock").exists()):
        raise RuntimeError("F4A_WORKER_ISOLATION_REQUIRED")
    if len(sys.argv) != 6:
        raise RuntimeError("F4A_ARGUMENTS")
    deadline = float(sys.argv[1])
    job, attempt = UUID(sys.argv[2]), UUID(sys.argv[3])
    start, day = date.fromisoformat(sys.argv[4]), date.fromisoformat(sys.argv[5])
    if not 2 < deadline-time.monotonic() <= 45 or (day-start).days != 99:
        raise RuntimeError("F4A_DEADLINE_OR_SCOPE")
    # A stuck workload intentionally ignores TERM in the deadline scenario.
    # This is a fault fixture, NOT a production worker behavior.
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    with open_ci_tls_worker_connection(directory=Path("/run/md08-relays"),
            secret_directory=Path("/run/md08-db"), deadline=deadline) as conn:
        pid = conn.execute("SELECT pg_backend_pid()").fetchone()[0]
        row = conn.execute("""
            SELECT md08_restricted.write_bar(
                'f4a-fixture',%s::uuid,%s::uuid,%s::date,%s::date,
                'KR:005930',%s::uuid,%s::date,100,110,90,105,123,clock_timestamp())
        """, (job,attempt,start,day,INSTRUMENT,day)).fetchone()
        if row != (True,):
            raise RuntimeError("F4A_INSERT_NOT_PENDING")
        # No commit, never print credential, SQL or row values.
        print(f"F4A_PENDING_WRITE={pid}|{time.monotonic():.6f}", flush=True)
        while True:
            time.sleep(.5)
            if conn.execute("SELECT 1").fetchone() != (1,):
                raise RuntimeError("F4A_HEARTBEAT_FAILED")


if __name__ == "__main__":
    try:
        main()
    except Exception:
        print("F4A_WORKER_FAILED", flush=True)
        raise SystemExit(1) from None
