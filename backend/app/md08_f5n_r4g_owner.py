"""Fixed UID1000 isolated config owner using the actual R7 CAS/ACL primitive.

The owner cannot perform PostgreSQL reloads, SQL or issue approval. Its
journal is separate from the root runner; no production path override.
The whole lab remains OFF until the independently provisioned owner,
observer and runner are connected and reviewed.
"""
import json
import os
from pathlib import Path
import stat
import sys
import time
from contextlib import contextmanager

from . import md08_f5n_r4g_validation as v, md08_f5n_deadline as d
from . import md08_f5d_transition as tx, md08_f5d_ops as ops
from . import md08_f5n_ownership as own
from .md08_f5i_access import ConfigAccess, directory_fd, parent_matches, read_file, file_identity
from .md08_f5d_evidence import encode

ROOT=Path("/run/f5n-r4g-validation")
CONFIG=ROOT/"config"
REVIEW=ROOT/"owner-review.json"
JOURNALS=ROOT/"owner-journals"


def runtime_root():
    """Exact least-privilege traverse-only ACL on the new lab root.
    Owner and PG may traverse, but neither group nor other receives access.
    No chmod, ACL installation or production path is performed here.
    """
    import errno
    import struct
    undefined=0xffffffff
    entries=((1,7,undefined),(2,1,70),(2,1,1000),(4,0,undefined),(16,1,undefined),(32,0,undefined))
    expected=struct.pack("<I",2)+b"".join(struct.pack("<HHI",*x) for x in entries)
    for parent in ROOT.parents:
        info=parent.lstat()
        tx.require(stat.S_ISDIR(info.st_mode) and info.st_uid==0 and not info.st_mode&0o022,
                   "R4G_R10_RUNTIME_PARENT")
    first=ROOT.lstat()
    tx.require(ROOT.resolve(strict=True)==ROOT and first.st_uid==0 and
               first.st_mode==stat.S_IFDIR|0o710,"R4G_R10_RUNTIME_ROOT")
    tx.require(os.getxattr(ROOT,"system.posix_acl_access")==expected,"R4G_R10_RUNTIME_ROOT_ACL")
    try:os.getxattr(ROOT,"system.posix_acl_default")
    except OSError as exc:tx.require(exc.errno==errno.ENODATA,"R4G_R10_RUNTIME_ROOT_DEFAULT")
    else:raise tx.Hold("R4G_R10_RUNTIME_ROOT_DEFAULT")
    tx.require(file_identity(first)==file_identity(ROOT.lstat()),"R4G_R10_RUNTIME_ROOT_DRIFT")
    return file_identity(first)[:6]


def _root_read(path):
    # UID1000 cannot use O_NOATIME on root-owned files. These are new
    # owner-control records, not historical evidence; ordinary RO is safe.
    tx.require(path.parent==ROOT and path.resolve(strict=True)==path,"R4G_OWNER_CONTROL_PATH")
    fd=os.open(path,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK|os.O_CLOEXEC)
    try:
        st=os.fstat(fd)
        tx.require(stat.S_ISREG(st.st_mode) and st.st_uid==0 and st.st_nlink==1
                and not st.st_mode&0o022 and 0<st.st_size<=65536,"R4G_OWNER_CONTROL_FILE")
        with os.fdopen(os.dup(fd),"rb") as stream:raw=stream.read(65537)
        tx.require(len(raw)==st.st_size and file_identity(st)==file_identity(os.fstat(fd))
                   ==file_identity(path.lstat()),"R4G_OWNER_CONTROL_RACE")
        return raw
    finally:os.close(fd)


def _root_control(path):
    from .md08_f5d_site import _root_pin
    raw=_root_read(path)
    pin=_root_pin(path.with_suffix(".sha256"))
    tx.require(ops.digest(raw)==pin and _root_read(path)==raw
               and _root_pin(path.with_suffix(".sha256"))==pin,"R4G_OWNER_CONTROL_PIN")
    return raw


