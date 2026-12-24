"""F5N-R1-R2: per-attempt config publication and reload ownership.

No recovery entrypoint, writes only new exclusive receipts in the held attempt.
Unknown/partial receipt state never authorizes an additional reload or rename.
"""
import math
import os

from . import md08_f5d_ops as ops
from . import md08_f5n_safety as safety
from .md08_f5d_evidence import encode, fingerprint
from .md08_f5d_transition import Hold, require
from .md08_f5i_access import file_identity

FILES = {"pg_hba.conf": "hba", "md08-tls.conf": "tls"}
ALL_FILES = frozenset((*FILES, "postgresql.conf"))


def slot(phase, kind, action):
    require(phase in ("forward", "inverse") and kind in ("hba", "tls", "reload")
            and action in ("intent", "receipt"), "DB_CONFIG_SLOT")
    return f"f5n-db-transition.config-{phase}-{kind}-{action}.json"


RECORDS = tuple(slot(p, k, a) for p in ("forward", "inverse")
                for k in ("hba", "tls", "reload") for a in ("intent", "receipt"))


def read_record(root, name):
    """Stable private, no-follow/no-atime read with the original inode signature."""
    fd = safety._directory(root)
    try:
        return safety._file(fd, name, 65536)
    finally:
        os.close(fd)


def state(raw, info):
    return (ops.digest(raw), file_identity(info))


def snapshot(files, inflight=None):
    directory, rows = files
    items = {name: (digest, identity) for name, digest, identity in rows}
    require(len(items) == len(rows) and set(items) ==
            (ALL_FILES | ({inflight} if inflight is not None else set())), "DB_CONFIG_FILE_SET")
    require(len(directory) == 9 and all(ops.hex64(v[0]) and len(v[1]) == 9
            for v in items.values()), "DB_CONFIG_IDENTITY")
    if inflight is not None:
        del items[inflight]
    # Temp creation / rename changes directory mtime/ctime/size. Preserve the
    # actual directory inode, owner, mode and link count, and EVERY file identity.
    return directory[:6], items


