"""Exact Linux POSIX access ACL for the three non-secret managed PG configs.

No chown, root helper, ACL command, private-key reads, or provisioning on import.
The owner can publish a new config inode; the single mapped DB UID can only
read it (and traverse/list the dedicated RO directory). Never used on PGDATA,
credentials, evidence, socket directories or keys.
"""
from contextlib import contextmanager
from dataclasses import dataclass
import errno
import os
import re
import stat
import struct

from .md08_f5d_transition import Hold, require

SCHEMA = "MD08_F5I_CONFIG_ACCESS_V1"
ACL = "system.posix_acl_access"
DEFAULT_ACL = "system.posix_acl_default"
CONFIG_NAMES = frozenset(("pg_hba.conf", "md08-tls.conf", "postgresql.conf"))
MAX_CONFIG = 1048576


def valid_uid(uid):
    return type(uid) is int and 0 < uid < 2**32-1


@dataclass(frozen=True)
class ConfigAccess:
    host_uid: int
    db_host_uid: int

    def __post_init__(self):
        require(valid_uid(self.host_uid) and valid_uid(self.db_host_uid), "CONFIG_UID_MAPPING")

    @classmethod
    def parse(cls, obj):
        require(type(obj) is dict and set(obj) == {"schema", "host_uid", "db_host_uid"}
                and obj["schema"] == SCHEMA, "CONFIG_ACCESS_SCHEMA")
        return cls(obj["host_uid"], obj["db_host_uid"])

    def record(self):
        return dict(schema=SCHEMA, host_uid=self.host_uid, db_host_uid=self.db_host_uid)

    @property
    def split(self):
        return self.host_uid != self.db_host_uid

    def mode(self, directory):
        # The POSIX group bits are the ACL *mask*, not an owning-group grant.
        return (0o750 if directory else 0o640) if self.split else (0o700 if directory else 0o600)

    def acl(self, directory):
        if not self.split:
            return None
        permission = 5 if directory else 4  # r-x / r--, never write
        undefined = 0xffffffff
        entries = ((1, 7 if directory else 6, undefined), (2, permission, self.db_host_uid),
                   (4, 0, undefined), (16, permission, undefined), (32, 0, undefined))
        return struct.pack("<I", 2) + b"".join(struct.pack("<HHI", *entry) for entry in entries)

    def describe(self):
        return dict(self.record(), directory_mode=f"{self.mode(True):04o}",
                    file_mode=f"{self.mode(False):04o}", db_directory="r-x" if self.split else "owner",
                    db_file="r--" if self.split else "owner", group_access="---", other_access="---",
                    default_acl=False, requires_readonly_bind=True, scope=sorted(CONFIG_NAMES),
                    private_key_mode="0600")

    def owner(self):
        require(os.geteuid() == self.host_uid, "CONFIG_ACCESS_OWNER")

    def check(self, fd, *, directory=False):
        self.owner()
        info = os.fstat(fd)
        require(info.st_uid == self.host_uid and
                info.st_mode == (stat.S_IFDIR if directory else stat.S_IFREG) | self.mode(directory)
                and (directory or info.st_nlink == 1), "CONFIG_ACCESS_MODE")
        require(_xattr(fd, ACL) == self.acl(directory), "CONFIG_ACCESS_ACL")
        if directory:
            require(_xattr(fd, DEFAULT_ACL) is None, "CONFIG_DEFAULT_ACL")
        return info

    def publish_new_directory(self, fd):
        """Future separate staging authorization only: never ACL an existing populated directory."""
        self.owner()
        before = os.fstat(fd)
        require(before.st_mode == stat.S_IFDIR | 0o700 and before.st_uid == self.host_uid
                and not os.listdir(fd) and _xattr(fd, ACL) is None
                and _xattr(fd, DEFAULT_ACL) is None, "CONFIG_NEW_DIRECTORY")
        self._install(fd, directory=True)
        return self.check(fd, directory=True)

    def _install(self, fd, *, directory):
        if self.split:
            try:
                os.setxattr(fd, ACL, self.acl(directory), os.XATTR_CREATE)
            except OSError as exc:
                raise Hold("CONFIG_ACL_SET") from exc

    def publish_new_file(self, fd):
        """Only a freshly created private config inode (after complete write) receives the ACL."""
        self.owner()
        before = os.fstat(fd)
        require(before.st_mode == stat.S_IFREG | 0o600 and before.st_uid == self.host_uid
                and before.st_nlink == 1 and 0 < before.st_size <= MAX_CONFIG
                and _xattr(fd, ACL) is None, "CONFIG_NEW_INODE")
        self._install(fd, directory=False)
        return self.check(fd)