def _review(run):
    tx.require(v.LAB_EXECUTION_READY and not d.LIVE_ENABLED and not tx.TRANSITION_ENABLED
            and not ops.ENABLED and os.geteuid()==1000 and sys.flags.isolated==1
            and sys.dont_write_bytecode and Path(sys.prefix)==v.RUNTIME/"venv"
            and Path(__file__).resolve().is_relative_to(v.RUNTIME),"R4G_OWNER_OFF")
    tx.require(ops.hex64(run),"R4G_OWNER_ROOT")
    runtime_root()
    raw=_root_read(REVIEW)
    from .md08_f5d_site import _root_pin
    pin=_root_pin(REVIEW.with_suffix(".sha256"))
    val=json.loads(raw)
    tx.require(encode(val)==raw and ops.digest(raw)==pin and set(val)=={
        "run","manifest","binding","namespaces","mount_sha","timer_due","expires",
        "baseline_hba","baseline_tls","candidate_hba","candidate_tls","production_admission"}
        and val["run"]==run and val["binding"]["review_sha"]==run
        and val["production_admission"]=="HOLD"
        and all(ops.hex64(val[k]) for k in ("manifest","mount_sha","baseline_hba","baseline_tls",
                                            "candidate_hba","candidate_tls"))
        and val["timer_due"]-time.time()>=600 and time.time()<val["expires"],
        "R4G_OWNER_REVIEW")
    facts=v._kernel_facts()
    tx.require(facts[0]==val["namespaces"] and facts[1]==val["mount_sha"],"R4G_OWNER_NAMESPACE")
    return val,pin


