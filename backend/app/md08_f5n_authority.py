"""R5 candidate run authority: kernel lock ownership and root phase witness.

No approval issuance or active entry point. A phase witness is not an MD08
approval; it can only attest to an already reserved DB-only attempt.
"""
import json
import os
from pathlib import Path
import stat
import time

from . import md08_f5d_ops as ops, md08_f5n_prearm as prearm
from .md08_f5d_evidence import encode
from .md08_f5d_transition import require


def validate_process_identity(value):
    """Exact Linux process identity, including boot and PID-reuse fence."""
    import re
    import uuid
    require(type(value) is dict and set(value)=={"pid","start","boot"}
            and type(value["pid"]) is int and value["pid"]>0
            and type(value["start"]) is str
            and re.fullmatch("[1-9][0-9]{0,19}",value["start"]) is not None
            and type(value["boot"]) is str,"R4G_PROCESS_IDENTITY")
    try:
        valid=str(uuid.UUID(value["boot"]))==value["boot"]
    except (ValueError,AttributeError):
        valid=False
    require(valid,"R4G_PROCESS_IDENTITY")
    return value


def process_identity(pid):
    from .md08_f5f_prepare import _process_start, _proc_read
    require(type(pid) is int and pid > 0, "DB_R3_PARENT_PID")
    start = _process_start(pid)
    boot = _proc_read("/proc/sys/kernel/random/boot_id", 128).strip()
    import uuid
    require(str(uuid.UUID(boot)) == boot and _process_start(pid) == start,
            "DB_R3_PROCESS_DRIFT")
    return validate_process_identity({"pid": pid, "start": start, "boot": boot})


def lock_paths(root, paths):
    return (root/ops.LOCK, paths.md08_progress/ops.LOCK,
            paths.kis_shared/"md06-collector.lock")


def lock_snapshot(pid, paths, *, uid=1000):
    """Verify actual kernel exclusive FLOCK owner, not asserted file names.
    Never acquire, reopen for writing, unlock, or inherit the existing locks.
    """
    from .md08_f5f_prepare import _proc_read
    def metadata():
        found = []
        for path in paths:
            info = path.lstat()
            require(path.resolve(strict=True) == path and
                    info.st_mode == stat.S_IFREG|0o600 and info.st_uid == uid and
                    info.st_nlink == 1, "DB_R3_LOCK_IDENTITY")
            found.append([info.st_dev, info.st_ino, info.st_ctime_ns])
        require(len(found) == 3 and len({tuple(x[:2]) for x in found}) == 3,
                "DB_R3_LOCK_SET")
        return found
    first = metadata()
    counts = dict.fromkeys(((x[0], x[1]) for x in first), 0)
    for line in _proc_read("/proc/locks", 1048576).splitlines():
        fields = line.split()
        if len(fields) != 8 or fields[1:4] != ["FLOCK","ADVISORY","WRITE"]:
            continue
        major, minor, ino = fields[5].split(":")
        key = (os.makedev(int(major,16),int(minor,16)),int(ino))
        if key in counts:
            require(fields[4] == str(pid) and fields[6:] == ["0","EOF"],
                    "DB_R3_LOCK_OWNER")
            counts[key] += 1
    require(all(value == 1 for value in counts.values()) and metadata() == first,
            "DB_R3_LOCK_OWNER")
    return first


def root_path(review_sha, phase):
    from . import md08_f5n_transition as n
    path = n._proof_path(review_sha, phase)
    return path.with_name(path.name+".r3-witness")


def read_root(review_sha, phase):
    from . import md08_f5n_transition as n
    return n._root_record_snapshot(root_path(review_sha,phase))


def verify_review_pins(machine):
    from . import md08_f5d_site as site, md08_f5n_transition as n
    require(site._root_pin(n.ANCHOR)==machine.review_sha and
            site._root_pin(prearm.ANCHOR)==machine.prearm_sha,"DB_R4_ROOT_PIN_DRIFT")


