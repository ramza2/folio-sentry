"""F3B2 disposable PG17 TLS/HBA acceptance. Hosted CI only.

Uses a fresh Docker container with a random loopback port, ephemeral CA and
credentials. Never modifies the existing CI PostgreSQL service or production.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
import secrets
import socket
import subprocess
import tempfile
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import psycopg

from app import md08_c5f2c1_db_relay as relay
from app import md08_c5f3b2_db_tls as tls
from app.md08_c5f2a_unix_relay import RelayLimits
from app.md08_c5f2c2_restricted_db import WORKER_ROLE
from app.md08_c5f2d4_worker_db import DB_NAME
from app.price_repository import PriceBarStorageError
from md08f3b2_terminal_evidence import (
    ACCEPTED_CI_TERMINATIONS, CLEAN_EOF, VERIFIED_TERMINAL_RESET,
    classify_terminal,
)

# Run before any Docker command, file creation or database connection.
tls.require_tls_fixture()
assert os.environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
assert os.environ.get("FOLIOSENTRY_DB_HOST") == "127.0.0.1"
assert os.environ.get("FOLIOSENTRY_DB_NAME") == "folio_ci"
assert os.environ.get("FOLIOSENTRY_DB_PORT") == "5432"
assert os.environ.get("FOLIOSENTRY_DB_USER") == "folio_ci"

HBA = """# Dedicated disposable CI fixture only.
local all postgres trust
local all all reject
local replication all reject
hostssl folio_md08_c2_ci folio_md08_writer 127.0.0.1/32 scram-sha-256
host all all 0.0.0.0/0 reject
host all all ::/0 reject
host replication all 0.0.0.0/0 reject
host replication all ::/0 reject
"""


def run(args, *, input=None, env=None, timeout=30):
    result = subprocess.run(args, input=input, env=env, text=True,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            timeout=timeout, check=False)
    if result.returncode != 0:
        # Never echo arguments, generated credentials or raw server logs.
        raise RuntimeError("MD08_F3B2_FIXTURE_COMMAND_FAILED:" + args[0])
    return result.stdout.strip()


def openssl(*args):
    run(["openssl", *map(str, args)], timeout=20)


def certificates(root):
    server = root / "server"
    client = root / "client"
    server.mkdir(mode=0o700)
    client.mkdir(mode=0o700)
    ca = client / tls.CA_NAME
    ca_key = root / "ca.key"
    openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
            "-subj", "/CN=F3B2 isolated CA", "-addext", "basicConstraints=critical,CA:TRUE",
            "-keyout", ca_key, "-out", ca)
    key = server / "server.key"
    csr = root / "server.csr"
    openssl("req", "-newkey", "rsa:2048", "-nodes",
            "-subj", "/CN="+tls.TLS_HOST, "-keyout", key, "-out", csr)
    ext = root / "server.ext"
    ext.write_text("subjectAltName=DNS:"+tls.TLS_HOST+"\nextendedKeyUsage=serverAuth\n")
    openssl("x509", "-req", "-in", csr, "-CA", ca, "-CAkey", ca_key,
            "-CAcreateserial", "-days", "1", "-extfile", ext,
            "-out", server / "server.crt")
    wrong = root / "wrong.crt"
    openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
            "-subj", "/CN=F3B2 wrong CA", "-keyout", root / "wrong.key", "-out", wrong)
    ca.chmod(0o600)
    key.chmod(0o600)
    wrong.chmod(0o600)
    (server / "pg_hba.conf").write_text(HBA)
    return server, client, wrong


def free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    assert port != 5432
    return port


def psql(cid, port, command):
    result = subprocess.run(
        ["docker", "exec", "-i", cid, "psql", "-X", "-w", "-qAt",
         "-v", "ON_ERROR_STOP=1", "-h", "/var/run/postgresql",
         "-p", str(port), "-U", "postgres", "-d", DB_NAME],
        input=command, capture_output=True, text=True, timeout=30, check=False)
    if result.returncode:
        # A bounded fixed-code diagnosis, not raw stderr or SQL.
        diagnostic = result.stderr.lower()
        categories = (
            ("NOT_READY", ("database system is starting up", "database system is shutting down",
                           "not yet accepting connections")),
            ("SOCKET", ("no such file or directory", "connection refused")),
            ("AUTH", ("authentication failed", "pg_hba.conf rejects", "no pg_hba.conf entry")),
            ("DB_ROLE", ("does not exist", "not permitted to log in")),
            ("CONTAINER", ("is not running", "no such container", "oci runtime exec failed")),
        )
        kind = next((key for key, phrases in categories
                     if any(phrase in diagnostic for phrase in phrases)), "UNCLASSIFIED")
        print("MD08_F3B2_PSQL_FAILURE_CLASS=" + kind, flush=True)
        raise RuntimeError("MD08_F3B2_FIXTURE_COMMAND_FAILED:docker")
    return result.stdout.strip()


def direct_params(port, ca, password):
    return dict(host=tls.TLS_HOST, hostaddr="127.0.0.1", port=port,
                dbname=DB_NAME, user=WORKER_ROLE, password=password,
                sslmode="verify-full", sslrootcert=str(ca),
                channel_binding="require", gssencmode="disable",
                sslnegotiation="postgres", connect_timeout=2, passfile="/dev/null")


def denied(params, expected):
    try:
        with psycopg.connect(**params):
            raise AssertionError("forbidden direct connection accepted")
    except psycopg.OperationalError as exc:
        assert expected.lower() in str(exc).lower(), "unexpected rejection class"


def worker_roundtrip(root, client, port, *, source="127.0.0.1", allowed=True):
    # Existing fixed relay byte pump and peer check. Only test substitutions
    # are the synthetic pin/dial and the live gate in this disposable fixture.
    directory = Path(tempfile.mkdtemp(prefix="r-", dir=root))
    deadline = time.monotonic()+18
    pin = relay.DbEndpointPin(container_id="a"*64, image_id="sha256:"+"b"*64,
                              network_id="c"*64, endpoint_id="d"*64,
                              ipv4="172.24.0.5", prefix_len=16)
    obj = relay.PostgresFixedRelay(directory=directory, deadline=deadline, pin=pin,
                                  limits=RelayLimits(max_connections=1, idle_seconds=5))
    results, errors, dials = [], [], []
    closing = threading.Event()
    evidence = {"backend_pid": None, "sql_verified": False,
                "worker_close_completed": False}

    def dial(_pin, limit):
        dials.append(1)
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            sock.settimeout(min(2, limit-time.monotonic()))
            sock.bind((source, 0))
            sock.connect(("127.0.0.1", port))
            return sock
        except BaseException:
            sock.close()
            raise

    def serve():
        try:
            results.append(obj.serve_one())
        except relay.RelayError as exc:
            # All RelayError messages are fixed codes; include only the
            # sanitized stream stage and errno, not raw network errors.
            phase = getattr(exc, "phase", None)
            number = getattr(exc, "socket_errno", None)
            if phase not in ("shutdown", "shutdown_probe", "recv", "send", "select"):
                phase = "unknown"
            errors.append({
                "code": str(exc), "phase": phase,
                "errno": number if type(number) is int else None,
                "side": getattr(exc, "stream_side", "unknown"),
                "eof": getattr(exc, "stream_eof", None),
                "fin": getattr(exc, "stream_fin", None),
                "pending": getattr(exc, "stream_pending", None),
                "bytes": getattr(exc, "stream_bytes", None),
                "after_close_started": closing.is_set(),
            })
        except Exception:
            errors.append({"code": "UNEXPECTED", "after_close_started": closing.is_set()})

    with patch.object(relay, "_require_live_gate", lambda: None), \
            patch.object(relay, "_dial_db", dial), \
            patch.object(relay, "DB_PORT", port), \
            patch.object(obj, "_pin", SimpleNamespace(ipv4="127.0.0.1")):
        with obj:
            thread = threading.Thread(target=serve, daemon=True)
            thread.start()
            original = psycopg.connect
            with tempfile.TemporaryFile(mode="w+b", dir=root) as trace, \
                    patch.object(tls.psycopg, "connect", wraps=original) as connect:
                try:
                    with tls.open_ci_tls_worker_connection(
                        directory=directory, secret_directory=client, deadline=deadline,
                    ) as conn:
                        assert allowed, "unexpected successful worker connection"
                        row = conn.execute("""
                            SELECT current_user, current_database(), ssl, version,
                                   host(inet_client_addr()), pg_backend_pid()
                            FROM pg_stat_ssl WHERE pid=pg_backend_pid()
                        """).fetchone()
                        assert row[:3] == (WORKER_ROLE, DB_NAME, True)
                        assert row[3] in ("TLSv1.2", "TLSv1.3")
                        assert row[4] == "127.0.0.1"
                        assert type(row[5]) is int and row[5] > 0
                        conn.rollback()
                        # An authenticated SQL exchange is distinct from
                        # clean transport teardown. Do not mark the latter PASS.
                        evidence["backend_pid"] = row[5]
                        evidence["sql_verified"] = True
                        # Start trace only after successful authentication,
                        # SQL and rollback; no credential or query tracing.
                        conn.pgconn.trace(trace.fileno())
                        closing.set()
                    evidence["worker_close_completed"] = True
                except PriceBarStorageError as exc:
                    if allowed:
                        raise
                    assert str(exc) == "MD08_F3B2_TLS_CONNECT_FAILED"
                finally:
                    thread.join(19)
                if allowed:
                    trace.seek(0)
                    terminal_trace = trace.read(4097)
                    assert len(terminal_trace) <= 4096
                    evidence["terminate_traced"] = bool(
                        len(re.findall(rb"\bF\s+4\s+Terminate\b", terminal_trace)) == 1
                    )
                    print("MD08_F3B2_LIBPQ_TERMINATE_OBSERVED="
                          + str(evidence["terminate_traced"]), flush=True)
                assert connect.call_count == 1
                args = connect.call_args.kwargs
                assert args["sslmode"] == "verify-full" and args["channel_binding"] == "require"
                assert args["hostaddr"] == "127.0.0.1" and args["host"] == tls.TLS_HOST
                assert args["gssencmode"] == "disable" and args["sslnegotiation"] == "postgres"
                assert args["dbname"] == DB_NAME and args["user"] == WORKER_ROLE
                assert args["passfile"] == "/dev/null"
                assert args["sslrootcert"] == str(client / tls.CA_NAME)
                assert args["connect_timeout"] == 2
                evidence["fixed_connection_policy"] = True
                evidence["connect_calls"] = connect.call_count
            assert not thread.is_alive()
            evidence["relay_thread_stopped"] = not thread.is_alive()
            assert len(dials) == 1
            evidence["relay_dials"] = len(dials)
            if allowed:
                if not errors and len(results) == 1:
                    assert results[0].client_bytes > 0 and results[0].upstream_bytes > 0
                else:
                    # Preserve the raw failed stream. Classify only after all
                    # independent controls and cleanup evidence are available.
                    print("MD08_F3B2_FIXED_RELAY_TERMINATION="
                          + json.dumps(errors, sort_keys=True), flush=True)
            # Failure paths must also end the worker session. The fixture
            # performs the final server-side session census below.
            # The raw relay itself must not accept a second connection.
            try:
                obj.serve_one()
            except relay.RelayError as exc:
                expected = ("MD08_F2A_RELAY_UNAVAILABLE" if errors
                            else "MD08_F2A_CONNECTION_LIMIT")
                assert str(exc) == expected
                evidence["reconnect_denied"] = True
            else:
                raise AssertionError("second relay connection permitted")
        assert not obj.path.exists()
    directory.rmdir()
    evidence["socket_removed"] = not obj.path.exists() and not directory.exists()
    evidence["within_deadline"] = time.monotonic() < deadline
    evidence["relay_clean"] = not errors and len(results) == 1
    evidence["relay_result_count"] = len(results)
    evidence["relay_errors"] = errors
    return evidence


def assert_worker_sessions_gone(cid, port):
    # Read-only, bounded census: PostgreSQL backend exit may lag FIN by a
    # scheduler tick. Never reconnect as writer or terminate any session.
    until = time.monotonic() + 2
    while True:
        if psql(cid, port, "SELECT count(*) FROM pg_stat_activity "
                "WHERE usename='folio_md08_writer';") == "0":
            return 0
        if time.monotonic() >= until:
            raise AssertionError("MD08_F3B2_WRITER_SESSION_REMAINS")
        time.sleep(0.1)


def direct_close_comparison(params, *, half_close=True):
    """Independent, read-only CI control, not a worker fallback or retry."""
    conn = psycopg.connect(**params)
    try:
        row = conn.execute(
            "SELECT current_user, current_database(), ssl "
            "FROM pg_stat_ssl WHERE pid=pg_backend_pid()"
        ).fetchone()
        assert row == (WORKER_ROLE, DB_NAME, True)
        conn.rollback()
        if half_close:
            try:
                tls._close_verified_connection(conn, time.monotonic()+5)
            except PriceBarStorageError as exc:
                # Only a known sanitized terminal failure; all other errors fail.
                code = str(exc)
                if not re.fullmatch(r"MD08_F3B2_CLOSE_FAILED:OSERROR_[0-9]+", code):
                    raise
                return code
            return "CLEAN_EOF"

        # Diagnostic control only: retain the same TCP descriptor while
        # PQfinish sends Terminate, but do not add SHUT_WR ourselves.
        # Compare natural peer closure with the existing R2 helper.
        # No changes to the actual worker or its strict acceptance gate.
        deadline = time.monotonic()+5
        with socket.fromfd(conn.pgconn.socket, socket.AF_INET, socket.SOCK_STREAM) as peer:
            conn.close()
            remaining = 64 * 1024
            while True:
                left = deadline - time.monotonic()
                if left <= 0:
                    return "DEADLINE"
                peer.settimeout(min(2, left))
                try:
                    data = peer.recv(min(4096, remaining+1))
                except TimeoutError:
                    return "TIMEOUT"
                except OSError as exc:
                    if type(exc.errno) is not int:
                        raise
                    return "OSERROR_" + str(exc.errno)
                if not data:
                    return "CLEAN_EOF"
                remaining -= len(data)
                if remaining < 0:
                    raise AssertionError("MD08_F3B2_DIRECT_CONTROL_DRAIN_LIMIT")
    finally:
        if not conn.closed:
            conn.close()


def report_worker_disconnect(cid, evidence):
    # Only the disposable PG instance. Logs remain private: match the exact
    # backend PID and a fixed disconnection event, print a boolean only.
    pid = evidence["backend_pid"]
    assert type(pid) is int and pid > 0
    proc = subprocess.run(["docker", "logs", "--tail", "200", cid],
                          capture_output=True, text=True, timeout=10)
    assert proc.returncode == 0
    lines = (proc.stdout + "\n" + proc.stderr).splitlines()
    matched = any(re.search(r"^" + str(pid) + r"\s+LOG:\s+disconnection:", line)
                  and "user=folio_md08_writer" in line
                  and "database=folio_md08_c2_ci" in line for line in lines)
    print("MD08_F3B2_SERVER_DISCONNECT_OBSERVED=" + str(matched), flush=True)
    return matched


def fixture_state(cid):
    # Fixed projection; never inspect environment, command or mounts.
    return run(["docker", "inspect", "--format",
                "{{.State.Status}} {{.State.ExitCode}}", cid], timeout=5)


def report_startup_failure(cid):
    # Keep raw logs private. Classify only known startup errors; never emit
    # arbitrary SQL, passwords, certificate contents or container config.
    state = fixture_state(cid)
    status, code = state.split()
    if status not in ("created", "running", "restarting", "exited", "dead", "paused", "removing"):
        status = "unknown"
    if not code.isdecimal():
        code = "unknown"
    print("MD08_F3B2_STARTUP_STATE=" + status + ":" + code, flush=True)
    logs = subprocess.run(["docker", "logs", "--tail", "100", cid],
                          capture_output=True, text=True, timeout=10)
    data = (logs.stdout + logs.stderr).lower()
    categories = {
        "PASSWORD_MISSING": ("superuser password is not specified", "database is uninitialized and superuser password"),
        "TLS_KEY": ("could not load private key", "private key file", "could not load server certificate"),
        "HBA": ("could not load pg_hba.conf", "invalid authentication method", "invalid connection type"),
        "BIND": ("address already in use", "could not bind", "could not create any tcp/ip sockets"),
        "FILES": ("permission denied", "no such file or directory"),
    }
    matches = [key for key, phrases in categories.items()
               if any(phrase in data for phrase in phrases)]
    print("MD08_F3B2_STARTUP_CLASS=" + ("+".join(matches) or "UNCLASSIFIED"), flush=True)


def main():
    with tempfile.TemporaryDirectory(prefix="md08-tls-") as tmp:
        root = Path(tmp)
        server, client, wrong = certificates(root)
        port = free_port()
        name = "folio-md08-f3b2-"+secrets.token_hex(8)
        password = secrets.token_hex(32)
        admin_password = secrets.token_hex(32)
        secret = client / "worker-secret"
        secret.write_text(password)
        secret.chmod(0o600)
        env = {**os.environ, "POSTGRES_PASSWORD": admin_password}
        cid = None
        try:
            # A separate container, not the existing service. Host networking
            # is CI-only to observe exact loopback source and test IPv6 denial.
            # Retain stopped fixture until diagnosis; finally removes only
            # this labeled container and its anonymous PGDATA volume.
            cid = run(["docker", "run", "--detach", "--pull", "never",
                       "--name", name, "--network", "host",
                       "--label", "foliosentry.fixture="+name,
                       "--mount", f"type=bind,src={server},dst=/fixture,readonly",
                       "-e", "POSTGRES_PASSWORD", "-e", "POSTGRES_DB="+DB_NAME,
                       "-e", "PGPORT="+str(port), "--entrypoint", "sh",
                       "postgres:17-alpine", "-ec",
                       'mkdir -m 700 /tmp/md08-server; cp /fixture/* /tmp/md08-server/; '
                       'chown -R postgres:postgres /tmp/md08-server; chmod 600 /tmp/md08-server/server.key; '
                       'exec docker-entrypoint.sh postgres -p "$PGPORT" '
                       '-c listen_addresses=127.0.0.1,::1 -c ssl=on '
                       '-c ssl_min_protocol_version=TLSv1.2 '
                       '-c ssl_cert_file=/tmp/md08-server/server.crt '
                       '-c ssl_key_file=/tmp/md08-server/server.key '
                       '-c hba_file=/tmp/md08-server/pg_hba.conf '
                       '-c password_encryption=scram-sha-256 '
                       '-c log_disconnections=on -c "log_line_prefix=%p "'], env=env)
            assert len(cid) == 64
            # A TCP accept alone does not prove initdb has completed or
            # that the final postmaster accepts SQL. Wait for PID 1 to be
            # postgres AND the fixed local Unix endpoint to be ready.
            # Readiness polling only; never retry authenticated test SQL.
            until = time.monotonic()+45
            while True:
                state = fixture_state(cid)
                if state.split()[0] in ("exited", "dead") or time.monotonic() >= until:
                    report_startup_failure(cid)
                    raise RuntimeError("MD08_F3B2_FIXTURE_STARTUP_FAILED")
                ready = subprocess.run(
                    ["docker", "exec", cid, "sh", "-ec",
                     'test "$(cat /proc/1/comm)" = postgres && '
                     'pg_isready -q -h /var/run/postgresql -p "$PGPORT" -U postgres -d '+DB_NAME],
                    capture_output=True, text=True, timeout=5, check=False)
                if ready.returncode == 0:
                    try:
                        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                            break
                    except OSError:
                        pass
                time.sleep(0.2)
            print("MD08_F3B2_FINAL_POSTMASTER_READY=YES", flush=True)
            # One identity query, no retry or fallback. Report only fixed
            # error classes if readiness was misleading.
            try:
                facts = psql(cid, port, "SELECT current_database(), current_user, current_setting('ssl');")
            except RuntimeError:
                report_startup_failure(cid)
                raise
            assert facts == DB_NAME+"|postgres|on"
            assert psql(cid, port, "SELECT count(*) FROM pg_hba_file_rules WHERE error IS NOT NULL;") == "0"
            assert psql(cid, port, "SELECT current_setting('server_version_num')::int / 10000;") == "17"
            psql(cid, port,
                 f"CREATE ROLE {WORKER_ROLE} LOGIN NOINHERIT NOSUPERUSER NOCREATEDB "
                 f"NOCREATEROLE NOREPLICATION NOBYPASSRLS PASSWORD '{password}';\n"
                 f"CREATE ROLE f3b2_decoy LOGIN PASSWORD '{password}';\n"
                 "CREATE DATABASE f3b2_other;\n")
            ca = client / tls.CA_NAME
            good = direct_params(port, ca, password)
            evidence = worker_roundtrip(root, client, port)
            assert evidence["sql_verified"]
            evidence["writer_sessions_remaining"] = assert_worker_sessions_gone(cid, port)
            evidence["server_disconnect_observed"] = report_worker_disconnect(cid, evidence)
            print("MD08_F3B2_TLS_SQL_VERIFIED=YES", flush=True)
            print("MD08_F3B2_WRITER_SESSIONS_REMAIN=0", flush=True)
            print("MD08_F3B2_RAW_RELAY_RESULT="
                  + ("CLEAN_EOF" if evidence["relay_clean"] else "STREAM_FAILED"), flush=True)

            # Compare the same libpq close directly against the disposable
            # PostgreSQL endpoint, with no bridge/relay. This is a distinct
            # fixture control, never an alternative connection for the worker.
            evidence["direct_close_control"] = direct_close_comparison(good)
            print("MD08_F3B2_DIRECT_CLOSE_CONTROL=" + evidence["direct_close_control"], flush=True)
            assert_worker_sessions_gone(cid, port)
            evidence["direct_close_no_extra_fin"] = direct_close_comparison(good, half_close=False)
            print("MD08_F3B2_DIRECT_CLOSE_NO_EXTRA_FIN="
                  + evidence["direct_close_no_extra_fin"], flush=True)
            assert_worker_sessions_gone(cid, port)

            # Existing DB and role, but not admitted by the HBA allow rule.
            denied({**good, "dbname": "f3b2_other"}, "pg_hba.conf rejects connection")
            denied({**good, "user": "f3b2_decoy"}, "pg_hba.conf rejects connection")
            denied({**good, "sslmode": "disable", "channel_binding": "disable"},
                   "pg_hba.conf rejects connection")
            denied({**good, "hostaddr": "::1"}, "pg_hba.conf rejects connection")
            denied({**good, "replication": "true"}, "pg_hba.conf rejects replication connection")
            print("MD08_F3B2_REPLICATION_HBA_DENIED=YES", flush=True)
            local = subprocess.run(
                ["docker", "exec", cid, "psql", "-X", "-w", "-h", "/var/run/postgresql",
                 "-p", str(port), "-U", WORKER_ROLE, "-d", DB_NAME, "-c", "SELECT 1"],
                capture_output=True, text=True, timeout=10)
            assert local.returncode != 0 and "pg_hba.conf rejects connection" in local.stderr
            worker_roundtrip(root, client, port, source="127.0.0.2", allowed=False)
            print("FOLIOSENTRY_MD08F3B2_HBA_DENIAL_PASS", flush=True)

            denied({**good, "host": "wrong-name.invalid"}, "does not match host name")
            denied({**good, "sslrootcert": str(wrong)}, "certificate verify failed")
            # Actual worker, wrong trusted CA and wrong password, one attempt each.
            original_ca = ca.read_bytes()
            ca.write_bytes(wrong.read_bytes())
            worker_roundtrip(root, client, port, allowed=False)
            ca.write_bytes(original_ca)
            secret.write_text(secrets.token_hex(32))
            worker_roundtrip(root, client, port, allowed=False)
            assert_worker_sessions_gone(cid, port)
            print("FOLIOSENTRY_MD08F3B2_CERT_AND_NO_FALLBACK_PASS", flush=True)
            # User-approved R6 CI-only contract. Do not mutate the relay
            # result or infer a clean TCP/TLS shutdown from SQL success.
            terminal = classify_terminal(evidence)
            print("MD08_F3B2_TERMINAL_CLASS=" + terminal, flush=True)
            assert terminal in ACCEPTED_CI_TERMINATIONS, "MD08_F3B2_RELAY_TERMINATION_HOLD"
            if terminal == CLEAN_EOF:
                print("FOLIOSENTRY_MD08F3B2_E2E_TLS_SCRAM_PASS", flush=True)
            elif terminal == VERIFIED_TERMINAL_RESET:
                print("FOLIOSENTRY_MD08F3B2_VERIFIED_TERMINAL_RESET", flush=True)
            print("MD08_F3B2_CI_ADMISSION_ONLY=YES", flush=True)
        finally:
            # Select only this unique fixture; never touch the CI service.
            probe = subprocess.run(["docker", "inspect", "--format",
                                   '{{.Id}} {{index .Config.Labels "foliosentry.fixture"}}', name],
                                  capture_output=True, text=True, timeout=10)
            if probe.returncode == 0:
                found, label = probe.stdout.strip().split()
                assert label == name and (cid is None or found == cid)
                run(["docker", "rm", "-f", "-v", found], timeout=20)
            gone = subprocess.run(["docker", "inspect", name],
                                  stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
            assert gone.returncode != 0
    print("FOLIOSENTRY_MD08F3B2_CI_TERMINAL_CONTRACT_PASS", flush=True)
    print("FOLIOSENTRY_MD08F3B2_ISOLATED_TLS_HBA_PASS", flush=True)


if __name__ == "__main__":
    main()