def _xattr(fd, name):
    try:
        return os.getxattr(fd, name)
    except OSError as exc:
        # Unsupported/unmapped/permission errors are NOT equivalent to no ACL.
        if exc.errno == errno.ENODATA:
            return None
        raise Hold("CONFIG_ACL_UNAVAILABLE") from exc


@contextmanager
def directory_fd(path, policy):
    """No symlink or directory identity substitution; use dirfd for all child I/O."""
    require(path.is_absolute() and path.resolve(strict=True) == path, "CONFIG_ALIAS")
    fd = os.open(path, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY | os.O_CLOEXEC)
    try:
        info = policy.check(fd, directory=True)
        require(os.path.samestat(info, path.lstat()), "CONFIG_PARENT_RACE")
        yield fd
    finally:
        os.close(fd)


def parent_matches(path, fd, policy):
    info = policy.check(fd, directory=True)
    require(path.resolve(strict=True) == path and os.path.samestat(info, path.lstat()),
            "CONFIG_PARENT_RACE")


def read_file(fd, name, policy):
    require(name not in ("", ".", "..") and "/" not in name, "CONFIG_NAME")
    child = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC, dir_fd=fd)
    try:
        before = policy.check(child)
        require(0 < before.st_size <= MAX_CONFIG, "CONFIG_SIZE")
        data = bytearray()
        while len(data) <= before.st_size:
            chunk = os.read(child, min(65536, before.st_size+1-len(data)))
            if not chunk:
                break
            data.extend(chunk)
        after = policy.check(child)
        require(len(data) == before.st_size and file_identity(before) == file_identity(after)
                and file_identity(after) == file_identity(os.stat(name, dir_fd=fd, follow_symlinks=False)),
                "CONFIG_RACE")
        return bytes(data), after
    finally:
        os.close(child)


def file_identity(info):
    return (info.st_dev, info.st_ino, info.st_uid, info.st_gid, info.st_mode, info.st_nlink,
            info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def proc_status(raw):
    require(type(raw) is str and len(raw) <= 32768, "DB_PROC_STATUS")
    def field(name):
        rows = [line.split(":", 1)[1].strip() for line in raw.splitlines() if line.startswith(name+":")]
        require(len(rows) == 1, "DB_PROC_FIELDS")
        return rows[0]
    def nums(name, count=None):
        vals = field(name).split()
        require(bool(vals) and (count is None or len(vals) == count)
                and all(re.fullmatch(r"[0-9]{1,10}", v) is not None for v in vals), "DB_PROC_NUMBERS")
        return tuple(map(int, vals))
    return field("Name"), nums("Uid", 4), nums("Gid", 4), nums("NSpid")


def mapped_id(raw, value):
    """Reject ambiguity, gaps, malformed or overlapping user namespace ranges."""
    require(type(raw) is str and 0 < len(raw) <= 32768, "DB_USERNS_MAP")
    ranges = []
    for line in raw.splitlines():
        fields = line.split()
        require(len(fields) == 3 and all(re.fullmatch(r"[0-9]{1,10}", v) is not None for v in fields),
                "DB_USERNS_MAP")
        inner, outer, size = map(int, fields)
        require(size > 0 and inner+size <= 2**32 and outer+size <= 2**32, "DB_USERNS_MAP")
        require(all((inner+size <= i or i+n <= inner) and (outer+size <= o or o+n <= outer)
                    for i, o, n in ranges), "DB_USERNS_MAP")
        ranges.append((inner, outer, size))
    matches = [outer+value-inner for inner, outer, size in ranges if inner <= value < inner+size]
    require(len(matches) == 1, "DB_USERNS_MAP")
    return matches[0]


def corroborate_uid(policy, host, inside, uidmap, gidmap, pid):
    require(host[0] == inside[0] == "postgres" and host[3][0] == pid
            and host[3][-1] == inside[3][-1] == 1
            and all(len(set(a)) == 1 and valid_uid(a[0]) for a in (*host[1:3], *inside[1:3])),
            "DB_EFFECTIVE_IDENTITY")
    require(mapped_id(uidmap, inside[1][1]) == host[1][1] == policy.db_host_uid
            and mapped_id(gidmap, inside[2][1]) == host[2][1], "CONFIG_UID_MAPPING")
    return inside[1][1]
