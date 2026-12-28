"""MiniPC preparation. Pure plans and local observations only. No apply CLI."""
from dataclasses import dataclass
from contextvars import ContextVar
from pathlib import Path
import json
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
PGDATA_NAME = "foliosentry-prod_pgdata"
PGDATA_TARGET = "/var/lib/postgresql/data"
MOUNTS = ((SOCKET, "/var/run/postgresql"), (CONFIG, str(CONFIG)), (CERTS, "/run/md08-tls"))
GAPS = ("SYSTEM_PYTHON_PSYCOPG SYSTEM_PYTHON_SQLALCHEMY MD06_PROJECTION_DIR "
        "REVIEW_ANCHOR REVIEW_DIR REVIEW_METADATA EVIDENCE_METADATA PROBE_RECEIPT_METADATA "
        "INDEPENDENT_PROBE_DIR PG_CA PG_LEAF TLS_AND_WRITER_TRANSITION ADMIN_SOCKET_HOST "
        "HBA_HOST TLS_FRAGMENT_PATH HBA_MAPPING DB_CERT_METADATA DB_KEY_METADATA").split()


def layout():
    """For review only. Never mount PGDATA or a host-wide socket directory."""
    return tuple(dict(Type="bind", Source=str(src), Destination=dst, RW=src == SOCKET,
                      Propagation="rprivate") for src, dst in MOUNTS)

def startup_wrapper():
    """Fixed external wrapper; the original PGDATA config is never modified."""
    return (f"include = '{PGDATA_TARGET}/postgresql.conf'\n"
            f"data_directory = '{PGDATA_TARGET}'\n"
            f"hba_file = '{HBA}'\ninclude = '{TLS}'\n").encode()


def config_access_policy(machine):
    from .md08_f5i_access import ConfigAccess
    # Legacy review without a profile remains same-UID only. A split profile
    # is part of the already root-pinned complete review document.
    policy = (ConfigAccess.parse(machine.review["config_access"]) if "config_access" in machine.review
              else ConfigAccess(os.geteuid(), os.geteuid()))
    policy.owner()
    return policy


def _proc_read(path, cap=32768):
    with open(path, "rt", encoding="ascii") as stream:
        raw = stream.read(cap+1)
    require(0 < len(raw) <= cap, "DB_PROC_SIZE")
    return raw


def _process_start(pid):
    fields = _proc_read(f"/proc/{pid}/stat", 4096).rsplit(")", 1)[-1].split()
    require(len(fields) > 19 and fields[19].isdigit(), "DB_PID_START")
    return fields[19]


# Only fixed Docker inspect/proc metadata operations may use this scope. It
# does not enable legacy transition, lease, writer, worker or relay entrypoints.
_METADATA_REVIEW = ContextVar("md08_db_metadata_review", default=False)
_METADATA_TIMEOUT = ContextVar("md08_db_metadata_timeout", default=None)


def _metadata_timeout(seconds):
    bound = _METADATA_TIMEOUT.get()
    return seconds if bound is None else bound(seconds)


def _metadata_allowed():
    return (ops.ENABLED or tx.TRANSITION_ENABLED or _METADATA_REVIEW.get()) and not ops.recovering()


def transition_config_access(machine, **kwargs):
    from .md08_f5n_transition import TransitionMachine
    require(type(machine) is TransitionMachine, "TRANSITION_METADATA")
    machine.check_trust()
    token = _METADATA_REVIEW.set(True)
    timeout_token = _METADATA_TIMEOUT.set(machine.io_timeout)
    try:
        result = verify_config_access(machine, **kwargs)
        from .md08_f5n_ready import Checker
        if isinstance(getattr(machine,"deadline_ready",None),Checker):
            machine.require_budget()
        return result
    finally:
        _METADATA_TIMEOUT.reset(timeout_token)
        _METADATA_REVIEW.reset(token)


def transition_database_generation(machine, policy):
    from .md08_f5n_transition import TransitionMachine
    require(type(machine) is TransitionMachine, "TRANSITION_METADATA")
    machine.check_trust()
    token = _METADATA_REVIEW.set(True)
    timeout_token = _METADATA_TIMEOUT.set(machine.io_timeout)
    try:
        return database_generation(machine, policy)
    finally:
        _METADATA_TIMEOUT.reset(timeout_token)
        _METADATA_REVIEW.reset(token)


