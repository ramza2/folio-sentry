"""Linux observation fence for a local, already locked F5N critical section.

No file changes, no new locks, no recovery or authorization. Keep directory
descriptors open and collect inotify mutation events from BEFORE the final
validation until immediately before publication/acceptance. Fail closed if
the watch cannot be established or the queue/identity is uncertain.
"""
from contextlib import contextmanager, ExitStack
import ctypes
import os
from pathlib import Path
import stat
import struct

from .md08_f5d_transition import Hold, require

# Linux inotify ABI. Observe mutation, not reads/open/close-without-write.
_MUTATIONS = (0x2 | 0x4 | 0x8 | 0x40 | 0x80 | 0x100 | 0x200 |
              0x400 | 0x800)  # MODIFY, ATTRIB, CLOSE_WRITE, MOVED*, CREATE, DELETE, *SELF
_FATAL = 0x2000 | 0x4000 | 0x8000  # UNMOUNT, Q_OVERFLOW, IGNORED
_ONLYDIR = 0x01000000
_EVENT = struct.Struct("iIII")
_CAP = 65536
_MAX_READS = 4


def identity(info):
    return (info.st_dev,info.st_ino,info.st_uid,info.st_gid,info.st_mode,
            info.st_nlink,info.st_size,info.st_mtime_ns,info.st_ctime_ns)


def _directory_identity(info):
    # Normal file changes may change directory mtime and size; those are
    # covered by name-filtered events. Preserve the underlying directory.
    return identity(info)[:6]


def _watches(paths, directories):
    result={}
    for path in paths:
        path=Path(path)
        require(path.is_absolute() and path.name not in ("",".",".."),"DB_R6_FENCE_PATH")
        result.setdefault(path.parent,set()).add(os.fsencode(path.name))
    for directory in directories:
        result[Path(directory)]=None  # all children in this directory
    require(0<len(result)<=20,"DB_R6_FENCE_SCOPE")
    return result


@contextmanager
def _watch(paths=(), directories=(), *, guard=lambda:None, continuous=False):
    """Yield a one-shot final check. Call it immediately before acceptance
    or rename, while the existing exclusive run locks are still retained.
    A watch is NOT an atomic multi-file CAS against arbitrary root/kernel IO.
    """
    watchers=_watches(paths,directories)
    try:
        libc=ctypes.CDLL(None,use_errno=True)
        init=libc.inotify_init1
        init.argtypes=[ctypes.c_int];init.restype=ctypes.c_int
        add=libc.inotify_add_watch
        add.argtypes=[ctypes.c_int,ctypes.c_char_p,ctypes.c_uint32]
        add.restype=ctypes.c_int
    except (AttributeError,OSError) as exc:
        raise Hold("DB_R6_FENCE_UNAVAILABLE") from exc
    guard()
    with ExitStack() as stack:
        fd=init(os.O_CLOEXEC|os.O_NONBLOCK)
        require(fd>=0,"DB_R6_FENCE_UNAVAILABLE")
        stack.callback(os.close,fd)
        watched={}
        for path,names in watchers.items():
            guard()
            require(path.is_absolute() and path.resolve(strict=True)==path,"DB_R6_FENCE_PATH")
            directory=os.open(path,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW|os.O_CLOEXEC)
            stack.callback(os.close,directory)
            original=_directory_identity(os.fstat(directory))
            require(stat.S_ISDIR(os.fstat(directory).st_mode) and
                    _directory_identity(path.lstat())==original,"DB_R6_FENCE_DIRECTORY")
            # Bind to the open directory inode rather than a replaceable
            # pathname at watch registration.
            wd=add(fd,os.fsencode("/proc/self/fd/"+str(directory)),_MUTATIONS|_ONLYDIR)
            require(wd>=0 and wd not in watched,"DB_R6_FENCE_REGISTER")
            watched[wd]=(path,directory,original,names)
            require(path.resolve(strict=True)==path and _directory_identity(path.lstat())==original,
                    "DB_R6_FENCE_DIRECTORY")
        used=False
        def drain():
            guard()
            for path,directory,original,_ in watched.values():
                require(path.resolve(strict=True)==path and
                        _directory_identity(path.lstat())==original==
                        _directory_identity(os.fstat(directory)),"DB_R6_FENCE_DIRECTORY")
            # No filesystem reads or slow checks after the queue is drained.
            guard()
            for _ in range(_MAX_READS):
                try:
                    raw=os.read(fd,_CAP)
                except BlockingIOError:
                    guard()
                    return True
                require(bool(raw),"DB_R6_FENCE_QUEUE")
                off=0
                while off<len(raw):
                    require(len(raw)-off>=_EVENT.size,"DB_R6_FENCE_QUEUE")
                    wd,mask,_,size=_EVENT.unpack_from(raw,off)
                    off+=_EVENT.size
                    require(size<=len(raw)-off and not mask&_FATAL and wd in watched,
                            "DB_R6_FENCE_QUEUE")
                    name=raw[off:off+size].split(b"\0",1)[0]
                    off+=size
                    names=watched[wd][3]
                    require(bool(name) and names is not None and name not in names,
                            "DB_R6_FENCE_MUTATION")
                guard()
            # Do not accept a queue we could not fully drain.
            raise Hold("DB_R6_FENCE_QUEUE")
        def check():
            nonlocal used
            require(not used,"DB_R6_FENCE_REUSE")
            # Sticky failure: even a caller catching the first exception
            # cannot resume a broken continuous observation.
            used=True
            result=drain()
            if continuous:
                used=False
            return result
        yield check


@contextmanager
def watch(paths=(), directories=(), *, guard=lambda:None):
    """Existing single-use production fence; preserve its contract."""
    with _watch(paths,directories,guard=guard) as check:
        yield check


@contextmanager
def watch_continuous(paths=(), directories=(), *, guard=lambda:None):
    """Lab run-wide fence. Never re-register/reset after an observed change.

    All checks drain the same kernel queue, including changes restored to the
    original bytes. An exception permanently poisons this watch.
    """
    with _watch(paths,directories,guard=guard,continuous=True) as check:
        yield check
