"""Run-bound Writer probes. No credential issuance, KIS or retry entrypoint."""
import json
import os
import subprocess
import socket
import ssl
import struct
import time

from . import md08_f5d_ops as ops
from . import md08_f5d_transition as tx
from .md08_f5d_transition import require
from .md08_f5d_evidence import encode


def bounded(deadline, expiry, minimum=0):
    left = min(deadline-time.monotonic(), expiry-time.time())
    require(left > minimum, "WRITER_PROBE_DEADLINE")
    return min(3, left)


def config(machine):
    from .md08_f5d_site import pinned
    source = tx.private_address(machine.review["source"])
    wrong = tx.private_address(machine.review["wrong_source"])
    require(len({source, wrong, machine.db_ip}) == 3, "WRITER_PROBE_SOURCE")
    ca = machine.reviewed_ca_for_probe()
    other = pinned(machine.config/"wrong-ca.crt", machine.review["wrong_ca_sha256"])
    require(ca != other, "WRITER_PROBE_CA")
    # Parse both public trust roots before spend. No key data.
    for pem in (ca, other):
        require(pem.count(b"-----BEGIN ") == 1 and pem.startswith(b"-----BEGIN CERTIFICATE-----")
                and pem.rstrip().endswith(b"-----END CERTIFICATE-----"), "WRITER_PROBE_CA")
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.load_verify_locations(cadata=pem.decode("ascii"))
    # Fail before spending if the independently reviewed alternate address
    # is unavailable. Route validation still occurs at the actual probe.
    result = subprocess.run(["/usr/sbin/ip","-j","-4","address","show"],
                            env={"LC_ALL":"C"}, timeout=3, check=True, capture_output=True)
    require(len(result.stdout) <= 65536, "WRITER_PROBE_INTERFACES")
    addresses = {a["local"] for iface in json.loads(result.stdout)
                 for a in iface.get("addr_info",[]) if a.get("family")=="inet"}
    require({source,wrong} <= addresses, "WRITER_PROBE_ADDRESS_MISSING")
    return source, wrong, ca, other


def read_exact(sock, length, deadline, expiry):
    require(0 <= length <= 8192, "PROBE_FRAME")
    chunks = bytearray()
    while len(chunks) < length:
        sock.settimeout(bounded(deadline, expiry))
        data = sock.recv(length-len(chunks))
        require(bool(data), "PROBE_EOF")
        chunks.extend(data)
    return bytes(chunks)


def rejected(payload, source, replication):
    """Only an explicit pg_hba reject counts. EOF, auth challenge or timeout do not."""
    require(payload.endswith(b"\0\0"), "PROBE_ERROR")
    fields = {}
    for raw in payload[:-2].split(b"\0"):
        require(len(raw) > 1 and raw[:1] not in fields, "PROBE_ERROR")
        fields[raw[:1]] = raw[1:]
    message = fields.get(b"M", b"")
    require(fields.get(b"C") == b"28000" and message.startswith(b"pg_hba.conf rejects ")
            and (b'host "'+source.encode()+b'"') in message
            and b'user "folio_md08_writer"' in message
            and (b"replication connection" in message if replication else b'database "folio"' in message),
            "NOT_HBA_REJECTION")


def negative(address, source, ca, leaf, mode, deadline, expiry):
    require(ops.ENABLED and tx.TRANSITION_ENABLED and not ops.recovering(), "OFF")
    require(mode in ("plaintext", "wrong_source", "replication", "wrong_ca"), "PROBE_MODE")
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(bounded(deadline, expiry))
        sock.bind((tx.private_address(source), 0))
        sock.connect((tx.private_address(address), 5432))
        require(sock.getsockname()[0] == source and sock.getpeername() == (address,5432), "PROBE_PEER")
        if mode == "plaintext":
            startup_rejected(sock, source, False, deadline, expiry)
            return
        sock.settimeout(bounded(deadline, expiry))
        sock.sendall(struct.pack("!II", 8, 80877103))
        require(read_exact(sock, 1, deadline, expiry) == b"S", "PROBE_SSL")
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        context.load_verify_locations(cadata=ca.decode("ascii"))
        sock.settimeout(bounded(deadline, expiry))
        try:
            tls = context.wrap_socket(sock, server_hostname="md08-db.internal")
        except ssl.SSLCertVerificationError as err:
            require(mode == "wrong_ca" and err.verify_code in (18,19,20,21), "PROBE_CERT_FAILURE")
            return
        with tls:
            require(mode != "wrong_ca", "WRONG_CA_ACCEPTED")
            require(ops.digest(tls.getpeercert(binary_form=True)) == leaf, "PROBE_LEAF")
            startup_rejected(tls, source, mode=="replication", deadline, expiry)


def startup_rejected(sock, source, replication, deadline, expiry):
    # No password is ever sent on any negative test. An authentication request is HOLD.
    args = b"user\0folio_md08_writer\0database\0folio\0"
    if replication:
        args += b"replication\0true\0"
    body = struct.pack("!I", 196608) + args + b"\0"
    sock.settimeout(bounded(deadline, expiry))
    sock.sendall(struct.pack("!I", len(body)+4)+body)
    require(read_exact(sock, 1, deadline, expiry) == b"E", "NEGATIVE_ACCEPTED")
    length = struct.unpack("!I", read_exact(sock, 4, deadline, expiry))[0]
    rejected(read_exact(sock, length-4, deadline, expiry), source, replication)