def _db_exec_metadata(cid, *args):
    require(_metadata_allowed()
            and ops.hex64(cid), "OFF")
    p = subprocess.run(["/usr/bin/docker", "--host", "unix:///var/run/docker.sock", "exec", "--user", "postgres", cid, *args],
                       env={"LC_ALL": "C", "HOME": "/nonexistent", "DOCKER_CONFIG": "/nonexistent"},
                       stdin=subprocess.DEVNULL, timeout=_metadata_timeout(4), capture_output=True, check=True)
    require(0 < len(p.stdout) <= 32768, "DB_PROC_SIZE")
    return p.stdout.decode("ascii")


@dataclass(frozen=True)
class DatabaseGeneration:
    cid: str
    image: str
    pid: int
    started: str
    process_start: str
    host: tuple
    inside: tuple
    uidmap: str
    gidmap: str
    uid: int


@dataclass(frozen=True)
class ConfigObservation:
    policy: object
    generation: DatabaseGeneration
    volume: str
    config: tx.Config
    files: tuple

    @property
    def binding(self):
        # Content/inodes can change only at the reviewed CAS boundary; the
        # database process, mount identity and access policy must not change.
        return self.policy, self.generation, self.volume


def database_generation(machine, policy, *, initial=None):
    """Corroborate and retain the exact postmaster process/namespace generation."""
    from .md08_f5i_access import proc_status, corroborate_uid
    require(_metadata_allowed(), "OFF")
    cid = machine.review["db_cid"]
    require(ops.hex64(cid), "DB_CID")
    fmt = ('{"id":{{json .Id}},"image":{{json .Image}},"pid":{{json .State.Pid}},'
           '"running":{{json .State.Running}},"started":{{json .State.StartedAt}},'
           '"privileged":{{json .HostConfig.Privileged}},"pid_mode":{{json .HostConfig.PidMode}}}')
    def identity(observed=None):
        obj = (_docker_json("inspect", "--type=container", "--format", fmt, cid)
               if observed is None else observed)
        require(obj["id"] == cid and obj["image"] == DB_IMAGE and obj["running"] is True
                and obj["privileged"] is False and obj["pid_mode"] in ("", "private")
                and type(obj["pid"]) is int and obj["pid"] > 1
                and isinstance(obj["started"], str) and bool(obj["started"]), "DB_PID_IDENTITY")
        return obj
    first = identity(initial)
    pid = first["pid"]
    prefix = f"/proc/{pid}/"
    start = _process_start(pid)
    host = proc_status(_proc_read(prefix+"status"))
    uidmap, gidmap = _proc_read(prefix+"uid_map"), _proc_read(prefix+"gid_map")
    inside = proc_status(_db_exec_metadata(cid, "/bin/cat", "/proc/1/status"))
    result = corroborate_uid(policy, host, inside, uidmap, gidmap, pid)
    require(identity() == first and _process_start(pid) == start
            and proc_status(_proc_read(prefix+"status")) == host
            and _proc_read(prefix+"uid_map") == uidmap and _proc_read(prefix+"gid_map") == gidmap,
            "DB_PID_DRIFT")
    return DatabaseGeneration(cid, first["image"], pid, first["started"], start,
                              host, inside, uidmap, gidmap, result)


def sql_postmaster_generation(db, cluster):
    row = db.execute("""SELECT system_identifier::text,
        extract(epoch FROM pg_postmaster_start_time())::text
        FROM pg_control_system()""").fetchone()
    require(type(row) is tuple and len(row) == 2 and row[0] == cluster
            and isinstance(row[1], str) and re.fullmatch(r"[1-9][0-9]{0,19}\.[0-9]{6}", row[1])
            is not None, "DB_SQL_GENERATION")
    return row