class ConfigOwner(tx.ConfigFiles):
    """Exact names and UID split; one forward and conditional inverse only."""
    def __init__(self,run,epoch,generation,wall_end,mono_end):
        import math
        tx.require(all(type(x) in (float,int) and math.isfinite(x) for x in (wall_end,mono_end))
                   and 0<wall_end-time.time()<=55 and 0<mono_end-time.monotonic()<=55,
                   "R4G_OWNER_WINDOW")
        self.run,self.wall_end,self.mono_end=run,wall_end,mono_end
        self.phase_end=None
        self.review,self.pin=_review(run)
        root=JOURNALS/("run-"+run)
        tx.require(root.resolve(strict=True)==root and JOURNALS.resolve(strict=True)==JOURNALS,
                   "R4G_OWNER_JOURNAL")
        ops.private(root.lstat(),True)
        super().__init__(CONFIG/"pg_hba.conf",CONFIG/"md08-tls.conf",None,access=ConfigAccess(1000,70))
        self.ownership=own.ConfigOwnership(root,self.review["binding"],self.snapshot(),epoch,generation)
        tx.require(self.ownership.files["pg_hba.conf"][0]==self.review["baseline_hba"]
                and self.ownership.files["md08-tls.conf"][0]==self.review["baseline_tls"],
                "R4G_OWNER_BASELINE")

    def guard(self):
        from .md08_f5n_r4g_checker import _remaining
        end,wall=self.mono_end,self.wall_end
        if self.phase_end is not None:
            wall,end=self.phase_end
        _remaining(end,wall)
        tx.require(_review(self.run)==(self.review,self.pin),"R4G_OWNER_REVIEW_DRIFT")
        return _remaining(end,wall)

    def phase_originals(self,phase):
        """Return only exact original fixed ownership record bytes over IPC."""
        self.guard()
        tx.require(phase==self.ownership.phase and phase in ("forward","inverse"),
                   "R4G_R10_OWNER_RECORD_PHASE")
        self.ownership.verify_snapshot(self.snapshot())
        expected={own.slot(phase,k,a) for k in ("hba","tls","reload") for a in ("intent","receipt")}
        if self.ownership.pending_reload is not None:expected.remove(own.slot(phase,"reload","receipt"))
        tx.require(expected<=set(self.ownership.records),"R4G_R10_OWNER_RECORD_SET")
        result={name:json.loads(self.ownership.records[name][0]) for name in sorted(expected)}
        tx.require(all(encode(value)==self.ownership.records[name][0] for name,value in result.items()),
                   "R4G_R10_OWNER_RECORD_BYTES")
        self.ownership.verify_records()
        self.guard()
        return result

    def finish(self):
        """Read-only final verification, never extends a mutation phase."""
        tx.require(self.ownership.pending_reload is None,"R4G_R9_OWNER_CLOSE")
        self.phase_end=None
        self.guard()
        self.ownership.verify_snapshot(self.snapshot())
        self.guard()
        return {"closed":True}

    def _policy(self):
        self.guard()
        tx.require(self.hba==CONFIG/"pg_hba.conf" and self.fragment==CONFIG/"md08-tls.conf",
                   "R4G_OWNER_PATH")
        self.access.owner()
        return self.access

    def _change_enabled(self):
        self.guard()
        return True

    def snapshot(self):
        policy=self._policy()
        with directory_fd(CONFIG,policy) as fd:
            names=sorted(os.listdir(fd))
            tx.require(set(names)==own.ALL_FILES|({self._inflight} if getattr(self,"_inflight",None) else set()),
                       "R4G_OWNER_FILE_SET")
            rows=[]
            for name in names:
                raw,info=read_file(fd,name,policy)
                rows.append((name,ops.digest(raw),file_identity(info)))
            parent_matches(CONFIG,fd,policy)
            tx.require(names==sorted(os.listdir(fd)),"R4G_OWNER_FILE_SET")
            return file_identity(policy.check(fd,directory=True)),rows

    def _guard_change(self,expected):
        super()._guard_change(expected)
        self.ownership.verify_snapshot(self.snapshot(),getattr(self,"_inflight",None))

    def _prepare_publication(self,path,old,new,before,staged):
        self.guard()
        self.ownership.prepare(path.name,old,new,before,staged)

    def _record_publication(self,path,raw,info):
        self.guard()
        self.ownership.published(path.name,raw,info)
        self.ownership.verify_snapshot(self.snapshot())

    @contextmanager
    def _publication_guard(self,path,staged):
        def check():
            self.guard()
            self._inflight=staged
            try:self.ownership.verify_snapshot(self.snapshot(),staged)
            finally:self._inflight=None
        check()
        yield check

    def _before_publish(self):
        self.guard()

    def publish_phase(self,phase,old,new):
        # Inverse may begin only after the previous phase completed; its
        # root-owned absolute record cannot extend the common deadline.
        tx.require(phase in ("forward","inverse") and
                   ((phase=="forward" and self.ownership.phase is None) or
                    (phase=="inverse" and self.ownership.phase=="forward" and
                     self.ownership.pending_reload is None)),"R4G_OWNER_PHASE")
        reserve=d.FINAL_SECONDS+d.HANDOFF_SECONDS+(d.INVERSE_SECONDS if phase=="forward" else 0)
        raw=_root_control(ROOT/("owner-phase-"+self.run+"-"+phase+".json"))
        record=json.loads(raw)
        import math
        tx.require(encode(record)==raw and set(record)=={"run","phase","owner_pin","wall_end","mono_end"}
                   and record["run"]==self.run and record["phase"]==phase and record["owner_pin"]==self.pin
                   and all(type(record[k]) in (float,int) and math.isfinite(record[k]) for k in ("wall_end","mono_end"))
                   and time.time()<record["wall_end"]<=min(self.wall_end-reserve,time.time()+d.FORWARD_SECONDS-d.HANDOFF_SECONDS)
                   and time.monotonic()<record["mono_end"]<=min(self.mono_end-reserve,time.monotonic()+d.INVERSE_SECONDS-d.HANDOFF_SECONDS),
                   "R4G_OWNER_PHASE_WINDOW")
        self.phase_end=(record["wall_end"],record["mono_end"])
        self.guard()
        expected="candidate" if phase=="forward" else "baseline"
        tx.require(phase in ("forward","inverse") and
                   ops.digest(new.hba)==self.review[expected+"_hba"] and
                   ops.digest(new.tls)==self.review[expected+"_tls"],"R4G_OWNER_TARGET")
        self.ownership.enter(phase)
        self._guard_change(old)
        self._swap(self.hba,old.hba,new.hba,old)
        self._swap(self.fragment,old.tls,new.tls,tx.Config(new.hba,old.tls))
        self._guard_change(new)
        self.ownership.start_reload()
        self.guard()
        # Owner never reloads; root must validate the original intent and
        # independently obtain the loaded generation before acknowledging.
        return self.ownership.pending_reload

    def compare_replace_reload(self,old,new):
        raise tx.Hold("R4G_OWNER_INDEPENDENT_RELOAD_REQUIRED")

    def finish_reload(self,epoch,generation):
        self.guard()
        phase=self.ownership.phase
        raw=_root_control(ROOT/("loaded-"+self.run+"-"+phase+".json"))
        receipt=json.loads(raw)
        tx.require(encode(receipt)==raw and receipt=={"run":self.run,"phase":phase,
                    "intent":ops.digest(encode(self.ownership.pending_reload)),
                    "epoch":epoch,"generation":generation,"production_admission":"HOLD"},
                    "R4G_OWNER_RELOAD_RECEIPT")
        self.ownership.verify_snapshot(self.snapshot())
        self.ownership.finish_reload(epoch,generation)
        self.guard()
        return self.ownership._load_binding()
