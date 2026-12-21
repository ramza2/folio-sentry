"""MiniPC preparation. Pure plans and local observations only. No apply CLI."""
from pathlib import Path
from importlib.metadata import version
import os
import re
import ssl
import stat
import subprocess
import sys
import time

from . import md08_f5d_ops as ops
from . import md08_f5d_transition as tx
from .md08_f5d_transition import require
from .md08_f5d_evidence import fingerprint

ADMIN = Path("/run/folio-sentry/pg-admin")
SOCKET = ADMIN / "socket"
CONFIG = Path("/home/ramza/.config/folio-sentry/pg-managed")
HBA = CONFIG / "pg_hba.conf"
TLS = CONFIG / "md08-tls.conf"
CERTS = Path("/run/folio-sentry/pg-certs")
DB_IMAGE = "sha256:526f86d93c6ea08fd3f1fe5605650cacc781b2c6013169a0ad8f42c7d3d84f32"
MOUNTS = ((SOCKET, "/var/run/postgresql"), (CONFIG, str(CONFIG)), (CERTS, "/run/md08-tls"))
GAPS = ("SYSTEM_PYTHON_PSYCOPG SYSTEM_PYTHON_SQLALCHEMY MD06_PROJECTION_DIR "
        "REVIEW_ANCHOR REVIEW_DIR REVIEW_METADATA EVIDENCE_METADATA PROBE_RECEIPT_METADATA "
        "INDEPENDENT_PROBE_DIR PG_CA PG_LEAF TLS_AND_WRITER_TRANSITION ADMIN_SOCKET_HOST "
        "HBA_HOST TLS_FRAGMENT_PATH HBA_MAPPING DB_CERT_METADATA DB_KEY_METADATA").split()


def layout():
    """For review only. Never mount PGDATA or a host-wide socket directory."""
    return tuple(dict(Type="bind", Source=str(src), Destination=dst, RW=src == SOCKET,
                      Propagation="rprivate") for src, dst in MOUNTS)


def docker_map(obj, cid, address):
    require(ops.hex64(cid) and obj["Id"] == cid and obj["Image"] == DB_IMAGE
            and obj["State"]["Running"] is True and obj["State"]["Health"]["Status"] == "healthy",
            "DATABASE_IDENTITY")
    labels = obj["Config"]["Labels"]
    network = obj["NetworkSettings"]["Networks"]["foliosentry-prod_private"]
    require(labels.get("com.docker.compose.project") == "foliosentry-prod"
            and labels.get("com.docker.compose.service") == "db"
            and network["IPAddress"] == tx.private_address(address), "DB_ROUTE")
    # Protect both sides. Source overlap at another destination bypasses RO.
    def path(value):
        require(isinstance(value, str) and value.startswith("/") and
                str(Path(value)) == value and ".." not in Path(value).parts, "MOUNT_PATH")
        return Path(value)

    def overlap(a, b):
        return a == b or a in b.parents or b in a.parents

    entries = []
    for mount in obj["Mounts"]:
        source = path(mount.get("Source"))
        target = path(mount.get("Destination"))
        require(type(mount.get("RW")) is bool, "MOUNT_RW")
        entries.append((mount, source, source.resolve(), target))
    require(len({dst for _, _, _, dst in entries}) == len(entries), "DUPLICATE_TARGET")
    for expected in layout():
        target, source = path(expected["Destination"]), path(expected["Source"])
        require(source.resolve() == source, "SOURCE_ALIAS")
        matches = [m for m, src, real, dst in entries if
                   overlap(dst, target) or overlap(src, source) or overlap(real, source)]
        require(len(matches) == 1 and
                all(matches[0].get(k) == v for k, v in expected.items()), "DIRECTORY_BIND")
    return fingerprint([cid, address, obj["Mounts"]])


def admin_socket():
    # This location is a dedicated private alias of the DB directory. No TCP fallback.
    ops.private(ADMIN.lstat(), True)
    node = SOCKET / ".s.PGSQL.5432"
    require(node.resolve(strict=True) == node and stat.S_ISSOCK(node.lstat().st_mode)
            and os.access(node, os.W_OK), "SOCKET_MAPPING")
    return str(SOCKET)


