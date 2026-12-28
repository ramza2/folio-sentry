"""MiniPC binding. Consumes externally reviewed input only; no issuance API."""
from contextlib import contextmanager, nullcontext
from dataclasses import asdict
import fcntl
import json
import os
from pathlib import Path
import subprocess
import socket
import stat
import time

from . import md08_f5d_ops as ops
from . import md08_f5f_prepare as prep
from . import md08_f5d_transition as tx
from .md08_f5d_docker import DockerSite, command
from .md08_f5d_evidence import database_rows, encode, fingerprint, ledger, progress, result
from .md08_f5d_transition import require


def pinned(path, expected):
    require(path.resolve(strict=True) == path and ops.hex64(expected), "PIN_PATH")
    ops.private(path.parent.lstat(), True)
    data = ops.read(path, limit=65536)
    require(ops.digest(data) == expected, "PIN_DRIFT")
    return data


def environment_matches(run, obj, deadline_key, deadline):
    actual = {}
    seen = set()
    for pair in obj["Config"]["Env"]:
        key, sep, value = pair.partition("=")
        require(bool(sep) and bool(key) and key not in seen, "ENV_DUPLICATE")
        seen.add(key)
        if key.startswith("FOLIOSENTRY_MD08"):
            actual[key] = value
        require(not key.startswith(("PG", "LD_", "SSL_", "OPENSSL_", "PYTHONPATH"))
                and key not in ("DATABASE_URL", "KIS_APPKEY", "KIS_APPSECRET"), "ENV_UNSAFE")
    return actual == {
        deadline_key: str(deadline), "FOLIOSENTRY_MD08_F5D_BINDING": run.uid,
        "FOLIOSENTRY_MD08_OWNER_APPROVAL_ID": run.approval,
        "FOLIOSENTRY_MD08_NEW_TOKEN_ISSUE_ALLOWED": "no",
        "FOLIOSENTRY_MD08_LONG_HISTORY_ENABLED": "yes",
        "FOLIOSENTRY_MD08_OPS_LIVE_HTTPS_APPROVED": "yes",
    }


def trusted_pin():
    return _root_pin(Path("/etc/folio-sentry/f5d-review.sha256"))


def _root_pin(path):
    # The deployment trust anchor is outside the owner's writable directories.
    require(path.resolve(strict=True) == path, "TRUST_ALIAS")
    for parent in path.parents:
        info = parent.stat()
        require(info.st_uid == 0 and not info.st_mode & 0o022, "TRUST_DIRECTORY")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        require(stat.S_ISREG(info.st_mode) and info.st_uid == 0 and info.st_nlink == 1
                and not info.st_mode & 0o022 and info.st_size in (64, 65), "TRUST_OWNER")
        raw = os.read(fd, 66)
        def signature(st):
            return (st.st_dev, st.st_ino, st.st_uid, st.st_gid, st.st_mode,
                    st.st_nlink, st.st_size, st.st_mtime_ns, st.st_ctime_ns)
        require(len(raw) == info.st_size and signature(info) == signature(os.fstat(fd))
                == signature(path.lstat()), "TRUST_RACE")
        pin = raw.decode("ascii").removesuffix("\n")
        require(ops.hex64(pin), "TRUST_FORMAT")
        return pin
    finally:
        os.close(fd)


def lock_owners(records, info):
    owners = set()
    for line in records.splitlines():
        fields = line.split()
        if fields[1:4] != ["FLOCK", "ADVISORY", "WRITE"]:
            continue
        major, minor, inode = fields[5].split(":")
        if (int(major, 16), int(minor, 16), int(inode)) == (
                os.major(info.st_dev), os.minor(info.st_dev), info.st_ino):
            owners.add(int(fields[4]))
    return owners