def verify_ready_pins(bound):
    from . import md08_f5d_site as site, md08_f5n_ready as ready
    require(site._root_pin(ready.ANCHOR)==bound["timing"] and
            site._root_pin(ready.REFRESH_ANCHOR)==bound["refresh_evidence"],
            "DB_R5_READY_PIN_DRIFT")


def verify_witness_identity(review_sha,phase,identity):
    from . import md08_f5n_transition as n
    path=root_path(review_sha,phase)
    require(path.resolve(strict=True)==path and n.root_record_identity(path.lstat())==identity,
            "DB_R5_WITNESS_IDENTITY_DRIFT")


def _pin_paths(machine,bound):
    from . import md08_f5n_transition as n, md08_f5n_ready as ready
    return ((n.ANCHOR,machine.review_sha),(prearm.ANCHOR,machine.prearm_sha),
            (ready.ANCHOR,bound["timing"]),(ready.REFRESH_ANCHOR,bound["refresh_evidence"]))


def publication_pins(machine,bound):
    from . import md08_f5d_site as site, md08_f5n_transition as n
    result=[]
    for path,pin in _pin_paths(machine,bound):
        before=n.root_record_identity(path.lstat())
        require(site._root_pin(path)==pin and n.root_record_identity(path.lstat())==before,
                "DB_R5_PUBLICATION_PIN_DRIFT")
        result.append((path,before))
    return tuple(result)


def verify_publication_pins(pins):
    from . import md08_f5n_transition as n
    require(len(pins)==4 and all(path.resolve(strict=True)==path and
            n.root_record_identity(path.lstat())==identity for path,identity in pins),
            "DB_R5_PUBLICATION_PIN_DRIFT")


def verify_publication_owners(machine,witness,parent_pid,checker_pid):
    """Kernel lock/process identity is not a filesystem mutation event."""
    require(witness["checker_pid"]==checker_pid and
            process_identity(parent_pid)==witness["parent"] and
            process_identity(checker_pid)==witness["checker"] and
            lock_snapshot(parent_pid,lock_paths(machine.root,machine.paths))==witness["locks"],
            "DB_R6_PUBLICATION_OWNER_DRIFT")