def verify_config_access(machine, *, key=False, inflight=None, expected=None):
    """Before approval and every mutation, in addition to the live mount guard."""
    from .md08_f5i_access import (directory_fd, parent_matches, read_file,
                                  file_identity, CONFIG_NAMES)
    policy = config_access_policy(machine)
    # Do not replace or skip the existing PGDATA / RO / daemon checks.
    from .md08_f5n_ready import Checker
    combined = isinstance(getattr(machine,"deadline_ready",None),Checker)
    if combined:
        container, process = combined_metadata(machine)
        volume = inspect_database(machine, observed=container)
        generation = database_generation(machine, policy, initial=process)
    else:
        volume = inspect_database(machine)
        generation = database_generation(machine, policy)
    names = set(CONFIG_NAMES)
    if inflight is not None:
        require(type(inflight) is str and re.fullmatch(r"\.md08-[0-9a-f]{32}", inflight) is not None,
                "CONFIG_TEMP_NAME")
        names.add(inflight)

    def snapshot():
        # Exact set and exact bytes, not just the ACL on each inode.
        files = {}
        with directory_fd(CONFIG, policy) as fd:
            require(set(os.listdir(fd)) == names, "CONFIG_DIRECTORY_SET")
            for name in sorted(names):
                raw, info = read_file(fd, name, policy)
                files[name] = raw, file_identity(info)
            require(files["postgresql.conf"][0] == startup_wrapper(), "STARTUP_WRAPPER_DRIFT")
            parent_matches(CONFIG, fd, policy)
            require(set(os.listdir(fd)) == names, "CONFIG_DIRECTORY_SET")
            # Recheck every entry after the last read (not only its own read).
            for name, (_, identity) in files.items():
                require(file_identity(os.stat(name, dir_fd=fd, follow_symlinks=False)) == identity,
                        "CONFIG_RACE")
            directory = file_identity(os.fstat(fd))
            parent_matches(CONFIG, fd, policy)
        config = tx.Config(files[HBA.name][0], files[TLS.name][0])
        if expected is not None:
            require(config == expected, "CONFIG_PAIR_DRIFT")
        identities = (directory, tuple((name, ops.digest(raw), identity)
                                       for name, (raw, identity) in files.items()))
        return config, identities

    observed = snapshot()
    if key:
        # Stat only, inside the verified DB. No key bytes, no ACL change.
        result = _db_exec_metadata(machine.review["db_cid"], "stat", "-c", "%u:%a:%f:%h:%s",
                                   "/run/md08-tls/server.key").strip()
        require(re.fullmatch(r"[0-9]+:[0-7]+:[0-9a-fA-F]+:[0-9]+:[0-9]+", result) is not None,
                "DB_KEY_METADATA")
        owner, mode, kind, links, size = result.split(":")
        require(int(owner) == generation.uid and int(mode, 8) == 0o600
                and int(kind, 16) == stat.S_IFREG | 0o600 and int(links) == 1
                and 0 < int(size) <= 65536, "DB_KEY_METADATA")
    if combined:
        container, process = combined_metadata(machine)
        require(inspect_database(machine, observed=container) == volume, "CONFIG_MOUNT_DRIFT")
    else:
        require(inspect_database(machine) == volume, "CONFIG_MOUNT_DRIFT")
    require(snapshot() == observed, "CONFIG_OBSERVATION_DRIFT")
    # The same CID/volume can survive a restart. Re-observe the actual
    # process after the slow ACL/key/mount checks, not only before them.
    final_generation = (database_generation(machine,policy,initial=process) if combined
                        else database_generation(machine,policy))
    require(final_generation == generation, "DB_GENERATION_DRIFT")
    return ConfigObservation(policy, generation, volume, *observed)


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
                all(matches[0].get(k) == v for k, v in expected.items())
                and matches[0].get("Mode", "") in ("", "rw" if expected["RW"] else "ro"),
                "DIRECTORY_BIND")
    # Synthetic layout fixtures may omit PGDATA, but no supplied named
    # volume may be foreign. The live inspection requires exactly one.
    if any(m.get("Type") == "volume" for m in obj["Mounts"]):
        pgdata_mount(obj["Mounts"])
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
    lines = tx.hba_rows(plan.before.hba)
    expected = []
    for db in (b"all", b"replication"):
        expected.extend([[b"local", db, b"all", b"trust"],
                         [b"host", db, b"all", b"127.0.0.1/32", b"trust"],
                         [b"host", db, b"all", b"::1/128", b"trust"]])
    expected.append([b"host", b"all", b"all", b"all", b"scram-sha-256"])
    require(lines == expected, "HBA_F5E")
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


def _mount_path(value):
    require(isinstance(value, str) and value.startswith("/")
            and str(Path(value)) == value and ".." not in Path(value).parts,
            "VOLUME_PATH")
    return Path(value)


def _overlap(a, b):
    return a == b or a in b.parents or b in a.parents