class MiniPC(DockerSite):
    """Trusted pin is supplied separately from the owner file and the worker."""
    def __init__(self, review_sha):
        from .md08_path_contracts import host_layout
        require(socket.gethostname().split(".")[0] == "ramzaminiserver"
                and Path.home() == Path("/home/ramza") and os.geteuid() != 0
                and Path.home().stat().st_uid == os.geteuid(), "HOST")
        self.paths = host_layout()
        self.root = Path.home()/".local/state/folio-sentry-md08-watchdog"
        self.config = Path.home()/".config/folio-sentry/f5d"
        require(ops.hex64(review_sha) and review_sha == trusted_pin(), "UNTRUSTED_REVIEW")
        self.review_sha = review_sha
        self.review = self.load_review()
        self.db_ip = tx.private_address(self.review["db_ip"])
        self.kis_ip = self.review["kis_ip"]
        self.ca_sha256 = self.review["ca_sha256"]
        self.started = False
        self.cid = None

    def load_review(self):
        data = pinned(self.config/"review.json", self.review_sha)
        review = json.loads(data)
        require(encode(review) == data and review["purpose"] == "MD08_F5D_ONE_WINDOW", "REVIEW")
        return review

    def verify_recovery_pin(self, run):
        # Revalidate under both locks. No new owner issuance, grant or worker.
        require(self.review_sha == trusted_pin() and self.review == self.load_review()
                and self.review["approval"] == run.approval
                and self.review["owner_sha256"] == run.uid, "RECOVERY_PIN")

    def owner_record(self, approval):
        require(trusted_pin() == self.review_sha and self.load_review() == self.review and approval == self.review["approval"],
                "REVIEW_CHANGED")
        return pinned(self.config/"owner.json", self.review["owner_sha256"])

    def current_binding(self):
        require(ops.ENABLED, "F5D_OFF")
        sha = subprocess.run(["/usr/bin/git", "-C", str(Path.home()/"folio-sentry"),
                              "rev-parse", "HEAD"], capture_output=True, text=True,
                             timeout=3, check=True, env={"PATH": "/usr/bin:/bin", "LC_ALL": "C",
                             "GIT_OPTIONAL_LOCKS": "0", "GIT_NO_REPLACE_OBJECTS": "1"}).stdout.strip()
        require(sha == self.review["release"], "RELEASE")
        image = self.review["image"]
        require(image.startswith("sha256:") and ops.hex64(image[7:]), "IMAGE")
        actual = command("image", "inspect", "--format", "{{.Id}}", image)
        require(actual == image, "IMAGE_DRIFT")
        pinned(self.config/"evidence.json", self.review["evidence"])
        return sha, actual, self.review["evidence"]

    def reviewed_ca(self, run):
        require(self.owner_record(run.approval) == run.encode(), "OWNER")
        return pinned(self.config/"server-ca.crt", self.ca_sha256)

    @contextmanager
    def local_admin(self):
        require(ops.ENABLED or tx.TRANSITION_ENABLED or ops.recovering(site=self), "OFF")
        import psycopg
        # Only a separately provisioned local socket. No TCP, dotenv or password fallback.
        require(not any(k.startswith("PG") for k in os.environ), "PG_ENV")
        legacy = ops.recovering(site=self) and "db_cid" not in self.review
        directory = "/var/run/postgresql" if legacy else prep.admin_socket()
        with psycopg.connect(host=directory, port=5432, user="folio", dbname="folio",
                             passfile="/dev/null", connect_timeout=3, autocommit=True,
                             options="-c statement_timeout=5000 -c search_path=pg_catalog,pg_temp") as db:
            db.execute(tx.IDENTITY)
            require(db.execute("SELECT system_identifier::text FROM pg_control_system()").fetchone()
                    == (self.review["cluster"],), "CLUSTER")
            yield db

    def priority_clear(self):
        # After launch the child owns this flock; controller + systemd remain authoritative.
        path = self.paths.kis_shared/"md06-collector.lock"
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        try:
            ops.private(os.fstat(fd))
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return True
            except BlockingIOError:
                require(self.started and ops.hex64(self.cid), "MD06_BUSY")
                info = os.fstat(fd)
                owners = lock_owners(Path("/proc/locks").read_text(), info)
                lines = command("top", self.cid, "-eo", "pid").splitlines()
                require(lines and lines[0].strip() == "PID", "PID_LIST")
                return len(owners) == 1 and owners <= {int(pid) for pid in lines[1:]}
        finally:
            os.close(fd)

    def observe_window(self, run, advanced):
        from .md08_progress_store import read_state_snapshot_readonly
        state = read_state_snapshot_readonly(self.paths.md08_progress)
        require(state is not None, "MISSING_PROGRESS")
        counts = progress(state, run, int(advanced))
        other = fingerprint({k: asdict(v) for k, v in state.instruments.items() if k != run.key})
        usage = ledger(self.paths.kis_shared/"kis-shared-state.json")
        with self.local_admin() as db, db.transaction():
            db.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            rows = database_rows(db, run)
        return dict(binding=run.uid, counts=counts, rows=rows, other=other,
                    ledger=usage, state=fingerprint(asdict(state)), observed=time.time())

    def reviewed_state_matches(self, run):
        from .md08_f5f_writer import config as writer_probe_config
        prep.prerequisites(self, run)
        writer_probe_config(self)
        prep.verify_config_access(self, key=True)
        require(not os.path.lexists(self.root/(run.uid+".writer-probe")), "WRITER_PROBE_REPLAY")
        for label in ("folio.md08.f5d", "foliosentry.md08c4b=oneshot"):
            require(not command("ps", "-aq", "--no-trunc", "--filter", "label="+label), "RESIDUAL")
        require(not os.path.lexists(self.directory(run)), "STALE_TMPFS")
        for suffix in (".intent", ".commit"):
            require(not os.path.lexists(self.paths.md08_progress/("f5d-"+run.uid+suffix)), "REPLAY")
        with self.local_admin() as db, db.transaction():
            tx._admin(db)
            db.execute(tx.REVOKE_GUARD)
            require(self.catalog_digest(db) == self.review["acl_digest"], "ACL_DRIFT")
            self.check_loaded(db)
        sample = self.observe_window(run, False)
        require(sample["state"] == self.review["state_digest"] and
                fingerprint(sample["rows"]) == self.review["rows_digest"] and
                len(sample["ledger"]["times"]) < 40, "REVIEW_STATE")
        return self.priority_clear()

    def verify_writer(self, run, directory, secret, deadline, guard):
        from .md08_f5f_writer import verify
        return verify(self, run, directory, secret, deadline, guard)

    def capture(self, run):
        require(ops.ENABLED and self.owner_record(run.approval) == run.encode(), "OWNER")
        sample = self.observe_window(run, False)
        require(sample["state"] == self.review["state_digest"] and
                fingerprint(sample["rows"]) == self.review["rows_digest"] and
                len(sample["ledger"]["times"]) < 40, "REVIEW_STATE")
        path = self.root/(run.uid+".before")
        payload = encode(sample)
        ops.once(path, payload)
        require(ops.read(path, limit=32768) == payload, "BASELINE_READBACK")

    def create_worker(self, run, deadline):
        from .md08_f5f_writer import check_record
        check_record(self, run, deadline)
        self.deadline = deadline
        self.active_run = run
        return super().create_worker(run, deadline)

    def verify_entrypoint_and_permit(self, run, obj):
        from .md08_c5c2_host_admission import ENV_HOST_DEADLINE_MONOTONIC
        return (self.owner_record(run.approval) == run.encode()
                and environment_matches(run, obj, ENV_HOST_DEADLINE_MONOTONIC, self.deadline)
                and self.current_binding() == (run.release, run.image, run.evidence))

    def start_exact(self, cid):
        from .md08_f5f_writer import check_record
        check_record(self, self.active_run, self.deadline)
        obj = self.inspect_full_id(cid)
        ops.owned(self.active_run, cid, obj)
        require(obj["State"]["Status"] == "created" and self.priority_clear()
                and time.monotonic() < self.deadline and time.time() < self.active_run.expiry,
                "PRESTART_DRIFT")
        super().start_exact(cid)
        self.cid = cid
        self.started = True

    def readback(self, run):
        prefix = self.root/run.uid
        baseline = json.loads(ops.read(prefix.with_suffix(".before"), limit=32768))
        started = os.path.lexists(prefix.with_suffix(".start"))
        terminal = prefix.with_suffix(".terminal")
        if started:
            cid = ops.read(prefix.with_suffix(".cid")).decode()
            require(ops.read(terminal) == encode([run.uid, cid, "EXIT_0", "RELAYS_OK"]), "EXIT")
        else:
            require(not os.path.lexists(terminal), "UNEXPECTED_EXIT")
        current = self.observe_window(run, started)
        return result(run, baseline, current, self.paths.md08_progress, started)

    def catalog_digest(self, db):
        return catalog_digest(db)

    def check_loaded(self, db):
        require(db.execute("""SELECT current_setting('ssl')='on',
            NOT EXISTS(SELECT FROM pg_settings WHERE pending_restart),
            NOT EXISTS(SELECT FROM pg_hba_file_rules WHERE error IS NOT NULL),
            (SELECT count(*) FROM pg_hba_file_rules)=12,
            current_setting('ssl_cert_file')='/run/md08-tls/server.crt'
            AND current_setting('ssl_key_file')='/run/md08-tls/server.key'
            AND current_setting('ssl_min_protocol_version') IN ('TLSv1.2','TLSv1.3')""").fetchone()
                == (True, True, True, True, True), "TLS_HBA")
        require(hba_digest(db) == self.review["hba_digest"], "HBA_DRIFT")
        # A file parse alone cannot establish which policy new connections observe.
        generation = config_generation(db)
        proof = json.loads(pinned(self.config/"connections.json", self.review["connections_sha256"]))
        loaded = reload_epoch(db)
        prep.connection_receipt(proof, self.review, generation, self.review["hba_digest"],
                                True, loaded, time.time())
        verify_peer(self.db_ip, self.review["source"], self.reviewed_ca_for_probe(),
                    self.review["leaf_sha256"])

    def reviewed_ca_for_probe(self):
        return pinned(self.config/"server-ca.crt", self.ca_sha256)