def positive(machine, run, directory, password, deadline):
    import psycopg
    bounded(deadline, run.expiry, 5)
    require(not any(k.startswith("PG") for k in os.environ), "PG_ENV")
    with psycopg.connect(dbname="folio", user=tx.WRITER, host="md08-db.internal",
                         hostaddr=machine.db_ip, port=5432, password=password,
                         passfile="/dev/null", sslmode="verify-full", gssencmode="disable",
                         channel_binding="require", ssl_min_protocol_version="TLSv1.2",
                         sslrootcert=str(directory/"server-ca.crt"), connect_timeout=3,
                         autocommit=True, options="-c default_transaction_read_only=on -c statement_timeout=2000 -c search_path=pg_catalog,pg_temp") as db:
        row = db.execute("""SELECT current_database(),current_user,session_user,
            host(inet_client_addr()),ssl,pg_backend_pid(),current_setting('transaction_read_only')
            FROM pg_stat_ssl WHERE pid=pg_backend_pid()""").fetchone()
        require(row[:5] == ("folio",tx.WRITER,tx.WRITER,machine.review["source"],True)
                and type(row[5]) is int and row[6] == "on", "WRITER_TLS")
        with machine.local_admin() as admin:
            actual = admin.execute("""SELECT usename,host(client_addr),ssl FROM pg_stat_activity
                JOIN pg_stat_ssl USING(pid) WHERE pid=%s AND datname='folio'""", (row[5],)).fetchone()
            require(actual == (tx.WRITER,machine.review["source"],True), "WRITER_CLUSTER")
    bounded(deadline, run.expiry)


def verify(machine, run, directory, password, deadline, guard):
    """Called after committed scope/LOGIN, before worker create. Caller contains failures."""
    require(ops.ENABLED and tx.TRANSITION_ENABLED and not ops.recovering(), "OFF")
    from .md08_f5d_site import config_generation
    require(all(ops.read(machine.root/name)==run.encode() for name in
                (run.approval,run.attempt,"pending.json")), "WRITER_SPENT")
    source, wrong, ca, other = config(machine)
    path = machine.root/(run.uid+".writer-probe")
    require(not os.path.lexists(path), "WRITER_PROBE_REPLAY")
    require(ops.read(directory/"server-ca.crt", limit=65536) == ca, "WRITER_CA_DRIFT")
    from .md08_f5f_prepare import inspect_database
    def generation():
        bounded(deadline, run.expiry, 5)
        inspect_database(machine)
        with machine.local_admin() as db:
            machine.check_loaded(db)
            bounded(deadline, run.expiry)
            rows = db.execute("""SELECT approval_id,job_id::text,attempt_id::text,instrument_key,
                instrument_id::text,target_start,target_end,window_start,window_end,
                extract(epoch from expires_at) FROM md08_restricted.approved_window""").fetchall()
            require(rows == [run.scope()] and db.execute("""SELECT rolcanlogin FROM pg_roles
                WHERE rolname='folio_md08_writer'""").fetchone() == (True,), "WRITER_SCOPE")
            return config_generation(db)
    guard()
    before = generation()
    positive(machine,run,directory,password,deadline)
    checks = {"writer_tls": True}
    for mode, bind, trust in (("plaintext",source,ca),("wrong_source",wrong,ca),
                               ("replication",source,ca),("wrong_ca",source,other)):
        guard()
        negative(machine.db_ip,bind,trust,machine.review["leaf_sha256"],mode,deadline,run.expiry)
        checks[mode+"_denied"] = True
    guard()
    require(generation() == before, "WRITER_GENERATION")
    with machine.local_admin() as db:
        require(db.execute("SELECT count(*) FROM pg_stat_activity WHERE usename=%s",
                           (tx.WRITER,)).fetchone() == (0,), "WRITER_SESSION_RESIDUE")
    guard()
    data = encode(dict(run=run.uid,review=machine.review_sha,generation=before,
                       db_cid=machine.review["db_cid"],checks=checks,observed=time.time()))
    ops.once(path,data)
    require(ops.read(path) == data, "WRITER_PROBE_READBACK")
    machine.writer_probe_digest = ops.digest(data)
    return True


def check_record(machine, run, deadline):
    require(ops.ENABLED and tx.TRANSITION_ENABLED and not ops.recovering(), "OFF")
    from .md08_f5d_site import config_generation
    bounded(deadline,run.expiry)
    data = ops.read(machine.root/(run.uid+".writer-probe"))
    require(ops.digest(data) == machine.writer_probe_digest, "WRITER_PROBE_READBACK")
    record = json.loads(data)
    require(record["run"] == run.uid and record["review"] == machine.review_sha
            and record["db_cid"] == machine.review["db_cid"]
            and set(record["checks"]) == {"writer_tls","plaintext_denied","wrong_source_denied",
                                           "replication_denied","wrong_ca_denied"}
            and all(v is True for v in record["checks"].values())
            and 0 <= time.time()-record["observed"] <= 90, "WRITER_PROBE_BINDING")
    with machine.local_admin() as db:
        require(config_generation(db) == record["generation"], "WRITER_GENERATION")
    bounded(deadline,run.expiry)