def pgdata_mount(mounts):
    """The deployed Compose contract has exactly one named volume."""
    require(all(m.get("Type") in ("bind", "volume") for m in mounts), "MOUNT_TYPE")
    volumes = [m for m in mounts if m.get("Type") == "volume"]
    require(len(volumes) == 1, "PGDATA_VOLUME_COUNT")
    volume = volumes[0]
    require(volume.get("Name") == PGDATA_NAME and volume.get("Driver") == "local"
            and volume.get("Destination") == PGDATA_TARGET and volume.get("RW") is True
            and volume.get("Mode", "") in ("", "rw")
            and not volume.get("SubPath") and not volume.get("Subpath"), "PGDATA_MOUNT")
    source = _mount_path(volume.get("Source"))
    for other in mounts:
        if other is volume:
            continue
        require(not _overlap(_mount_path(other.get("Destination")), Path(PGDATA_TARGET))
                and not _overlap(_mount_path(other.get("Source")), source)
                and not _overlap(_mount_path(other.get("Source")).resolve(), source.resolve()),
                "PGDATA_OVERLAP")
    return volume


def verify_pgdata_volume(mount, metadata, root):
    """Default local volume only. No raw options or volume credentials are read."""
    root = _mount_path(root)
    require(root.resolve() == root and root != Path("/"), "DOCKER_ROOT")
    expected = root/"volumes"/PGDATA_NAME/"_data"
    require(metadata.get("Name") == PGDATA_NAME and metadata.get("Driver") == "local"
            and metadata.get("Scope") == "local" and metadata.get("HasOptions") is False
            and metadata.get("Project") == "foliosentry-prod"
            and metadata.get("Volume") == "pgdata", "PGDATA_VOLUME_METADATA")
    require(_mount_path(metadata.get("Mountpoint")) == expected
            and _mount_path(mount.get("Source")) == expected
            and expected.resolve() == expected, "PGDATA_ORIGIN")
    return expected


def _mountinfo_path(raw):
    # Kernel mountinfo escapes spaces, tabs, newlines and backslashes.
    decoded = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m[1], 8)), raw)
    return _mount_path(decoded)


def parse_mountinfo(raw):
    """Resolve mount origins using visible host mountinfo without reading PGDATA."""
    require(isinstance(raw, str) and 0 < len(raw) <= 1048576, "MOUNTINFO_SIZE")
    entries = []
    for line in raw.splitlines():
        head, separator, tail = line.partition(" - ")
        fields = head.split(" ")
        require(bool(separator) and len(fields) >= 6 and len(tail.split()) >= 3
                and bool(re.fullmatch(r"[0-9]+:[0-9]+", fields[2])), "MOUNTINFO_FORMAT")
        target = _mountinfo_path(fields[4])
        filesystem = tail.split()[0]
        # nsfs reports namespace objects as e.g. net:[4026532000], not
        # absolute filesystem roots. Keep the target as an opaque mount
        # barrier; never normalize the object into a path or drop the row.
        namespace_object = filesystem == "nsfs" and re.fullmatch(
            r"(?:cgroup|ipc|mnt|net|pid|pid_for_children|time|time_for_children|user|uts):\[[1-9][0-9]{0,19}\]",
            fields[3]) is not None
        if namespace_object:
            root = None
        else:
            root = _mountinfo_path(fields[3])
            if filesystem == "nsfs":
                root = None  # even an absolute nsfs root is not data storage
        entries.append((fields[2], root, target))
    require(any(target == Path("/") for _, _, target in entries), "MOUNTINFO_ROOT")
    return entries


def mount_origin(path, entries):
    candidates = [(dev, root, target) for dev, root, target in entries
                  if target == path or target in path.parents]
    require(bool(candidates), "MOUNTINFO_ORIGIN")
    longest = max(len(target.parts) for _, _, target in candidates)
    selected = [entry for entry in candidates if len(entry[2].parts) == longest]
    require(len(selected) == 1, "MOUNTINFO_AMBIGUOUS")
    dev, root, target = selected[0]
    require(root is not None, "MOUNTINFO_NSFS_ORIGIN")
    return dev, root/path.relative_to(target)