CATALOG_SQL = """
      SELECT kind, name, material FROM (
        SELECT 'role' kind, rolname::text AS name,
          jsonb_build_array(rolsuper,rolinherit,rolcreaterole,rolcreatedb,rolcanlogin,
            rolreplication,rolbypassrls,rolconnlimit,rolconfig)::text AS material
          FROM pg_roles WHERE rolname IN ('folio_md08_writer','folio_md08_definer')
        UNION ALL SELECT 'schema',nspname::text,
          jsonb_build_array(pg_get_userbyid(nspowner),nspacl)::text FROM pg_namespace
          WHERE nspname IN ('public','md08_restricted')
        UNION ALL SELECT 'function',p.oid::regprocedure::text,
          jsonb_build_array(pg_get_userbyid(p.proowner),p.proacl,pg_get_functiondef(p.oid))::text
          FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
          WHERE n.nspname='md08_restricted' OR p.oid IN
          ('public.folio_md04c4_block_reference_mutation()'::regprocedure,
           'public.folio_md06_block_conflict_mutation()'::regprocedure)
        UNION ALL SELECT 'trigger',tgrelid::regclass::text||'.'||tgname,
          jsonb_build_array(tgenabled,pg_get_triggerdef(oid))::text FROM pg_trigger
          WHERE NOT tgisinternal AND tgrelid IN
            (SELECT oid FROM pg_class WHERE relnamespace='public'::regnamespace)
        UNION ALL SELECT 'relation',c.oid::regclass::text,
          jsonb_build_array(pg_get_userbyid(c.relowner),c.relacl,c.relrowsecurity)::text
          FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
          WHERE n.nspname IN ('public','md08_restricted')
        UNION ALL SELECT 'column',attrelid::regclass::text||'.'||attname,
          jsonb_build_array(attacl,format_type(atttypid,atttypmod),attnotnull)::text
          FROM pg_attribute WHERE attnum>0 AND NOT attisdropped AND attrelid IN
          (SELECT c.oid FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace
           WHERE n.nspname IN ('public','md08_restricted'))
        UNION ALL SELECT 'constraint',conname::text,pg_get_constraintdef(c.oid)
          FROM pg_constraint c JOIN pg_namespace n ON n.oid=c.connamespace
          WHERE n.nspname='md08_restricted'
        UNION ALL SELECT 'database',datname::text,datacl::text FROM pg_database WHERE datname='folio'
      ) s ORDER BY kind COLLATE "C",name COLLATE "C",material COLLATE "C"
    """