def state(machine, parent_pid, checker_pid, phase):
    """Compute exact independently verifiable phase witness material.
    Atomic root publication is separate; never create or consume approvals.
    """
    from . import md08_f5n_transition as n, md08_f5n_deadline as d, md08_f5n_ready as ready
    from .md08_f5n_independent import _read_user
    require(phase in ready.PHASES, "DB_R3_PHASE")
    verify_review_pins(machine)
    parent = process_identity(parent_pid)
    checker = process_identity(checker_pid)
    locks = lock_snapshot(parent_pid,lock_paths(machine.root,machine.paths))
    timing = ready.load_timing(machine.config,machine.prearm_document)[0]
    refresh = ready.load_refresh(machine.config,machine.prearm_document)
    bound = ready.binding(machine.review_sha,machine.prearm_sha,machine.prearm_document,timing,refresh)
    fd = os.open(machine.root,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW|os.O_CLOEXEC)
    try:
        def check_root():
            require(machine.root.resolve(strict=True) == machine.root and
                    prearm.watchdog_identity(os.fstat(fd)) == machine.prearm_document["watchdog_identity"]
                    == prearm.watchdog_identity(machine.root.lstat()),"DB_WATCHDOG_PIN")
        def absent(name):
            try: os.stat(name,dir_fd=fd,follow_symlinks=False)
            except FileNotFoundError: return True
            return False
        def read(name):
            return _read_user(name,dir_fd=fd)[0]
        check_root()
        require(absent(n.RESULT) and absent("pending.json"),"DB_R3_RESERVATION")
        require(read(n.ATTEMPT) == {"purpose":n.PURPOSE,"review_sha":machine.review_sha,
                "approval":machine.review["approval"],"production_admission":"HOLD"}
                and read(n.FORWARD) == {"review_sha":machine.review_sha,"phase":"forward"},
                "DB_R3_RESERVATION")
        if phase == "inverse":
            require(read(n.INVERSE) == {"review_sha":machine.review_sha,"phase":"inverse"},
                    "DB_R3_PHASE")
        else:
            require(absent(n.INVERSE),"DB_R3_PHASE")
        common, record = read(prearm.BUDGET_RECORD), read(d.PHASE_RECORDS[phase])
        request = {"wall_end":record["wall_end"],"monotonic_end":record["mono_end"]}
        prearm.verify_budget_record(common,request,machine.review_sha,machine.prearm_sha,
                                    machine.prearm_document)
        now, mono = time.time(), time.monotonic()
        require(common["wall_end"] <= machine.review["expires"] and
                common["wall_end"]-now <= 55 and common["monotonic_end"]-mono <= 55,
                "DB_R3_COMMON_DEADLINE")
        left = d.verify_phase_record(record,common,bound,checker_pid,phase,now=now,mono=mono)
        cap = (d.FORWARD_SECONDS if phase=="forward" else d.INVERSE_SECONDS)-d.HANDOFF_SECONDS
        require(left <= cap,"DB_R3_PHASE_CAP")
        require(read(prearm.BUDGET_RECORD) == common and read(d.PHASE_RECORDS[phase]) == record
                and read(n.ATTEMPT) == {"purpose":n.PURPOSE,"review_sha":machine.review_sha,
                    "approval":machine.review["approval"],"production_admission":"HOLD"}
                and read(n.FORWARD) == {"review_sha":machine.review_sha,"phase":"forward"}
                and (phase != "inverse" or read(n.INVERSE) ==
                     {"review_sha":machine.review_sha,"phase":"inverse"}),
                "DB_R3_PHASE_DRIFT")
        check_root()
        require(absent(n.RESULT) and absent("pending.json") and
                (phase == "inverse" or absent(n.INVERSE)),"DB_R3_PHASE_DRIFT")
    finally:
        os.close(fd)
    verify_review_pins(machine)
    verify_ready_pins(bound)
    require(process_identity(parent_pid) == parent and process_identity(checker_pid) == checker and
            lock_snapshot(parent_pid,lock_paths(machine.root,machine.paths)) == locks,
            "DB_R3_PARENT_DRIFT")
    return {"purpose":"F5N_R3_ROOT_PHASE_WITNESS","binding":bound,"phase":phase,
            "parent":parent,"locks":locks,"checker_pid":checker_pid,"checker":checker,
            "common_sha":ops.digest(encode(common)),"phase_sha":ops.digest(encode(record)),
            "production_admission":"HOLD"}, min(left, d.verify_phase_record(record,common,bound,checker_pid,phase,
                                      now=time.time(),mono=time.monotonic()))


def confirm(machine, parent_pid, checker_pid, phase, *, return_seal=False):
    # Both stable reads must match the independently recomputed state.
    # State follows each read (including the last); a final inode check
    # detects witness revocation or replacement during the second state.
    wall,mono=time.time(),time.monotonic()
    first=read_root(machine.review_sha,phase)
    expected,left=state(machine,parent_pid,checker_pid,phase)
    require(first[0]==expected and left>0,"DB_R3_ROOT_WITNESS")
    wall2,mono2=time.time(),time.monotonic()
    last=read_root(machine.review_sha,phase)
    require(last==first,"DB_R5_ROOT_WITNESS_DRIFT")
    current,left2=state(machine,parent_pid,checker_pid,phase)
    require(current==expected,"DB_R4_ROOT_WITNESS_DRIFT")
    pins=publication_pins(machine,current["binding"]) if return_seal else ()
    verify_witness_identity(machine.review_sha,phase,last[1])
    now,mononow=time.time(),time.monotonic()
    left=min(wall+left-now,mono+left-mononow,wall2+left2-now,mono2+left2-mononow)
    require(left>0,"DB_R4_ROOT_WITNESS_DEADLINE")
    return (left,(*last,pins)) if return_seal else left