def _namespace_clear(path, entries):
    # An opaque nsfs mount cannot establish a filesystem origin. Reject
    # both a covering mount and a nested mount in the protected subtree,
    # even when another visible filesystem has a more specific target.
    require(not any(root is None and _overlap(path, target)
                    for _, root, target in entries), "MOUNTINFO_NSFS_OVERLAP")


def verify_volume_origin(mounts, origin, entries):
    """Catch visible bind aliases, including roots hidden by Docker directory modes."""
    require(not any(origin == target or origin in target.parents
                    for _, _, target in entries), "PGDATA_OVERSHADOWED")
    _namespace_clear(origin, entries)
    for source, _ in MOUNTS:
        _namespace_clear(source, entries)
    volume_dev, volume_path = mount_origin(origin, entries)
    for mount in mounts:
        if mount["Type"] == "volume":
            continue  # exactly one validated default-local PGDATA, never another volume
        source = _mount_path(mount["Source"]).resolve(strict=True)
        _namespace_clear(source, entries)
        dev, path = mount_origin(source, entries)
        require(dev != volume_dev or not _overlap(path, volume_path), "PGDATA_HOST_ALIAS")
    # A protected source nested under the Docker origin is unsafe even if its
    # current mount hides the original filesystem directory.
    require(all(not _overlap(src, origin) for src, _ in MOUNTS), "PGDATA_MANAGED_OVERLAP")


def _docker_json(*args):
    require(_metadata_allowed(), "OFF")
    out = subprocess.run(["/usr/bin/docker", "--host", "unix:///var/run/docker.sock", *args],
                         env={"LC_ALL": "C", "HOME": "/nonexistent", "DOCKER_CONFIG": "/nonexistent"},
                         stdin=subprocess.DEVNULL, timeout=_metadata_timeout(4), capture_output=True, check=True)
    require(len(out.stdout) <= 65536, "INSPECT_SIZE")
    return json.loads(out.stdout)


def combined_metadata(machine):
    """R2: one fixed, field-limited inspect for mount and process start.
    Both consumers still run their original guards and later identity checks.
    """
    require(_metadata_allowed() and ops.hex64(machine.review["db_cid"]),"DB_CID")
    fmt = ('{"Id":{{json .Id}},"Image":{{json .Image}},"Config":{"Labels":{{json .Config.Labels}}},'
           '"State":{"Running":{{json .State.Running}},"Health":{"Status":{{json .State.Health.Status}}}},'
           '"NetworkSettings":{"Networks":{{json .NetworkSettings.Networks}}},"Mounts":{{json .Mounts}},'
           '"ExplicitMounts":{{json .HostConfig.Mounts}},'
           '"pid":{{json .State.Pid}},"started":{{json .State.StartedAt}},'
           '"privileged":{{json .HostConfig.Privileged}},"pid_mode":{{json .HostConfig.PidMode}}}')
    obj = _docker_json("inspect","--type=container","--format",fmt,machine.review["db_cid"])
    process = {"id":obj["Id"],"image":obj["Image"],"running":obj["State"]["Running"],
               **{k:obj[k] for k in ("pid","started","privileged","pid_mode")}}
    return obj, process