def catalog_digest(db):
    # Stable object identity; absent restricted schema is a valid pre-install state.
    # Preserve the pre-existing installed row ordering and serialization.
    rows = db.execute(CATALOG_SQL).fetchall()
    require(bool(rows), "CATALOG_EMPTY")
    require(len(rows) <= 8192 and len(encode(rows)) <= 2097152, "CATALOG_LIMIT")
    return fingerprint(rows)


def hba_digest(db):
    rows = db.execute("""SELECT type,database,user_name,address,netmask,auth_method,options
                        FROM pg_hba_file_rules ORDER BY rule_number""").fetchall()
    return fingerprint(rows)


def verify_probes(proof, cluster, generation, hba, tls):
    required = {"backend", "md06", "backup"}
    if tls:
        required.update(("writer_tls", "plaintext_denied", "wrong_source_denied",
                         "replication_denied", "wrong_ca_denied"))
    require(proof["cluster"] == cluster and proof["generation"] == generation
            and proof["hba"] == hba and proof["tls"] is tls
            and all(proof["checks"].get(k) is True for k in required), "CONNECTION_PROBES")


def verify_peer(address, source, ca, leaf):
    """PostgreSQL SSLRequest only. No user, credentials or startup packet."""
    require(tx.TRANSITION_ENABLED, "TLS_OFF")
    return _verify_peer(address, source, ca, leaf)