def bootstrap(plan):
    """Return review material in memory. Operator must independently provision the include."""
    target = plan.candidate()
    require(tx.private_address(plan.source) == plan.source, "SOURCE")
    lines = [line.split(b"#")[0].split() for line in plan.before.hba.splitlines()]
    expected = []
    for db in (b"all", b"replication"):
        expected.extend([[b"local", db, b"all", b"trust"],
                         [b"host", db, b"all", b"127.0.0.1/32", b"trust"],
                         [b"host", db, b"all", b"::1/128", b"trust"]])
    expected.append([b"host", b"all", b"all", b"all", b"scram-sha-256"])
    require([row for row in lines if row] == expected, "HBA_F5E")
    return dict(hba_file=str(HBA), include=f"include = '{TLS}'\n",
                before=plan.before, after=target, mounts=layout())


def recovery(plan, observed, acl, pending):
    """Return a diagnosis, never a fresh approval, retry or mutation."""
    target = bootstrap(plan)["after"]
    if pending is True:
        return "RECONCILE_EXISTING_PENDING_ONLY"
    require(pending is False and isinstance(observed, tx.Config), "UNKNOWN_STATE")
    if acl == plan.acl_digest:
        require(observed == target, "ACL_CONFIG_DRIFT")
        return "FULL_REVERSE_REQUIRES_REVIEW"
    require(acl == "PREFLIGHT_PASS" and observed.hba in (plan.before.hba, target.hba)
            and observed.tls in (plan.before.tls, target.tls), "UNKNOWN_PAIR")
    if observed == plan.before:
        return "CHECK_LOADED_GENERATION_AND_NEW_CONNECTIONS"
    return "CONFIG_ONLY_REVERSE_REQUIRES_REVIEW"


def mapped_bytes(db, config):
    # PostgreSQL reads the same files as the host. Return only digests.
    row = db.execute("""SELECT current_setting('hba_file'),
      (SELECT array_agg(sourcefile) FROM pg_file_settings WHERE name='ssl'),
      NOT EXISTS(SELECT FROM pg_file_settings WHERE error IS NOT NULL),
      encode(sha256(pg_read_binary_file(%s,0,1048577)),'hex'),
      encode(sha256(pg_read_binary_file(%s,0,1048577)),'hex')""",
                     (str(HBA), str(TLS))).fetchone()
    require(row == (str(HBA), [str(TLS)], True, ops.digest(config.hba), ops.digest(config.tls)),
            "PG_MAPPING_DRIFT")


def certificate(ca, leaf, der_digest, db):
    """Check only public certificates. The private key stays inside PostgreSQL."""
    for data in (ca, leaf):
        require(0 < len(data) <= 65536 and data.count(b"-----BEGIN ") == 1
                and data.startswith(b"-----BEGIN CERTIFICATE-----")
                and data.rstrip().endswith(b"-----END CERTIFICATE-----"), "PEM")
    require(ops.digest(ssl.PEM_cert_to_DER_cert(leaf.decode("ascii"))) == der_digest
            and ca != leaf, "LEAF")
    env = {"LC_ALL": "C", "OPENSSL_CONF": "/dev/null"}
    def run(*args, fds=()):
        p = subprocess.run(["/usr/bin/openssl", *args], input=leaf, env=env,
                           capture_output=True, timeout=4, pass_fds=fds)
        require(p.returncode == 0, "CERT_CHAIN")
        return p.stdout
    san = run("x509", "-noout", "-ext", "subjectAltName")
    require(re.search(rb"DNS:md08-db[.]internal(?=[,\s]|$)", san) is not None, "SAN")
    fd = os.memfd_create("public-ca", os.MFD_CLOEXEC)
    try:
        require(os.write(fd, ca) == len(ca), "CA_SHORT")
        os.lseek(fd, 0, os.SEEK_SET)
        run("verify", "-no-CAfile", "-no-CApath", "-no-CAstore", "-trusted",
            f"/proc/self/fd/{fd}", "-purpose", "sslserver", "-verify_hostname",
            "md08-db.internal", fds=(fd,))
    finally:
        os.close(fd)
    require(db.execute("""SELECT encode(sha256(pg_read_binary_file(
      '/run/md08-tls/server.crt',0,65537)),'hex'),
      (pg_stat_file('/run/md08-tls/server.key')).size > 0""").fetchone()
            == (ops.digest(leaf), True), "DB_CERT")


