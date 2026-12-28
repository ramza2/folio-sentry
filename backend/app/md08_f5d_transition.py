"""Host-side transition only. No DSN, secrets or environment switch on import."""
from dataclasses import dataclass
from hashlib import sha256
from ipaddress import IPv4Address, IPv4Network
import re
from typing import Protocol

from .md08_f5d_acl import IDENTITY, INSTALL, REMOVE, REVOKE_GUARD, PREFLIGHT

TRANSITION_ENABLED = False
WRITER = "folio_md08_writer"


class Hold(RuntimeError):
    pass


def require(value, code):
    if value is not True:
        raise Hold(code)


def private_address(value):
    ip = IPv4Address(value)
    require(any(ip in IPv4Network(cidr) for cidr in
                ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")), "SOURCE")
    return str(ip)


def hba_rows(raw):
    """Conservative physical-line HBA subset for exact seven-rule review.

    PostgreSQL joins backslash-continued lines even inside comments. Do not
    strip comments before checking that boundary, or allow Python's broader
    whitespace/splitlines grammar to interpret a different set of records.
    Preserve the caller's original bytes; only LF/CRLF, SP and TAB are allowed
    as separators. Unknown syntax is HOLD, not normalized or repaired.
    """
    require(type(raw) is bytes, "HBA_BYTES")
    lines = raw.split(b"\n")
    rows = []
    for i, physical in enumerate(lines):
        line = physical.removesuffix(b"\r") if i < len(lines)-1 else physical
        require(all(c == 9 or (c >= 32 and c != 127) for c in line), "HBA_CONTROL")
        require(not line.rstrip(b" \t").endswith(b"\\"), "HBA_CONTINUATION")
        fields = line.split(b"#", 1)[0].split()
        if fields:
            rows.append(fields)
    return rows


@dataclass(frozen=True)
class Config:
    hba: bytes
    tls: bytes


@dataclass(frozen=True)
class Plan:
    before: Config
    source: str
    before_digest: str
    certificate_digest: str
    acl_digest: str  # reviewed installed catalog incl owners, functions, grants, triggers

    def candidate(self):
        raw = self.before.hba
        rows = hba_rows(raw)
        require(self.before.tls == b"ssl = off\n" and
                sha256(raw).hexdigest() == self.before_digest and len(rows) == 7,
                "BASELINE")
        for digest in (self.certificate_digest, self.acl_digest):
            require(bool(re.fullmatch("[0-9a-f]{64}", digest)), "PIN")
        roles = WRITER + ",folio_md08_definer"
        prefix = (f"local replication {roles} reject\nlocal all {roles} reject\n"
                  f"host replication {roles} all reject\n"
                  f"hostssl folio {WRITER} {private_address(self.source)}/32 scram-sha-256\n"
                  f"host all {roles} all reject\n")
        return Config(prefix.encode() + raw, b"ssl = on\nssl_min_protocol_version = 'TLSv1.2'\n"
                      b"ssl_cert_file = '/run/md08-tls/server.crt'\n"
                      b"ssl_key_file = '/run/md08-tls/server.key'\n")


class Site(Protocol):
    """Trusted host boundary. CAS both files under maintenance lock; fsync then reload."""
    def config_matches(self, config): ...
    def guard_acl(self, config, *, db): ...
    def maintenance(self, plan, reverse, *, config_only=False): ...
    def quiet(self): ...
    def verify_certificate_and_source(self, plan): ...
    def compare_replace_reload(self, old, new): ...
    def probe_new_connections(self, config): ...
    def catalog_digest(self, connection): ...
    def local_admin(self): ...


def _admin(db):
    db.execute("SET LOCAL lock_timeout='1s'")
    db.execute("SET LOCAL statement_timeout='5s'")
    db.execute("SET LOCAL search_path=pg_catalog,pg_temp")
    db.execute(IDENTITY)
    require(db.execute("SELECT pg_try_advisory_xact_lock(80505)").fetchone() == (True,), "BUSY")


def transition(site: Site, plan: Plan, *, reverse=False):
    require(TRANSITION_ENABLED and type(reverse) is bool, "TRANSITION_OFF")
    target = plan.candidate()
    with site.maintenance(plan, reverse):
        require(site.quiet(), "NOT_QUIET")
        if not reverse:
            with site.local_admin() as db, db.transaction():
                _admin(db)
                db.execute(PREFLIGHT)
            require(site.verify_certificate_and_source(plan), "TLS_IDENTITY")
            require(site.compare_replace_reload(plan.before, target), "TLS_APPLY")
            require(site.probe_new_connections(target), "TLS_PROBE")
        require(site.config_matches(target), "CONFIG_DRIFT")
        with site.local_admin() as db, db.transaction():
            _admin(db)
            require(site.quiet(), "NOT_QUIET")
            if reverse:
                db.execute(REVOKE_GUARD)
                require(site.catalog_digest(db) == plan.acl_digest, "ACL_DRIFT")
            else:
                db.execute(PREFLIGHT)
            site.guard_acl(target, db=db)
            for statement in REMOVE if reverse else INSTALL:
                db.execute(statement)
            db.execute(PREFLIGHT if reverse else REVOKE_GUARD)
            if not reverse:
                require(site.catalog_digest(db) == plan.acl_digest, "ACL_DRIFT")
        if reverse:
            require(site.quiet(), "NOT_QUIET")
            require(site.compare_replace_reload(target, plan.before), "TLS_REVERT")
            require(site.probe_new_connections(plan.before), "ROLLBACK_PROBE")


def rollback_config_only(site: Site, plan: Plan):
    """TLS applied but ACL install did not commit, or ACL rollback already committed."""
    require(TRANSITION_ENABLED, "TRANSITION_OFF")
    target = plan.candidate()
    with site.maintenance(plan, True, config_only=True):
        require(site.quiet(), "NOT_QUIET")
        with site.local_admin() as db, db.transaction():
            _admin(db)
            db.execute(PREFLIGHT)
        require(site.quiet(), "NOT_QUIET")
        # HBA is swapped first in either direction. Accept only exact reviewed pairs.
        variants = (target, Config(target.hba, plan.before.tls), Config(plan.before.hba, target.tls))
        matches = [config for config in variants if site.config_matches(config) is True]
        # An interrupted reverse operation may have restored both files but
        # never reached reload. A fresh rollback authorization is still required.
        if not matches and site.config_matches(plan.before) is True:
            matches.append(plan.before)
        require(len(matches) == 1, "CONFIG_DRIFT")
        require(site.compare_replace_reload(matches[0], plan.before), "TLS_REVERT")
        require(site.probe_new_connections(plan.before), "ROLLBACK_PROBE")


def lease(db, run, password):
    """Secret generated in host memory. Send only libpq's SCRAM verifier."""
    require(TRANSITION_ENABLED, "TRANSITION_OFF")
    run.validate()
    require(type(password) is bytes and len(password) >= 32, "PASSWORD")
    from psycopg import sql
    with db.transaction():
        _admin(db)
        db.execute(REVOKE_GUARD)
        require(db.execute("SELECT to_timestamp(%s) - clock_timestamp() "
                           "BETWEEN interval '1 second' AND interval '600 seconds'",
                           (run.expiry,)).fetchone() == (True,), "LEASE_EXPIRY")
        db.execute("""INSERT INTO md08_restricted.approved_window VALUES
            (true,%s,%s,%s,%s,%s,%s,%s,%s,%s,to_timestamp(%s))""", run.scope())
        verifier = db.pgconn.encrypt_password(password, WRITER.encode(), b"scram-sha-256")
        db.execute(sql.SQL("ALTER ROLE folio_md08_writer LOGIN PASSWORD {} VALID UNTIL {}")
                   .format(sql.Literal(verifier.decode()), sql.Literal(run.expiry_iso())))


def revoke(db, run):
    from .md08_f5d_ops import recovering
    require(recovering(run=run) if recovering() else TRANSITION_ENABLED, "TRANSITION_OFF")
    with db.transaction():
        _admin(db)
        rows = db.execute("""SELECT approval_id,job_id::text,attempt_id::text,instrument_key,
            instrument_id::text,target_start, target_end,window_start,window_end,
            extract(epoch from expires_at) FROM md08_restricted.approved_window FOR UPDATE""").fetchall()
        if not rows:
            db.execute(REVOKE_GUARD)
            return
        require(rows == [run.scope()], "FOREIGN_SCOPE")
        db.execute("ALTER ROLE folio_md08_writer NOLOGIN PASSWORD NULL")
    # Block new sessions before checking survivors. Never terminate an unknown backend.
    with db.transaction():
        _admin(db)
        cursor = db.execute("""DELETE FROM md08_restricted.approved_window
          WHERE approval_id=%s AND job_id=%s AND attempt_id=%s AND instrument_key=%s
          AND instrument_id=%s AND target_start=%s AND target_end=%s AND window_start=%s
          AND window_end=%s AND expires_at=to_timestamp(%s)""", run.scope())
        require(cursor.rowcount == 1, "SCOPE_DRIFT")
        db.execute(REVOKE_GUARD)


class ConfigFiles:
    """Two pre-provisioned managed files under the exclusive maintenance lock.

    Same-UID legacy files stay 0600; an explicitly reviewed split UID uses
    exactly one named, read-only POSIX ACL on each fresh inode. Never touches
    PGDATA, credentials, or the complete original postgresql.conf.
    """
    def __init__(self, hba, fragment, reload_and_wait, *, access=None):
        self.hba, self.fragment, self.reload = hba, fragment, reload_and_wait
        self.access = access

    def _policy(self):
        import os
        from .md08_f5i_access import ConfigAccess
        policy = self.access if self.access is not None else ConfigAccess(os.geteuid(), os.geteuid())
        require(isinstance(policy, ConfigAccess), "CONFIG_ACCESS_SCHEMA")
        policy.owner()
        if policy.split:
            from .md08_f5f_prepare import HBA, TLS
            require(self.hba == HBA and self.fragment == TLS, "MANAGED_PATHS")
        return policy

    def _read(self, path):
        from .md08_f5i_access import directory_fd, parent_matches, read_file
        require(path in (self.hba, self.fragment) and self.hba != self.fragment
                and self.hba.parent == self.fragment.parent, "CONFIG_PATH")
        policy = self._policy()
        with directory_fd(path.parent, policy) as fd:
            result = read_file(fd, path.name, policy)
            parent_matches(path.parent, fd, policy)
            return result

    def config_matches(self, config):
        return (self.hba != self.fragment and self._read(self.hba)[0] == config.hba
                and self._read(self.fragment)[0] == config.tls)

    def _change_enabled(self):
        return TRANSITION_ENABLED

    def _guard_change(self, expected):
        require(self._change_enabled() and self.config_matches(expected), "CONFIG_DRIFT")

    def _prepare_publication(self, path, old, new, before, staged):
        """F5N may durably bind the staged inode before the final CAS check."""
        return None

    def _record_publication(self, path, raw, info):
        """F5N may retain the published inode after rename/fsync/readback."""
        return None

    def _before_publish(self):
        """Optional final authority/deadline check before the last local CAS."""
        return None

    def _publication_guard(self, path, staged):
        # Legacy behavior remains gated/off; F5N overrides the final fence.
        from contextlib import nullcontext
        return nullcontext(lambda:None)

    def _swap(self, path, old, new, expected):
        import os
        from secrets import token_hex
        from .md08_f5i_access import (MAX_CONFIG, directory_fd, file_identity,
                                     parent_matches, read_file)
        require(self._change_enabled(), "TRANSITION_OFF")
        require(path in (self.hba, self.fragment) and self.hba != self.fragment
                and self.hba.parent == self.fragment.parent, "CONFIG_PATH")
        require(type(new) is bytes and 0 < len(new) <= MAX_CONFIG, "CONFIG_SIZE")
        policy = self._policy()
        with directory_fd(path.parent, policy) as parent:
            original, before = read_file(parent, path.name, policy)
            require(original == old, "CONFIG_CHANGED")
            name = ".md08-" + token_hex(16)
            fd = os.open(name, os.O_CREAT | os.O_EXCL | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC,
                         0o600, dir_fd=parent)
            identity = os.fstat(fd)
            try:
                require(os.write(fd, new) == len(new), "CONFIG_WRITE")
                policy.publish_new_file(fd)
                os.fsync(fd)
                after = policy.check(fd)
                require(getattr(self, "_inflight", None) is None, "CONFIG_TEMP_BUSY")
                self._inflight = name
                try:
                    self._guard_change(expected)
                finally:
                    self._inflight = None
                self._prepare_publication(path, old, new, before, after)
                with self._publication_guard(path,name) as final_check:
                    # Complete authority IO before the final local CAS. The
                    # F5N fence observes changes to BOTH sides throughout.
                    self._before_publish()
                    parent_matches(path.parent, parent, policy)
                    current, info = read_file(parent, path.name, policy)
                    staged, staged_info = read_file(parent, name, policy)
                    require(current == old and file_identity(info) == file_identity(before)
                            and staged == new and file_identity(staged_info) == file_identity(after)
                            and os.path.samestat(identity, staged_info), "CONFIG_RACE")
                    parent_matches(path.parent, parent, policy)
                    final_check()
                    os.replace(name, path.name, src_dir_fd=parent, dst_dir_fd=parent)
                os.fsync(parent)
                written, published = read_file(parent, path.name, policy)
                # rename can change ctime, but never inode identity.
                require(written == new and os.path.samestat(published, after), "CONFIG_PUBLISH")
                parent_matches(path.parent, parent, policy)
                self._record_publication(path, written, published)
            finally:
                os.close(fd)
                try:
                    found = os.stat(name, dir_fd=parent, follow_symlinks=False)
                except FileNotFoundError:
                    pass
                else:
                    # Do not unlink a foreign replacement, even on a fault.
                    if os.path.samestat(identity, found):
                        os.unlink(name, dir_fd=parent)
                        os.fsync(parent)

    def compare_replace_reload(self, old, new):
        require(self._change_enabled() and self.config_matches(old), "CONFIG_DRIFT")
        self._swap(self.hba, old.hba, new.hba, old)
        self._swap(self.fragment, old.tls, new.tls, Config(new.hba, old.tls))
        self._guard_change(new)
        return self.reload() is True