def _verify_peer(address, source, ca, leaf, *, timeout=lambda seconds: seconds):
    require(ops.hex64(leaf), "TLS_PIN")
    import ssl
    import struct
    context = ssl.create_default_context(cadata=ca.decode("ascii"))
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(timeout(3))
        sock.connect((tx.private_address(address), 5432))
        require(sock.getsockname()[0] == tx.private_address(source), "RELAY_SOURCE")
        sock.settimeout(timeout(3))
        sock.sendall(struct.pack("!II", 8, 80877103))
        sock.settimeout(timeout(3))
        require(sock.recv(1) == b"S", "SSL_REFUSED")
        sock.settimeout(timeout(3))
        with context.wrap_socket(sock, server_hostname="md08-db.internal") as tls:
            require(ops.digest(tls.getpeercert(binary_form=True)) == leaf, "CERT_PIN")


def supervise_reviewed(review_sha, *, recover=False):
    """Exact reviewed document, or the retained pending document for recovery."""
    require(type(recover) is bool and (ops.ENABLED or recover), "F5D_OFF")
    from .md08_f5d_host import SupervisorHost
    site = MiniPC(review_sha)
    raw = (ops.read(site.root/"pending.json") if recover
           else site.owner_record(site.review["approval"]))
    run = ops.Run(**json.loads(raw))
    require(raw == run.encode() and ops.digest(raw) == site.review["owner_sha256"], "BINDING")
    return ops.supervise(SupervisorHost(site), run, recover=recover)


def reload_epoch(db):
    row = db.execute("SELECT extract(epoch FROM pg_conf_load_time())::float8").fetchone()
    require(type(row[0]) in (int, float) and row[0] > 0, "RELOAD_EPOCH")
    return row[0]


def config_generation(db):
    # Both file contents, timestamps and the observed reload must agree.
    row = db.execute("""SELECT extract(epoch FROM pg_postmaster_start_time())::text,
        extract(epoch FROM (pg_stat_file(current_setting('hba_file'))).modification)::text,
        pg_conf_load_time() >= (pg_stat_file(current_setting('hba_file'))).modification
        AND pg_conf_load_time() >= (pg_stat_file(%s)).modification,
        extract(epoch FROM (pg_stat_file(%s)).modification)::text,
        encode(sha256(pg_read_binary_file(current_setting('hba_file'),0,1048577)),'hex'),
        encode(sha256(pg_read_binary_file(%s,0,1048577)),'hex'),
        extract(epoch FROM pg_conf_load_time())::text
        """, (str(prep.TLS), str(prep.TLS), str(prep.TLS))).fetchone()
    require(row[2] is True, "HBA_NOT_LOADED")
    require(len(row) == 7 and ops.hex64(row[4]) and ops.hex64(row[5]), "GENERATION")
    return fingerprint([*row[:2], *row[3:]])