class ConfigOwnership:
    def __init__(self, root, binding, files, epoch, generation):
        require(type(epoch) in (float, int) and math.isfinite(epoch) and epoch > 0
                and ops.hex64(generation), "DB_CONFIG_BASE_GENERATION")
        self.root, self.binding = root, binding
        self.directory, self.files = snapshot(files)
        self.baseline = dict(self.files)
        self.loaded_files = dict(self.files)
        self.epoch, self.generation = epoch, generation
        self.baseline_load = (epoch, generation)
        self.phase = None
        self.records = {}
        self.intents = {}
        self.pending_reload = None
        self.verify_records()

    def verify_records(self):
        for name in RECORDS:
            if name in self.records:
                try:
                    matches = read_record(self.root, name) == self.records[name]
                except (OSError, Hold):
                    matches = False
                require(matches, "DB_CONFIG_RECORD_DRIFT")
            else:
                require(not os.path.lexists(self.root/name), "DB_CONFIG_FOREIGN_RECORD")

    def _write(self, name, payload):
        self.verify_records()
        require(name in RECORDS and name not in self.records, "DB_CONFIG_RECORD_REPLAY")
        raw = encode({"binding": self.binding, "phase": self.phase, **payload})
        ops.once(self.root/name, raw)
        actual = read_record(self.root, name)
        require(actual[0] == raw, "DB_CONFIG_RECORD_DRIFT")
        self.records[name] = actual

    def enter(self, phase):
        require((phase == "forward" and self.phase is None) or
                (phase == "inverse" and self.phase == "forward"), "DB_CONFIG_PHASE")
        self.verify_records()
        require(self.pending_reload is None, "DB_RELOAD_UNCERTAIN")
        self.phase = phase

    def verify_snapshot(self, files, inflight=None):
        self.verify_records()
        directory, actual = snapshot(files, inflight)
        require(directory == self.directory and actual == self.files, "DB_CONFIG_OWNER_DRIFT")

    def verify_load(self, epoch, generation=None, *, pending=False):
        self.verify_records()
        if pending:
            require(self.pending_reload is not None and epoch > self.epoch, "DB_RELOAD_UNCERTAIN")
            return
        require(self.pending_reload is None and epoch == self.epoch, "DB_RELOAD_GENERATION_DRIFT")
        if self.files == self.loaded_files:
            require(generation == self.generation, "DB_CONFIG_LOADED_DRIFT")

    def load_dirty(self):
        return self.files != self.loaded_files

    def no_mutation(self):
        return (not self.load_dirty() and self.files == self.baseline
                and (self.epoch, self.generation) == self.baseline_load)

    def loaded_seal(self):
        """The exact forward publication/reload receipts required by ACL SQL."""
        self.verify_records()
        require(self.pending_reload is None and not self.load_dirty()
                and self.files != self.baseline
                and slot("forward", "reload", "receipt") in self.records
                and all(slot("forward", kind, "receipt") in self.records
                        for kind in FILES.values()), "DB_CONFIG_NOT_LOADED_OWNED")
        return fingerprint({"directory": self.directory, "files": self.files,
            "load": self._load_binding(),
            "records": {name: (ops.digest(raw), identity)
                        for name, (raw, identity) in self.records.items()}})

    def _load_binding(self):
        return {"epoch": self.epoch, "generation": self.generation,
                "files": fingerprint(self.loaded_files)}

    def prepare(self, name, old, new, before, staged):
        require(name in FILES and self.phase in ("forward", "inverse")
                and self.pending_reload is None and old != new, "DB_CONFIG_INTENT_STATE")
        key = (self.phase, name)
        prior, candidate = state(old, before), state(new, staged)
        require(key not in self.intents and self.files[name] == prior
                and prior[1][:2] != candidate[1][:2], "DB_CONFIG_OWNER_DRIFT")
        if self.phase == "inverse":
            # Only an actual forward publication (not an unchanged file, and
            # not mere byte equality) may be replaced during inverse.
            require(slot("forward", FILES[name], "receipt") in self.records
                    and prior != self.baseline[name]
                    and candidate[0] == self.baseline[name][0], "DB_CONFIG_INVERSE_NOT_OWNED")
        intent = {"file": name, "directory": self.directory, "old": prior,
                  "staged": candidate, "prior_load": self._load_binding(),
                  "pair": fingerprint(self.files)}
        self._write(slot(self.phase, FILES[name], "intent"), intent)
        self.intents[key] = intent

    def published(self, name, raw, info):
        key = (self.phase, name)
        require(key in self.intents, "DB_CONFIG_NO_INTENT")
        intent = self.intents[key]
        actual = state(raw, info)
        # Rename changes ctime. Every other field must still be the staged
        # inode, including size, mtime, owner, mode, and single link.
        require(self.files[name] == intent["old"] and actual[0] == intent["staged"][0]
                and actual[1][:-1] == intent["staged"][1][:-1], "DB_CONFIG_PUBLISH_OWNER")
        self._write(slot(self.phase, FILES[name], "receipt"),
                    {"intent": fingerprint(intent), "file": name, "published": actual,
                     "prior_load": self._load_binding()})
        self.files[name] = actual

    def start_reload(self):
        require(self.pending_reload is None and self.load_dirty(), "DB_RELOAD_INTENT_STATE")
        intent = {"before": self._load_binding(), "files": fingerprint(self.files),
                  "directory": self.directory}
        self._write(slot(self.phase, "reload", "intent"), intent)
        # Intentionally fail closed even if a crash/timeout occurred before the
        # signal was actually sent: an outstanding intent is not a receipt.
        self.pending_reload = intent

    def finish_reload(self, epoch, generation):
        intent = self.pending_reload
        require(intent is not None and type(epoch) in (int, float)
                and math.isfinite(epoch) and epoch > self.epoch and ops.hex64(generation)
                and intent["files"] == fingerprint(self.files), "DB_RELOAD_UNCERTAIN")
        self._write(slot(self.phase, "reload", "receipt"),
                    {"intent": fingerprint(intent), "epoch": epoch,
                     "generation": generation, "files": fingerprint(self.files)})
        self.epoch, self.generation = epoch, generation
        self.loaded_files = dict(self.files)
        self.pending_reload = None