def inspect_database(machine, *, observed=None):
    """Local, read-only container and volume metadata; no DB files or secrets."""
    require(_metadata_allowed(), "OFF")
    cid = machine.review["db_cid"]
    require(ops.hex64(cid), "DB_CID")
    fmt = ('{"Id":{{json .Id}},"Image":{{json .Image}},"Config":{"Labels":{{json .Config.Labels}}},'
           '"State":{"Running":{{json .State.Running}},"Health":{"Status":{{json .State.Health.Status}}}},'
           '"NetworkSettings":{"Networks":{{json .NetworkSettings.Networks}}},"Mounts":{{json .Mounts}},'
           '"ExplicitMounts":{{json .HostConfig.Mounts}}}')
    obj = (_docker_json("inspect", "--type=container", "--format", fmt, cid)
           if observed is None else observed)
    result = docker_map(obj, cid, machine.db_ip)
    mount = pgdata_mount(obj["Mounts"])
    # Reject volume subpaths and alternate explicit mount targets.
    explicit = obj["ExplicitMounts"]
    require(explicit is None or type(explicit) is list, "MOUNT_OPTIONS")
    volume_specs = [item for item in explicit or [] if item.get("Type") == "volume"]
    require(len(volume_specs) <= 1, "PGDATA_EXPLICIT_COUNT")
    for item in volume_specs:
        raw_options = item.get("VolumeOptions")
        require(raw_options is None or type(raw_options) is dict, "PGDATA_EXPLICIT_OPTIONS")
        options = raw_options or {}
        require(item.get("Source") == PGDATA_NAME and item.get("Target") == PGDATA_TARGET
                and item.get("ReadOnly", False) is False
                and set(options) <= {"NoCopy", "Subpath", "Labels", "DriverConfig"}
                and options.get("NoCopy", False) is False
                and options.get("Subpath", "") == ""
                and options.get("Labels") in (None, {})
                and options.get("DriverConfig") is None, "PGDATA_EXPLICIT_OPTIONS")
    # Only query the fixed known name. Project/volume labels are selected, and
    # arbitrary driver options are reduced to a boolean (may contain secrets).
    volfmt = ('{"Name":{{json .Name}},"Driver":{{json .Driver}},"Scope":{{json .Scope}},'
              '"Mountpoint":{{json .Mountpoint}},"HasOptions":{{if .Options}}true{{else}}false{{end}},'
              '"Project":{{json (index .Labels "com.docker.compose.project")}},'
              '"Volume":{{json (index .Labels "com.docker.compose.volume")}}}')
    metadata = _docker_json("volume", "inspect", "--format", volfmt, PGDATA_NAME)
    root = _docker_json("info", "--format", "{{json .DockerRootDir}}")
    origin = verify_pgdata_volume(mount, metadata, root)
    with open("/proc/self/mountinfo", "rt", encoding="utf-8") as stream:
        entries = parse_mountinfo(stream.read(1048577))
    verify_volume_origin(obj["Mounts"], origin, entries)
    verify_host_bind_identity(obj["Mounts"], verified_volume=origin)
    dev, path = mount_origin(origin, entries)
    return fingerprint([result, metadata, root, dev, str(path)])


def verify_host_bind_identity(mounts, *, verified_volume=None):
    """Detect resolved and same-inode parent/child aliases of managed sources."""
    def ancestry(path):
        return tuple((st.st_dev, st.st_ino) for st in
                     (p.stat() for p in (path, *path.parents)))
    protected = {}
    for src, _ in MOUNTS:
        require(src.resolve(strict=True) == src and src.is_dir(), "HOST_BIND_SOURCE")
        protected[str(src)] = ancestry(src)
    require(len({chain[0] for chain in protected.values()}) == len(MOUNTS), "HOST_BIND_ALIAS")
    volume_chain = None
    if verified_volume is not None:
        # If the root-only directory is visible, corroborate mountinfo with
        # inode ancestry. PermissionError does not require chmod or sudo.
        try:
            volume_chain = ancestry(verified_volume)
        except PermissionError:
            pass
    for mount in mounts:
        if mount["Type"] == "volume":
            require(verified_volume is not None and mount.get("Name") == PGDATA_NAME
                    and mount.get("Destination") == PGDATA_TARGET
                    and mount.get("Source") == str(verified_volume)
                    and mount.get("RW") is True and mount.get("Driver") == "local", "UNVERIFIED_VOLUME")
            # Root-owned Docker data is normally not traversable by ramza.
            # Its origin was checked by the daemon contract and mountinfo.
            if volume_chain is None:
                continue
            chain = volume_chain
        else:
            require(mount["Type"] == "bind", "MOUNT_TYPE")
            source = mount["Source"]
            chain = protected.get(source) or ancestry(Path(source).resolve(strict=True))
            if volume_chain is not None:
                require(chain[0] not in volume_chain and volume_chain[0] not in chain,
                        "PGDATA_INODE_ALIAS")
            if source in protected:
                continue  # docker_map already established exactly one matching target.
        require(all(chain[0] not in other and other[0] not in chain
                    for other in protected.values()), "HOST_BIND_ALIAS")


def independent_checks(admin, connections, review, started, tls):
    """Independent observer receives newly opened read-only clients from its own launcher.

    It neither acquires credentials nor publishes files. Backend PID + session start are
    correlated with the pinned cluster while all three client connections are open.
    """
    require(tx.TRANSITION_ENABLED and not ops.recovering(), "OFF")
    return _independent_checks(admin, connections, review, started, tls)


def _independent_checks(admin, connections, review, started, tls):
    from .md08_f5d_site import config_generation, hba_digest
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