def dedicated_environment():
    require(sys.prefix != sys.base_prefix and sys.flags.isolated == 1 and sys.version_info >= (3, 12)
            and not any(k.startswith("PG") for k in os.environ), "DEDICATED_ENV")
    for name, major, minor in (("psycopg", 3, 2), ("sqlalchemy", 2, 0)):
        found = version(name)
        require(bool(re.fullmatch(r"[0-9]+[.][0-9]+[.][0-9]+", found))
                and int(found.split(".")[0]) == major and int(found.split(".")[1]) >= minor,
                "DEPENDENCY")
    import psycopg
    import sqlalchemy
    for module in (psycopg, sqlalchemy):
        require(Path(module.__file__).resolve().is_relative_to(Path(sys.prefix).resolve()), "PACKAGE_PATH")


def prerequisites(machine, run):
    """Under the normal F5D admission locks, before any approval is consumed."""
    from .md08_f5d_host import SupervisorHost
    dedicated_environment()
    projection = machine.paths.md06_ro
    require(projection.resolve(strict=True) == projection, "PROJECTION_PATH")
    ops.private(projection.lstat(), True)
    host = SupervisorHost(machine)
    require(host.snapshot() == run.snapshot and machine.priority_clear() is True, "PROJECTION")
    root = Path("/run/user") / str(os.geteuid())
    ops.private(root.lstat(), True)
    require(root.resolve(strict=True) == root and hasattr(os, "O_TMPFILE")
            and os.access("/proc/self/fd", os.X_OK) and not any(
                p.name.startswith("f5d-") for p in root.iterdir()), "CREDENTIAL_RESIDUE")
    fs = subprocess.run(["/usr/bin/findmnt", "-n", "-o", "FSTYPE", "-T", str(root)],
                        env={"LC_ALL": "C"}, timeout=3, check=True, capture_output=True)
    require(fs.stdout.strip() == b"tmpfs", "TMPFS")
    units, jobs = host.schedule()
    ops.quiet(units, jobs, time.time())


def inspect_database(machine):
    """Fetch only selected metadata from the local engine. Never exec into the DB."""
    require((ops.ENABLED or tx.TRANSITION_ENABLED) and not ops.recovering(), "OFF")
    cid = machine.review["db_cid"]
    require(ops.hex64(cid), "DB_CID")
    fmt = ('{"Id":{{json .Id}},"Image":{{json .Image}},"Config":{"Labels":{{json .Config.Labels}}},'
           '"State":{"Running":{{json .State.Running}},"Health":{"Status":{{json .State.Health.Status}}}},'
           '"NetworkSettings":{"Networks":{{json .NetworkSettings.Networks}}},"Mounts":{{json .Mounts}}}')
    import json
    out = subprocess.run(["/usr/bin/docker", "--host", "unix:///var/run/docker.sock",
                          "inspect", "--type=container", "--format", fmt, cid],
                         env={"LC_ALL": "C", "HOME": "/nonexistent", "DOCKER_CONFIG": "/nonexistent"},
                         stdin=subprocess.DEVNULL, timeout=4, capture_output=True, check=True)
    require(len(out.stdout) <= 65536, "INSPECT_SIZE")
    obj = json.loads(out.stdout)
    result = docker_map(obj, cid, machine.db_ip)
    verify_host_bind_identity(obj["Mounts"])
    return result


def verify_host_bind_identity(mounts):
    """Detect resolved and same-inode parent/child aliases of managed binds."""
    def ancestry(path):
        return tuple((st.st_dev, st.st_ino) for st in
                     (p.stat() for p in (path, *path.parents)))
    protected = {}
    for src, _ in MOUNTS:
        require(src.resolve(strict=True) == src and src.is_dir(), "HOST_BIND_SOURCE")
        protected[str(src)] = ancestry(src)
    require(len({chain[0] for chain in protected.values()}) == len(MOUNTS), "HOST_BIND_ALIAS")
    for mount in mounts:
        if mount["Type"] != "bind":
            continue
        source = mount["Source"]
        if source in protected:
            continue  # docker_map already established exactly one matching target.
        chain = ancestry(Path(source).resolve(strict=True))
        require(all(chain[0] not in other and other[0] not in chain
                    for other in protected.values()), "HOST_BIND_ALIAS")


