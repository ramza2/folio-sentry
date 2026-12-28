"""R7 read-only identity and byte binding for the six MD06 originals.

This module does not acquire a new lock, refresh sources or publish anything.
Call under the R7 directory-change fence and existing MD06 execution locks.
"""
import os
import stat

from . import md08_f5n_fence as fence, md08_f5d_ops as ops
from . import md08_md06_ops_refresh as link
from .md08_c4b_oneshot import MAX_OBS_BYTES
from .md08_md06_fs_contract import private_mode, validate_private_dir_0700
from .md08_md06_observation_writer import HOST_OBSERVATION_FILENAME
from .md08_md06_ro_projection import (GENERATION_NAME, REQUIRED_NAMES, MAX_FILE_BYTES,
                                       MAX_GENERATION_AGE)
from .md08_f5n_measured import projection_manifest
from .md08_f5d_transition import Hold, require


def shared_paths(directory):
    return (directory/HOST_OBSERVATION_FILENAME,directory/link.OPS_LINK_FILENAME)


def _paths(projection_dir,kis_shared_dir):
    return {p.name:p for p in (*[projection_dir/name for name in
                 (GENERATION_NAME,*REQUIRED_NAMES)],*shared_paths(kis_shared_dir))}


def _scope(projection_dir,kis_shared_dir):
    for path in (projection_dir,kis_shared_dir):
        require(path.resolve(strict=True)==path,"DB_R7_SOURCE_PATH")
        validate_private_dir_0700(path)
    expected={GENERATION_NAME,*REQUIRED_NAMES}
    with os.scandir(projection_dir) as entries:
        for entry in entries:
            require(entry.name in expected,"DB_R7_PROJECTION_SET")
            expected.remove(entry.name)
    require(not expected,"DB_R7_PROJECTION_SET")


def verify_freshness(snapshot,now):
    age=now-snapshot.generation.written_at.timestamp()
    require(snapshot.generation.fresh is True and
            0 <= age <= MAX_GENERATION_AGE.total_seconds(),"DB_R7_GENERATION_STALE")


def _read(path,cap):
    try:
        require(path.resolve(strict=True)==path,"DB_R7_SOURCE_PATH")
        fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK|os.O_CLOEXEC)
        try:
            info=os.fstat(fd)
            require(private_mode(info,stat.S_ISREG,0o600) and info.st_nlink==1
                    and 0<info.st_size<=cap,"DB_R7_SOURCE_IDENTITY")
            raw=os.read(fd,cap+1)
            identity=fence.identity(info)
            require(len(raw)==info.st_size and identity==fence.identity(os.fstat(fd))
                    ==fence.identity(path.lstat()),"DB_R7_SOURCE_RACE")
            return raw,identity
        finally:
            os.close(fd)
    except OSError as exc:
        raise Hold("DB_R7_SOURCE_READ") from exc


def capture(projection_dir,kis_shared_dir,snapshot,digests,guard,*,expected=None):
    _scope(projection_dir,kis_shared_dir)
    paths=_paths(projection_dir,kis_shared_dir)
    require(type(digests) is dict and set(digests)==set(paths)
            and all(ops.hex64(value) for value in digests.values()),"DB_R7_SOURCE_PINS")
    records={}
    for name,path in paths.items():
        guard()
        if name==link.OPS_LINK_FILENAME:
            parsed,raw,identity=link.read_ops_link_snapshot(kis_shared_dir)
            require(parsed==snapshot.ops_link and parsed.written_at==snapshot.observation_written_at
                    and parsed.observation_written_at==snapshot.observation_written_at,
                    "DB_R5_LIVE_LINK_DRIFT")
        else:
            raw,identity=_read(path,MAX_OBS_BYTES if name==HOST_OBSERVATION_FILENAME
                               else MAX_FILE_BYTES)
        record=(raw,identity)
        if expected is not None:
            require(record==expected[name],"DB_R5_LIVE_LINK_RACE" if name==link.OPS_LINK_FILENAME
                    else "DB_R7_SOURCE_RACE")
        require(ops.digest(raw)==digests[name],"DB_R5_LIVE_LINK_DRIFT" if name==link.OPS_LINK_FILENAME
                else "DB_R7_SOURCE_PIN_DRIFT")
        records[name]=record
    # Link/observation/manifest and payloads must be the validated worker
    # snapshot, not a newly adopted coherent but independently unreviewed set.
    payloads={name:records[name][0] for name in REQUIRED_NAMES}
    generation=snapshot.generation
    require(payloads==generation.payloads and
            payloads=={"md06-schedule.json":snapshot.schedule_payload,
                       "md06-last-KR.json":snapshot.last_kr_payload,
                       "md06-last-US.json":snapshot.last_us_payload}
            and records[HOST_OBSERVATION_FILENAME][0]==snapshot.observation_raw
            and generation.generation_id==snapshot.ops_link.projection_generation_id
            and generation.file_digests=={name:digests[name] for name in REQUIRED_NAMES}
            and projection_manifest(records[GENERATION_NAME][0],generation.generation_id,
                                    generation.file_digests)==generation.written_at,
            "DB_R7_SNAPSHOT_DRIFT")
    guard()
    return records


def verify_identities(projection_dir,kis_shared_dir,records,guard):
    _scope(projection_dir,kis_shared_dir)
    for name,path in _paths(projection_dir,kis_shared_dir).items():
        guard()
        if name==link.OPS_LINK_FILENAME:
            link.verify_ops_link_identity(kis_shared_dir,records[name][1])
        else:
            try:
                require(path.resolve(strict=True)==path and
                        fence.identity(path.lstat())==records[name][1],"DB_R7_SOURCE_RACE")
            except OSError as exc:
                raise Hold("DB_R7_SOURCE_RACE") from exc
    guard()