def loaded_metadata(db):
    """R2: one statement for all three existing loaded HBA/TLS observations.
    Identical fingerprint inputs; no omitted rows, NULL conversion or sorting
    change. Independent readbacks are still required at the existing boundaries.
    """
    row = db.execute("""SELECT extract(epoch FROM pg_postmaster_start_time())::text,
        extract(epoch FROM (pg_stat_file(current_setting('hba_file'))).modification)::text,
        pg_conf_load_time() >= (pg_stat_file(current_setting('hba_file'))).modification
        AND pg_conf_load_time() >= (pg_stat_file(%s)).modification,
        extract(epoch FROM (pg_stat_file(%s)).modification)::text,
        encode(sha256(pg_read_binary_file(current_setting('hba_file'),0,1048577)),'hex'),
        encode(sha256(pg_read_binary_file(%s,0,1048577)),'hex'),
        extract(epoch FROM pg_conf_load_time())::text,
        (SELECT json_agg(json_build_array(type,database,user_name,address,netmask,auth_method,options)
                         ORDER BY rule_number) FROM pg_hba_file_rules),
        extract(epoch FROM pg_conf_load_time())::float8
        """, (str(prep.TLS),str(prep.TLS),str(prep.TLS))).fetchone()
    require(type(row) is tuple and len(row) == 9 and row[2] is True
            and ops.hex64(row[4]) and ops.hex64(row[5]), "DB_R2_LOADED_GENERATION")
    require(type(row[7]) is list and len(row[7]) > 0
            and all(type(r) is list and len(r) == 7 for r in row[7])
            and type(row[8]) in (int,float) and row[8] > 0, "DB_R2_LOADED_HBA")
    return fingerprint([*row[:2], *row[3:7]]), fingerprint(row[7]), row[8]