def independent_checks(admin, connections, review, started, tls):
    """Independent observer receives newly opened read-only clients from its own launcher.

    It neither acquires credentials nor publishes files. Backend PID + session start are
    correlated with the pinned cluster while all three client connections are open.
    """
    from .md08_f5d_site import config_generation, hba_digest
    require(tx.TRANSITION_ENABLED and not ops.recovering(), "OFF")
    require(type(tls) is bool and type(started) in (float, int)
            and 0 <= time.time() - started <= 5, "CHALLENGE_TIME")
    require(set(connections) == {"backend", "md06", "backup"}, "PROBE_SET")
    def identity():
        row = admin.execute("""SELECT system_identifier::text,current_setting('ssl')='on',
           extract(epoch from pg_conf_load_time())::float8 FROM pg_control_system()""").fetchone()
        require(row[0] == review["cluster"] and row[1] is tls and row[2] <= started, "PROBE_DB")
        return config_generation(admin), hba_digest(admin), row[2]
    generation, hba, reload_time = identity()
    seen = set()
    for key, client in connections.items():
        pid, born, user, addr, encrypted, readonly = client.execute("""
          SELECT pg_backend_pid(),extract(epoch FROM a.backend_start)::float8,
          current_user,host(inet_client_addr()),s.ssl,current_setting('transaction_read_only')='on'
          FROM pg_stat_activity a JOIN pg_stat_ssl s USING(pid)
          WHERE a.pid=pg_backend_pid() AND current_database()='folio'""").fetchone()
        spec = review["clients"][key]
        require(type(pid) is int and pid > 0 and pid not in seen and started <= born <= time.time()
                and readonly is True and user == spec["user"] and addr == spec["address"]
                and type(encrypted) is bool and encrypted is spec["ssl"]
                and (tls or not encrypted), "NEW_CLIENT")
        seen.add(pid)
        actual = admin.execute("""SELECT extract(epoch FROM backend_start)::float8,
          usename,host(client_addr),s.ssl FROM pg_stat_activity a JOIN pg_stat_ssl s USING(pid)
          WHERE a.pid=%s AND datname='folio' AND backend_type='client backend'""", (pid,)).fetchone()
        require(actual == (born, user, addr, encrypted), "CLIENT_CLUSTER")
    require(identity() == (generation, hba, reload_time) and 0 <= time.time()-started <= 5,
            "PROBE_DRIFT")
    require(ops.hex64(review["probe_challenge"]) and ops.hex64(review["db_cid"]), "CHALLENGE")
    return dict(cluster=review["cluster"], generation=generation, hba=hba, tls=tls,
                challenge=review["probe_challenge"], db_cid=review["db_cid"],
                reload=reload_time, started=started,
                observed=time.time(), checks=dict.fromkeys(connections, True))


def connection_receipt(proof, review, generation, hba, tls, loaded, now, *, transition_start=None):
    """Validate independently observed service sessions, without requiring Writer LOGIN."""
    require(ops.hex64(review["probe_challenge"]) and proof["challenge"] == review["probe_challenge"]
            and ops.hex64(review["db_cid"]) and proof["db_cid"] == review["db_cid"]
            and proof["cluster"] == review["cluster"] and proof["generation"] == generation
            and proof["hba"] == hba and proof["tls"] is tls and proof["reload"] == loaded,
            "PROBE_BINDING")
    started, observed = proof["started"], proof["observed"]
    floor, age = (loaded, 600) if transition_start is None else (max(loaded, transition_start), 5)
    require(type(started) in (float, int) and type(observed) in (float, int)
            and floor <= started <= observed <= now and observed-started <= 5
            and now-observed <= age, "STALE_PROBE")
    require(set(proof["checks"]) == {"backend", "md06", "backup"}
            and all(v is True for v in proof["checks"].values()), "SERVICE_PROBES")



def writer_receipt(proof, review, now):
    # Only an independently pinned post-install receipt may attest negative cases.
    from .md08_f5d_site import verify_probes
    require(type(proof["observed"]) in (int, float) and 0 <= now-proof["observed"] <= 600,
            "STALE_WRITER_PROOF")
    source = tx.private_address(review["source"])
    require(proof["pg_client_addr"] == source and proof["leaf_sha256"] == review["leaf_sha256"]
            and ops.hex64(proof["leaf_sha256"]) and proof["db_cid"] == review["db_cid"]
            and ops.hex64(proof["db_cid"]), "WRITER_PEER")
    verify_probes(proof, review["cluster"], proof["generation"], review["hba_digest"], True)


