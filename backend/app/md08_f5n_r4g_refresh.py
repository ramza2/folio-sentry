"""Fixed lab-only source refresh; no host systemd or production path access.

The six staged originals and separately reviewed timer facts are required.
These facts are not a live production timing receipt, and this primitive
does not provision the lab, publish root pins or authorize transition.
"""
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import stat
import time

from . import md08_f5d_ops as ops, md08_f5n_fence as fence
from . import md08_f5n_md06 as md06, md08_f5n_measured as measured
from . import md08_md06_observation_writer as obs, md08_md06_ops_refresh as refresh
from .md08_f5d_evidence import encode
from .md08_f5d_transition import require
from .md08_md06_ro_projection import REQUIRED_NAMES, GENERATION_NAME, MAX_FILE_BYTES
from .md08_c4b_oneshot import (load_linked_ops_snapshot, MAX_OBS_BYTES,
                                assert_linked_snapshot_allows_worker)

ROOT=Path("/run/f5n-r4g-validation")
SOURCE=ROOT/"md06-source"
PROJECTION=ROOT/"md06-projection"
SHARED=ROOT/"md06-shared"
LOCKS=ROOT/"md06-locks"

def timer_facts(manifest,material,clock):
    units={*obs.TIMER_UNITS.values(),*obs.SERVICE_UNITS.values(),obs.BACKUP_TIMER,obs.BACKUP_SERVICE}
    require(type(material) is dict and set(material)=={"run","manifest_sha","checked","due","units","production_admission"}
            and material["run"]==manifest["run"] and material["manifest_sha"]==ops.digest(encode(manifest))
            and material["production_admission"]=="HOLD" and material["checked"]==manifest["timer_checked"]
            and material["due"]==manifest["timer_due"] and set(material["units"])==units
            and 0<=clock.timestamp()-material["checked"]<=5,"R4G_R8_TIMER_FACTS")
    for name,row in material["units"].items():
        require(type(row) is dict and set(row)==set(obs.SHOW_PROPERTIES)
                and all(type(x) is str and len(x)<=256 for x in row.values()) and row["Id"]==name,
                "R4G_R8_TIMER_UNIT")
        if name.endswith(".service"):
            require(row["ActiveState"]=="inactive" and row["SubState"]=="dead","R4G_R8_TIMER_SERVICE")
    def show(name):
        require(name in units,"R4G_R8_TIMER_UNIT")
        return dict(material["units"][name])
    facts=[obs.observe_unit_pair(m,show=show,now=clock,validate_fire=True) for m in ("KR","US")]
    facts.append(obs.observe_backup_guard(show=show,now=clock))
    require(all(f.clarity=="KNOWN" and f.timer_active and not f.service_active and
                f.next_fire_at is not None and f.next_fire_at.timestamp()-clock.timestamp()>=600 for f in facts)
            and min(f.next_fire_at.timestamp() for f in facts)==material["due"],
            "R4G_R8_TIMER_MARGIN")
    return show

def _fixed_dirs():
    from .md08_f5n_independent import root_parents
    from . import md08_f5n_r4g_owner as owner
    require(ROOT==owner.ROOT,"R4G_R10_RUNTIME_ROOT")
    owner.runtime_root()
    ids=set()
    for path in (ROOT,SOURCE,PROJECTION,SHARED,LOCKS):
        root_parents(path)
        info=path.lstat()
        require(path.resolve(strict=True)==path and stat.S_ISDIR(info.st_mode) and
                info.st_uid==0 and stat.S_IMODE(info.st_mode)==(0o710 if path==ROOT else 0o700) and
                (info.st_dev,info.st_ino) not in ids,"R4G_R8_REFRESH_DIRECTORY")
        ids.add((info.st_dev,info.st_ino))

def capture(digests,clock,guard):
    snapshot=load_linked_ops_snapshot(projection_dir=PROJECTION,kis_shared_dir=SHARED,now=clock)
    records=md06.capture(PROJECTION,SHARED,snapshot,digests,guard)
    def raw(name):return records[name][0].decode()
    value={"generation":snapshot.generation.generation_id,"linked_generation":snapshot.ops_link.projection_generation_id,
           "observation":snapshot.observation_written_at.isoformat(),"observation_raw":raw(obs.HOST_OBSERVATION_FILENAME),
           "link_raw":raw(refresh.OPS_LINK_FILENAME),"schedule":raw("md06-schedule.json"),
           "last_kr":raw("md06-last-KR.json"),"last_us":raw("md06-last-US.json"),
           "manifest_raw":raw(GENERATION_NAME)}
    require(measured.capture_digests(value)==digests,"R4G_R8_REFRESH_CAPTURE")
    return snapshot,records,value