class MaintenanceSite(tx.ConfigFiles):
    """Config helper for pre-provisioned files only. No implicit copy or restart."""
    def __init__(self, machine):
        self.machine = machine
        self.review = machine.review["transition"]
        super().__init__(Path(self.review["hba_path"]), Path(self.review["tls_include"]), self.reload_pg)
        self._observation = None
        self._sql_generation = None

    @contextmanager
    def local_admin(self):
        with self.machine.local_admin() as db:
            if self._observation is not None:
                generation = prep.sql_postmaster_generation(db, self.machine.review["cluster"])
                if self._sql_generation is None:
                    self._sql_generation = generation
                require(generation == self._sql_generation, "DB_SQL_GENERATION_DRIFT")
            yield db

    def _check_sql_generation(self, db):
        if self._observation is not None:
            require(self._sql_generation is not None and
                    prep.sql_postmaster_generation(db, self.machine.review["cluster"]) ==
                    self._sql_generation, "DB_SQL_GENERATION_DRIFT")

    def _check_process_generation(self):
        require(self._observation is not None and
                prep.database_generation(self.machine, self.access) ==
                self._observation.generation, "DB_GENERATION_DRIFT")

    def catalog_digest(self, db):
        return catalog_digest(db)

    def quiet(self):
        from .md08_f5d_host import system_schedule
        units, jobs = system_schedule()
        require(self.machine.priority_clear() and self.machine.review_sha == trusted_pin()
                and self.machine.load_review() == self.machine.review, "MAINTENANCE_DRIFT")
        now = time.time()
        ops.quiet(units, jobs, now)
        return type(self.review["expires"]) is int and self.review["expires"] > now

    def _guard_change(self, expected, *, db=None):
        require(getattr(self, "_active", False) and self._change_enabled(), "NO_MAINTENANCE")
        require(not os.path.lexists(self.machine.root/"pending.json"), "PENDING")
        require(self.quiet(), "NOT_QUIET")
        if self.hba == prep.HBA:
            require(self._observation is not None, "NO_DB_GENERATION")
            observed = prep.verify_config_access(self.machine, key=self.review["action"] == "install",
                                                 inflight=getattr(self, "_inflight", None),
                                                 expected=expected)
            require(observed.binding == self._observation.binding, "CONFIG_ACCESS_DRIFT")
            # For ACL/reload use the very connection which will mutate the DB.
            with (self.local_admin() if db is None else nullcontext(db)) as connection:
                self._check_sql_generation(connection)
                prep.mapped_bytes(connection, expected)
                self._check_process_generation()
                require(self.quiet() and not os.path.lexists(self.machine.root/"pending.json"), "LAST_GUARD")
                super()._guard_change(expected)
                self._check_sql_generation(connection)
        else:
            super()._guard_change(expected)

    def guard_acl(self, expected, *, db):
        self._guard_change(expected, db=db)

    def compare_replace_reload(self, old, new):
        require(getattr(self, "_active", False) and new == self._target, "TRANSITION_TARGET")
        return super().compare_replace_reload(old, new)

    @contextmanager
    def maintenance(self, plan, reverse, *, config_only=False):
        require(tx.TRANSITION_ENABLED and self.machine.review_sha == trusted_pin(), "TRANSITION_OFF")
        prep.bootstrap(plan)
        prep.dedicated_environment()
        require(self.hba == prep.HBA and self.fragment == prep.TLS, "MANAGED_PATHS")
        require(type(reverse) is bool and type(config_only) is bool
                and (reverse or not config_only), "TRANSITION_ACTION")
        action = "rollback_config_only" if config_only else ("rollback" if reverse else "install")
        require(self.review["action"] == action and self.review["before"] == plan.before_digest
                and self.review["source"] == plan.source and self.review["acl"] == plan.acl_digest
                and self.review["certificate"] == plan.certificate_digest
                and self.review["expires"] > time.time(), "TRANSITION_SCOPE")
        root = self.machine.root
        with ops.locked(root), ops.locked(self.machine.paths.md08_progress):
            require(not os.path.lexists(root/"pending.json"), "PENDING")
            prep.staged_review(self.machine, plan, reverse)
            require(self._observation is None and self._sql_generation is None, "MAINTENANCE_BUSY")
            try:
                self._observation = prep.verify_config_access(self.machine, key=not reverse)
                self.access = self._observation.policy
                with self.local_admin() as db, db.transaction():
                    tx._admin(db)
                    current = tx.Config(self._read(self.hba)[0], self._read(self.fragment)[0])
                    require(current == self._observation.config, "CONFIG_PAIR_DRIFT")
                    prep.transition_precheck(db, plan, current, action, self.catalog_digest)
                    prep.mapped_bytes(db, current)
                    require(db.execute("""SELECT current_setting('hba_file'),
                          EXISTS(SELECT FROM pg_file_settings WHERE sourcefile=%s AND name='ssl'),
                          NOT EXISTS(SELECT FROM pg_file_settings WHERE error IS NOT NULL)""",
                          (str(self.fragment),)).fetchone() == (str(self.hba), True, True), "CONFIG_PATH")
                    if not reverse:
                        require(self.verify_certificate_and_source(plan), "PRE_SPEND_TLS")
                    require(self.quiet() and not os.path.lexists(root/"pending.json"), "PRIORITY")
                    require(self.config_matches(current), "CONFIG_DRIFT")
                    prep.mapped_bytes(db, current)
                    prep.transition_precheck(db, plan, current, action, self.catalog_digest)
                    final = prep.verify_config_access(self.machine, key=not reverse, expected=current)
                    require(final == self._observation, "CONFIG_ACCESS_DRIFT")
                    # The slow access/key/mount checks are not a substitute for
                    # final byte, SQL ACL and rollback preconditions.
                    require(self.config_matches(current), "CONFIG_DRIFT")
                    prep.mapped_bytes(db, current)
                    prep.transition_precheck(db, plan, current, action, self.catalog_digest)
                    self._check_process_generation()
                    require(self.quiet() and not os.path.lexists(root/"pending.json"), "PRIORITY")
                    require(self.config_matches(current), "CONFIG_DRIFT")
                    self._check_sql_generation(db)
                    self.transition_started = time.time()
                    ops.once(root/("transition-"+self.machine.review_sha), action.encode())
                self._target = plan.before if reverse else plan.candidate()
                self._active = True
                yield
            finally:
                self._active = False
                self._target = None
                self.access = None
                self._observation = None
                self._sql_generation = None

    def verify_certificate_and_source(self, plan):
        raw = pinned(self.machine.config/"server.crt", plan.certificate_digest)
        with self.local_admin() as db:
            prep.certificate(self.machine.reviewed_ca_for_probe(), raw,
                             self.machine.review["leaf_sha256"], db)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect((self.machine.db_ip, 5432))
            return sock.getsockname()[0] == plan.source == self.machine.review["source"]

    def reload_pg(self):
        require(self._change_enabled() and getattr(self, "_active", False), "TRANSITION_OFF")
        with self.local_admin() as db:
            before = db.execute("SELECT pg_conf_load_time()").fetchone()[0]
            self._guard_change(self._target, db=db)
            require(db.execute("SELECT pg_reload_conf()").fetchone() == (True,), "RELOAD")
            deadline = time.monotonic()+5
            while time.monotonic() < deadline:
                if db.execute("SELECT pg_conf_load_time() > %s", (before,)).fetchone() == (True,):
                    if self._observation is not None:
                        self._check_process_generation()
                        self._check_sql_generation(db)
                    return True
                time.sleep(.1)
        return False

    def probe_new_connections(self, config):
        tls = config.tls != b"ssl = off\n"
        require(self.config_matches(config), "CONFIG_DRIFT")
        with self.local_admin() as db:
            if self._observation is not None:
                self._guard_change(config, db=db)
            row = db.execute("""SELECT current_setting('ssl')='on',
                NOT EXISTS(SELECT FROM pg_settings WHERE pending_restart),
                NOT EXISTS(SELECT FROM pg_hba_file_rules WHERE error IS NOT NULL),
                current_setting('ssl')='off' OR
                (current_setting('ssl_cert_file')='/run/md08-tls/server.crt'
                 AND current_setting('ssl_key_file')='/run/md08-tls/server.key'
                 AND current_setting('ssl_min_protocol_version') IN ('TLSv1.2','TLSv1.3'))""").fetchone()
            require(row == (tls, True, True, True), "RELOAD_STATE")
            prep.mapped_bytes(db, config)
            generation, hba = config_generation(db), hba_digest(db)
            loaded = reload_epoch(db)
        if tls:
            verify_peer(self.machine.db_ip, self.review["source"], self.machine.reviewed_ca_for_probe(),
                        self.machine.review["leaf_sha256"])
        # Independent probe service must attest fresh app/MD06/backup connections.
        # Writer remains NOLOGIN until the individual run lease. Only service proofs here.
        deadline = time.monotonic()+5
        while True:
            try:
                proof = read_probe(self.machine.review_sha)
                break
            except FileNotFoundError:
                require(time.monotonic() < deadline, "PROBE_MISSING")
                time.sleep(.1)
        prep.connection_receipt(proof, self.machine.review, generation, hba, tls, loaded,
                                time.time(), transition_start=self.transition_started)
        with self.local_admin() as db:
            prep.mapped_bytes(db, config)
            require(config_generation(db) == generation and reload_epoch(db) == loaded,
                    "PROBE_DRIFT")
            if self._observation is not None:
                self._guard_change(config, db=db)
        return True


def read_probe(review_sha):
    path = Path("/run/folio-sentry")/(review_sha+".probe")
    require(path.resolve(strict=True) == path and path.parent.stat().st_uid == 0
            and not path.parent.stat().st_mode & 0o022, "PROBE_PARENT")
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        st = os.fstat(fd)
        require(stat.S_ISREG(st.st_mode) and st.st_uid == 0 and st.st_nlink == 1
                and not st.st_mode & 0o022 and 0 < st.st_size <= 8192, "PROBE_OWNER")
        return json.loads(os.read(fd, 8193))
    finally:
        os.close(fd)