def transition_precheck(db, plan, current, action, catalog):
    """Called under the DB advisory xact lock before consuming transition approval."""
    target = plan.candidate()
    if action == "install":
        require(current == plan.before, "INSTALL_PAIR")
    elif action == "rollback":
        require(current == target, "ROLLBACK_PAIR")
    elif action == "rollback_config_only":
        require(current.hba in (plan.before.hba, target.hba)
                and current.tls in (plan.before.tls, target.tls), "CONFIG_PAIR")
    else:
        raise tx.Hold("TRANSITION_ACTION")
    if action == "rollback":
        db.execute(tx.REVOKE_GUARD)
        require(catalog(db) == plan.acl_digest, "ACL_DRIFT")
    else:
        db.execute(tx.PREFLIGHT)


def staged_review(machine, plan, reverse):
    """Read staged resources before transition consumption. No owner record needed."""
    from .md08_f5d_site import pinned, trusted_pin
    require(type(reverse) is bool and trusted_pin() == machine.review_sha
            and machine.load_review() == machine.review, "STAGED_PIN")
    pinned(machine.config/"evidence.json", machine.review["evidence"])
    parent = Path("/run/folio-sentry")
    info = parent.lstat()
    require(parent.resolve(strict=True) == parent and stat.S_ISDIR(info.st_mode)
            and info.st_uid == 0 and not info.st_mode & 0o022, "PROBE_DIRECTORY")
    require(ops.hex64(machine.review_sha) and ops.hex64(machine.review["probe_challenge"])
            and not os.path.lexists(parent/(machine.review_sha+".probe")), "PROBE_REPLAY")
    require(not os.path.lexists(machine.root/"pending.json"), "PENDING")
    if not reverse:
        require(plan.source == machine.review["source"] != machine.db_ip, "RELAY_ROUTE")
        require(machine.review["ca_sha256"] == ops.digest(machine.reviewed_ca_for_probe()), "CA")
        pinned(machine.config/"server.crt", plan.certificate_digest)


def evidence_plan(text):
    """Interpret F5E stdout only. Never evaluate terminal commands or echo unknown data."""
    lines = text.splitlines()
    keys = ("REVIEWED_MAIN", "EXPECTED_OPERATING_GIT", "F5E_BASELINE", "BASELINE_HOLD_ITEMS",
            "OPS_IDENTITY_STABLE", "READINESS_GAPS", "PRODUCTION_ADMISSION", "BACKUP_MATCH_F5C")
    values = {}
    for line in lines:
        k, sep, v = line.partition("=")
        if k in keys and sep:
            require(k not in values, "DUPLICATE_RECORD")
            values[k] = v
    require(set(values) == set(keys) and lines[-1] == "FOLIOSENTRY_MD08C5F5E_READONLY_BASELINE_MATCH"
            and values["REVIEWED_MAIN"] == "3b16b268a938fb028adb6643ab0d5c0c7181bb45"
            and values["EXPECTED_OPERATING_GIT"] == "b7cc604858cf3bbff35167f1a553be01a1399e83"
            and values["F5E_BASELINE"] == "MATCH" and values["BASELINE_HOLD_ITEMS"] == "NONE"
            and values["OPS_IDENTITY_STABLE"] == values["BACKUP_MATCH_F5C"] == "PASS"
            and values["PRODUCTION_ADMISSION"] == "HOLD", "F5E_HISTORY")
    gaps = values["READINESS_GAPS"].split(",")
    require(sorted(gaps) == sorted(GAPS), "UNREVIEWED_GAPS")
    groups = dict(environment=GAPS[:2], projection=GAPS[2:3], trust_and_probe=GAPS[3:9],
                  certificates=GAPS[9:11]+GAPS[16:], mapping=GAPS[12:16], transition=GAPS[11:12])
    return dict(history=fingerprint(values), unresolved=groups, production="HOLD")


if __name__ == "__main__":
    import json
    try:
        raw = sys.stdin.buffer.read(65537)
        require(len(raw) <= 65536, "SIZE")
        print(json.dumps(evidence_plan(raw.decode("utf-8")), sort_keys=True))
    except (ValueError, tx.Hold):
        sys.exit("F5E_INPUT_HOLD")