def _current_digests(guard):
    result={}
    for name,path in md06._paths(PROJECTION,SHARED).items():
        guard()
        raw,_=md06._read(path,MAX_OBS_BYTES if name==obs.HOST_OBSERVATION_FILENAME else MAX_FILE_BYTES)
        result[name]=ops.digest(raw)
    return result

@contextmanager
def prepared(manifest,clock,guard):
    """One real lab-local publication and an unbroken source fence.

    Caller retains the context until the last acceptance gate. Must be
    invoked only by the fixed provider (which remains disabled until it can
    own the complete engine). A failed publication is never retried.
    """
    from . import md08_f5n_r4g_validation as v, md08_f5n_r4g_lab as lab
    from . import md08_f5n_r4g_trace as trace
    from .md08_f5d_site import _root_pin
    require(v.LAB_EXECUTION_READY and trace.ACTIVE.get() is not None,"R4G_R8_REFRESH_OFF")
    raw=v._read(v.MANIFEST,65536);pin=_root_pin(v.ANCHOR)
    ns=v._guard_manifest(manifest,raw,pin,None)
    initial_path=v.ROOT/("initial-state-"+manifest["run"]+".json")
    timer_path=v.ROOT/("timer-facts-"+manifest["run"]+".json")
    initial_raw=v._read(initial_path,65536);timer_raw=v._read(timer_path,65536)
    timer_pin=_root_pin(timer_path.with_suffix(".sha256"))
    initial=json.loads(initial_raw);material=json.loads(timer_raw)
    require(initial_raw==encode(initial) and ops.digest(initial_raw)==manifest["initial_state_sha"]
            and timer_raw==encode(material) and timer_pin==ops.digest(timer_raw),"R4G_R8_REFRESH_INPUT_PIN")
    require(abs(clock.timestamp()-trace.ACTIVE.get().wall["refresh"])<=.000001,
            "R4G_R8_REFRESH_CLOCK")
    show=timer_facts(manifest,material,clock)
    def left():
        outer=guard()
        v._guard_manifest(manifest,raw,pin,ns)
        require(v._read(initial_path,65536)==initial_raw and v._read(timer_path,65536)==timer_raw
                and _root_pin(timer_path.with_suffix(".sha256"))==timer_pin,"R4G_R8_REFRESH_INPUT_DRIFT")
        _fixed_dirs()
        return outer
    left()
    with fence.watch_continuous(paths=(initial_path,timer_path,timer_path.with_suffix(".sha256")),
                     directories=(SOURCE,),guard=left) as source_fence:
        before,prior,source_before=capture(initial["initial_sources"],clock,left)
        # Avoid adopting a different staged source by coherent republish.
        for name in REQUIRED_NAMES:
            content,_=md06._read(SOURCE/name,MAX_FILE_BYTES)
            require(content==prior[name][0],"R4G_R8_REFRESH_SOURCE_DRIFT")
        md06.verify_identities(PROJECTION,SHARED,prior,left)
        left()
        refresh.refresh_projection_and_observation(source_config_dir=SOURCE,projection_dir=PROJECTION,
                kis_shared_dir=SHARED,lock_root=LOCKS,show=show,now=clock,validate_fire=True)
        # Post-publication watch is registered before capture, so the output
        # cannot be replaced after capture and accepted as the same generation.
        with fence.watch_continuous(paths=md06.shared_paths(SHARED),directories=(PROJECTION,),guard=left) as output_fence:
            after,current,source_after=capture(_current_digests(left),clock,left)
            require(after.observation_written_at==clock and after.generation.written_at==clock and
                    all(current[name][0]==prior[name][0] for name in REQUIRED_NAMES),
                    "R4G_R8_REFRESH_PUBLICATION")
            assert_linked_snapshot_allows_worker(after,now=clock,run_budget_seconds=60.)
            review,document,proof,source,receipt=lab.bind_refreshed_review(
                manifest,initial,before,after,source_before,source_after)
            def verify():
                md06.verify_identities(PROJECTION,SHARED,current,left)
                source_fence()
                output_fence()
                left()
                return True
            verify()
            primary=None
            try:
                yield {"before":before,"after":after,"review":review,"document":document,"proof":proof,"source":source,
                       "receipt":receipt,"initial":initial,"verify":verify}
            except BaseException as exc:
                primary=exc
                raise
            finally:
                try:
                    verify()
                except BaseException:
                    if primary is not None:
                        from .md08_f5d_transition import Hold
                        raise Hold("R4G_R9_REFRESH_PRIMARY_AND_FENCE") from primary
                    raise
