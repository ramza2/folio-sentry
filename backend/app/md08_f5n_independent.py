"""Root-side live phase adapter; no approval publication or credential issuance.

The separately reviewed caller supplies a context manager opening independent,
fresh, read-only service sessions. A receipt is derived only from live checks.
No process is installed or started by this module.
"""
import ctypes
import json
import inspect
import os
from pathlib import Path
import re
import secrets
import stat
import time

from . import md08_f5n_transition as transition, md08_f5n_prearm as prearm
from . import md08_f5d_ops as ops, md08_f5d_site as site
from .md08_f5d_evidence import encode
from .md08_f5d_transition import require

WATCHDOG = Path("/home/ramza/.local/state/folio-sentry-md08-watchdog")

def _publish_once(directory,name,raw,*,uid):
    """Atomic no-replace publication. Testable only with explicit owner.
    Production entry uses uid=0 and fixed paths, never a caller-controlled path.
    """
    require(type(raw)is bytes and 0<len(raw)<=65536 and re.fullmatch(r'[a-zA-Z0-9._-]+',name)
            and name not in ('.','..') and os.geteuid()==uid,'D_PUBLISH_SCOPE')
    directory=Path(directory)
    require(directory.is_absolute() and directory.resolve(strict=True)==directory,'D_PUBLISH_ALIAS')
    # All ancestors must be trusted. For test directories under /tmp only the
    # final directory is exercised; production callers also check parents.
    fd=os.open(directory,os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW|os.O_CLOEXEC)
    tmp='.f5n-db-'+secrets.token_hex(16);created=None
    try:
        st=os.fstat(fd)
        require(st.st_uid==uid and not st.st_mode&0o022 and os.path.samestat(st,directory.lstat()),'D_PUBLISH_PARENT')
        f=os.open(tmp,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW|os.O_CLOEXEC,0o600,dir_fd=fd)
        try:
            created=os.fstat(f)
            require(os.write(f,raw)==len(raw),'D_PUBLISH_SHORT')
            os.fchmod(f,0o644);os.fsync(f)
            after=os.fstat(f)
            require(after.st_uid==uid and after.st_nlink==1 and stat.S_IMODE(after.st_mode)==0o644
                    and os.path.samestat(after,os.stat(tmp,dir_fd=fd,follow_symlinks=False))
                    and os.path.samestat(st,directory.lstat()),'D_PUBLISH_TEMP_DRIFT')
            libc=ctypes.CDLL(None,use_errno=True)
            rename=libc.renameat2
            rename.argtypes=[ctypes.c_int,ctypes.c_char_p,ctypes.c_int,ctypes.c_char_p,ctypes.c_uint]
            rename.restype=ctypes.c_int
            require(rename(fd,tmp.encode(),fd,name.encode(),1)==0,'D_PUBLISH_NOREPLACE')
            os.fsync(fd)
            current=os.stat(name,dir_fd=fd,follow_symlinks=False)
            require(os.path.samestat(after,current) and current.st_nlink==1,'D_PUBLISH_RESULT')
        finally:os.close(f)
    finally:
        if created is not None:
            try:found=os.stat(tmp,dir_fd=fd,follow_symlinks=False)
            except FileNotFoundError:pass
            else:
                if os.path.samestat(created,found):os.unlink(tmp,dir_fd=fd);os.fsync(fd)
        os.close(fd)

def root_parents(path):
    require(os.geteuid()==0 and path.resolve(strict=True)==path,'D_ROOT_DIRECTORY')
    for p in (path,*path.parents):
        st=p.lstat()
        require(stat.S_ISDIR(st.st_mode) and st.st_uid==0 and not st.st_mode&0o022,'D_ROOT_DIRECTORY')


def _read_user(path, cap=8192, *, dir_fd=None):
    if dir_fd is None:
        require(path.resolve(strict=True) == path, "DB_OBSERVER_ALIAS")
    else:
        require(Path(path).name == path and path not in (".",".."), "DB_OBSERVER_ALIAS")
    fd = os.open(path, os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK|os.O_NOATIME|os.O_CLOEXEC, dir_fd=dir_fd)
    with os.fdopen(fd, "rb") as stream:
        s = os.fstat(stream.fileno())
        require(stat.S_ISREG(s.st_mode) and s.st_uid == 1000 and s.st_nlink == 1
                and stat.S_IMODE(s.st_mode) == 0o600 and 0 < s.st_size <= cap,
                "DB_OBSERVER_OWNER")
        raw = stream.read(cap+1)
        require(len(raw) == s.st_size and prearm._sig(s) == prearm._sig(os.fstat(stream.fileno()))
                == prearm._sig(os.stat(path, dir_fd=dir_fd, follow_symlinks=False)), "DB_OBSERVER_RACE")
    value = json.loads(raw)
    require(encode(value) == raw, "DB_OBSERVER_CANONICAL")
    return value, raw


def _phase_records(review, review_sha, phase, prearm_sha, document, *, r2_bound=None, checker_pid=None):
    # .local may legitimately be group-writable on MiniPC. Do not chmod it or
    # trust its path: pin the exact private watchdog directory inode and use
    # dirfd-relative reads throughout. Reject a replaced or aliased identity.
    require(WATCHDOG.resolve(strict=True) == WATCHDOG, "DB_OBSERVER_ALIAS")
    fd = os.open(WATCHDOG, os.O_RDONLY|os.O_DIRECTORY|os.O_NOFOLLOW|os.O_CLOEXEC)
    try:
        def verify_dir():
            require(prearm.watchdog_identity(os.fstat(fd)) == document["watchdog_identity"]
                    == prearm.watchdog_identity(WATCHDOG.lstat())
                    and WATCHDOG.resolve(strict=True) == WATCHDOG, "DB_WATCHDOG_PIN")

        def absent(name):
            try:
                os.stat(name, dir_fd=fd, follow_symlinks=False)
            except FileNotFoundError:
                return True
            return False

        verify_dir()
        require(absent(transition.RESULT), "DB_OBSERVER_FINISHED")
        expected = {transition.ATTEMPT: {"purpose": transition.PURPOSE,
            "review_sha": review_sha, "approval": review["approval"], "production_admission": "HOLD"},
            transition.FORWARD: {"review_sha": review_sha, "phase": "forward"}}
        if phase == "inverse":
            expected[transition.INVERSE] = {"review_sha": review_sha, "phase": "inverse"}
        else:
            require(absent(transition.INVERSE), "DB_OBSERVER_PHASE_CHANGED")
        for name, value in expected.items():
            require(_read_user(name, dir_fd=fd)[0] == value, "DB_OBSERVER_PHASE_DRIFT")
        request, _ = _read_user(prearm.REQUEST_NAMES[phase], dir_fd=fd)
        budget, _ = _read_user(prearm.BUDGET_RECORD, dir_fd=fd)
        prearm.verify_budget_record(budget, request, review_sha, prearm_sha, document)
        if r2_bound is not None:
            from . import md08_f5n_deadline as d
            rec, _ = _read_user(d.PHASE_RECORDS[phase], dir_fd=fd)
            d.verify_phase_record(rec,budget,r2_bound,os.getpid() if checker_pid is None else checker_pid,phase,
                                  now=time.time(),mono=time.monotonic(),request=request)
        prearm.validate_request(request, review, review_sha, phase,
                                now=time.time(), monotonic=time.monotonic())
        verify_dir()
        require(absent(transition.RESULT) and (phase == "inverse" or absent(transition.INVERSE)),
                "DB_OBSERVER_PHASE_CHANGED")
        return request
    finally:
        os.close(fd)


def _review(review_sha):
    require(site._root_pin(transition.ANCHOR) == review_sha, "DB_OBSERVER_REVIEW")
    review, raw = _read_user(transition.REVIEW_DIR/"review.json", 65536)
    require(ops.digest(raw) == review_sha, "DB_OBSERVER_REVIEW")
    transition.validate_review(review, time.time())
    pin = site._root_pin(prearm.ANCHOR)
    document, raw = _read_user(transition.REVIEW_DIR/"prearm.json", 65536)
    require(ops.digest(raw) == pin, "DB_OBSERVER_PREARM")
    prearm.validate_prearm(document, review, review_sha)
    _, raw = _read_user(transition.REVIEW_DIR/"catalog-evidence.json", 65536)
    require(ops.digest(raw) == document["catalog_evidence"], "DB_OBSERVER_CATALOG")
    prearm.validate_catalog_evidence(raw, document)
    _, raw = _read_user(transition.REVIEW_DIR/"md06-refresh.json", 65536)
    require(ops.digest(raw) == document["md06_refresh_receipt"], "DB_OBSERVER_MD06")
    prearm.validate_md06_refresh_receipt(raw, document)
    return review, document, pin


def _verify_connector(connect):
    require(callable(connect), "DB_OBSERVER_CONNECTOR")
    try:
        origin = Path(inspect.getfile(connect))
    except (TypeError, OSError):
        raise transition.tx.Hold("DB_OBSERVER_CONNECTOR") from None
    require(origin.is_absolute() and origin.resolve(strict=True) == origin
            and origin.is_relative_to(prearm.RUNTIME/"checker"), "DB_OBSERVER_CONNECTOR")


def publish_live_phase(review_sha, phase, connect):
    """One request, one root receipt, no retry. connect(deadline) must hold the
    real independently reviewed admin/backend/MD06/backup sessions and close all
    on exit. It must enforce the supplied absolute monotonic deadline on I/O.
    No credentials are passed by this API and no user-provided proof is accepted.
    """
    transition._runtime_off()
    require(os.geteuid() == 0 and ops.hex64(review_sha)
            and phase in prearm.REQUEST_NAMES, "DB_OBSERVER_SCOPE")
    review, document, pin = _review(review_sha)
    prearm.verify_runtime(document)
    _verify_connector(connect)
    path = transition._proof_path(review_sha, phase)
    root_parents(path.parent)
    require(not os.path.lexists(path), "DB_OBSERVER_REPLAY")
    request = _phase_records(review, review_sha, phase, pin, document)
    # Atomic root-owned one-shot reservation precedes opening any sessions.
    # A failed/ambiguous observer cannot reconnect under the same challenge.
    attempt = path.name+".attempt"
    _publish_once(path.parent, attempt, encode({"purpose": prearm.PURPOSE,
        "review_sha": review_sha, "phase": phase,
        "request_sha": ops.digest(encode(request))}), uid=0)
    prearm.validate_request(request, review, review_sha, phase,
                            now=time.time(), monotonic=time.monotonic())
    started = time.time()
    # The adapter is invoked only after phase request, never on baseline receipts.
    # Scope and deadline are independently checked again after all clients close.
    with connect(request["phase_monotonic_end"]) as (admin, connections):
        proof = transition.independent_receipt(review, review_sha, phase, admin, connections, started)
        transition.verify_receipt(proof, review, review_sha, phase, request["generation"],
            request["hba"], request["reload"], request["phase_started"], time.time())
    proof["request_sha"] = ops.digest(encode(request))
    require(_review(review_sha) == (review, document, pin)
            and _phase_records(review, review_sha, phase, pin, document) == request,
            "DB_OBSERVER_DRIFT")
    prearm.verify_request_receipt(proof, request, review, review_sha, phase,
        now=time.time(), monotonic=time.monotonic())
    raw = encode(proof)
    require(len(raw) <= 8192, "DB_OBSERVER_RECEIPT_CAP")
    _publish_once(path.parent, path.name, raw, uid=0)
    return ops.digest(raw)


def _bounded_checker(connect, review, review_sha, phase, request):
    """Run the independently staged factory in a single owned child. Parent
    enforces the request deadline even if a driver ignores its own timeout.
    No retry, foreign PID termination, or child-side receipt publication.
    """
    import signal
    import socket
    import threading
    from . import md08_f5n_deadline as d
    require(threading.active_count() == 1, "DB_R2_CHECKER_THREADS")
    def remaining():
        left = min(request["expires"]-time.time(),
                   request["phase_monotonic_end"]-time.monotonic())
        require(left > 0, "DB_R2_CHECKER_DEADLINE")
        return left
    remaining()
    parent, child = socket.socketpair()
    try:
        pid = os.fork()
    except BaseException:
        parent.close(); child.close()
        raise
    if pid == 0:
        try:
            parent.close()
            # Do not inherit the listener/client, unrelated descriptors or locks.
            keep = child.fileno()
            for value in os.listdir("/proc/self/fd"):
                number = int(value)
                if number > 2 and number != keep:
                    try: os.close(number)
                    except OSError: pass
            started = time.time()
            with connect(request["phase_monotonic_end"]) as (admin, connections):
                proof = transition.independent_receipt(review,review_sha,phase,admin,connections,started)
                transition.verify_receipt(proof,review,review_sha,phase,request["generation"],
                    request["hba"],request["reload"],request["phase_started"],time.time())
            d._send(child,proof,remaining)
        except BaseException:
            os._exit(1)
        os._exit(0)
    child.close()
    reaped = False
    try:
        proof = d._recv(parent,remaining)
        while True:
            done, status = os.waitpid(pid, os.WNOHANG)
            if done:
                reaped = True
                require(os.WIFEXITED(status) and os.WEXITSTATUS(status) == 0,
                        "DB_R2_CHECKER_CHILD")
                remaining()
                return proof
            time.sleep(min(.01,remaining()))
    finally:
        parent.close()
        if not reaped:
            # An unreaped child PID is not reusable. Kill only this child.
            try: os.kill(pid,signal.SIGKILL)
            except ProcessLookupError: pass
            limit = time.monotonic()+.2
            while time.monotonic() < limit:
                done, _ = os.waitpid(pid, os.WNOHANG)
                if done:
                    reaped = True
                    break
                time.sleep(.01)
            require(reaped, "DB_R2_CHECKER_UNREAPED")


# Only an opted-in owned child can shorten its supervisor's deadline.
# Nested bounded operations never inherit the outer update channel.
from contextvars import ContextVar
_DEADLINE_UPDATE = ContextVar("r4g_deadline_update",default=None)
_PHASE_UPDATE = ContextVar("r4g_phase_update",default=None)


def worker_phase_deadline(phase, wall, mono):
    """Notify the owned parent before a potentially blocking phase operation."""
    update=_PHASE_UPDATE.get()
    require(update is not None,"R4G_PHASE_CHANNEL")
    update(phase,wall,mono)


class PhaseCutoff:
    """Both sides validate the same monotone phase protocol. The temporary
    cutoff may advance only to the next pre-reserved phase, never by retry.
    No expiry is refreshed by a repeated message or by successful I/O.
    """
    def __init__(self,hard):
        self.hard=tuple(hard)
        self.current=self.hard
        self.phase=None
        self.refresh=None
        self.forward=None

    def advance(self,phase,ends,*,wall=None,mono=None):
        import math
        from . import md08_f5n_deadline as d
        now=(time.time() if wall is None else wall,time.monotonic() if mono is None else mono)
        allowed={None:{"refresh"},"refresh":{"forward"},"forward":{"handoff","inverse"},
                 "handoff":{"inverse"},"inverse":set()}
        require(type(phase) is str and phase in allowed.get(self.phase,set()) and type(ends) is list and len(ends)==2
                and all(type(x) in (float,int) and math.isfinite(x) for x in ends)
                and all(a+d.REAP_SECONDS<b and b<=h and a<old-d.REAP_SECONDS
                        for a,b,h,old in zip(now,ends,self.hard,self.current)),"R4G_PHASE_UPDATE")
        limit={"refresh":d.ARM_AGE_SECONDS,"forward":d.FORWARD_SECONDS,
               "handoff":d.HANDOFF_SECONDS,"inverse":d.INVERSE_SECONDS}[phase]
        require(all(b<=a+limit for a,b in zip(now,ends)),"R4G_PHASE_WINDOW")
        if phase=="refresh":self.refresh=tuple(ends)
        if phase=="forward":
            require(all(b<=h-d.INVERSE_SECONDS-d.FINAL_SECONDS for b,h in zip(ends,self.hard)),"R4G_PHASE_INVERSE_RESERVE")
            self.forward=tuple(ends)
        if phase=="handoff":
            require(all(b<=old for b,old in zip(ends,self.current)),"R4G_PHASE_HANDOFF_EXTENSION")
        if phase=="inverse":
            require(all(b<=min(h-d.FINAL_SECONDS,f+d.INVERSE_SECONDS) for b,h,f in zip(ends,self.hard,self.forward)),"R4G_PHASE_FINAL_RESERVE")
        self.phase,self.current=phase,tuple(ends)
        return self.current

    def finalize(self,ends,*,wall=None,mono=None):
        from . import md08_f5n_deadline as d
        now=(time.time() if wall is None else wall,time.monotonic() if mono is None else mono)
        require(self.phase in ("forward","handoff","inverse") and
                all(a+d.REAP_SECONDS<b<=min(h,a+d.FINAL_SECONDS) and a<old-d.REAP_SECONDS
                    for a,b,h,old in zip(now,ends,self.hard,self.current)),"R4G_FINAL_PHASE_WINDOW")
        self.phase="final"


def tighten_worker_deadline(wall,mono):
    update=_DEADLINE_UPDATE.get()
    require(update is not None,"R4G_DEADLINE_CHANNEL")
    update(wall,mono)


def _bounded_work(work, expires, mono_end, *, return_value=False, keep_fds=(), hard_end=None,
                  deadline_updates=False, phase_updates=False):
    """Bound the ENTIRE independent phase operation (including readback and
    publication), not just connector I/O. A single owned worker; no nested
    process, no automatic restart. Never return a late digest.
    """
    import signal
    import socket
    import threading
    from . import md08_f5n_deadline as d
    require(threading.active_count()==1,"DB_R2_CHECKER_THREADS")
    phase_cap=PhaseCutoff(hard_end) if phase_updates and hard_end is not None else None
    def remaining():
        left=min(expires-time.time(),mono_end-time.monotonic())
        if phase_cap is not None:
            left=min(left,phase_cap.current[0]-time.time()-d.REAP_SECONDS,
                     phase_cap.current[1]-time.monotonic()-d.REAP_SECONDS)
        require(left>0,"DB_R2_CHECKER_DEADLINE")
        return left
    remaining()
    require(not (deadline_updates or phase_updates) or hard_end is not None,"R4G_DEADLINE_CHANNEL")
    # Strict callers reserve reaping before the absolute hard deadline.
    if hard_end is not None:
        require(expires <= hard_end[0]-.02 and mono_end <= hard_end[1]-.02,
                "R4G_REAP_RESERVE")
    require(type(keep_fds) is tuple and all(type(fd) is int and fd>2 for fd in keep_fds),
            "R4G_WORKER_FDS")
    parent,child=socket.socketpair()
    owner_pid=os.getpid()
    try:
        pid=os.fork()
    except BaseException:
        parent.close();child.close()
        raise
    if pid==0:
        try:
            parent.close()
            if hard_end is not None:
                import ctypes
                libc=ctypes.CDLL(None,use_errno=True)
                require(libc.prctl(1,signal.SIGKILL,0,0,0)==0 and os.getppid()==owner_pid,
                        "R4G_WORKER_PARENT_DEATH")
            keep=child.fileno()
            for value in os.listdir("/proc/self/fd"):
                number=int(value)
                if number>2 and number!=keep and number not in keep_fds:
                    try:os.close(number)
                    except OSError:pass
            updated=False
            def update(wall,mono):
                nonlocal expires,mono_end,hard_end,updated
                import math
                require(not updated and all(type(x) in (float,int) and math.isfinite(x) for x in (wall,mono))
                        and time.time()+d.REAP_SECONDS<wall<=hard_end[0]
                        and time.monotonic()+d.REAP_SECONDS<mono<=hard_end[1],
                        "R4G_DEADLINE_UPDATE")
                if phase_cap is not None:
                    phase_cap.finalize([wall,mono])
                d._send(child,{"deadline":[wall,mono]},remaining)
                updated=True
                hard_end=(wall,mono)
                if phase_cap is not None:phase_cap.current=hard_end
                expires=min(expires,wall-d.REAP_SECONDS)
                mono_end=min(mono_end,mono-d.REAP_SECONDS)
                remaining()
            def phase_update(phase,wall,mono):
                require(not updated and phase_cap is not None,"R4G_PHASE_CHANNEL")
                remaining()
                phase_cap.advance(phase,[wall,mono])
                d._send(child,{"phase":[phase,wall,mono]},remaining)
                remaining()
            token=_DEADLINE_UPDATE.set(update if deadline_updates else None)
            phase_token=_PHASE_UPDATE.set(phase_update if phase_updates else None)
            try:
                digest=work()
            finally:
                _PHASE_UPDATE.reset(phase_token)
                _DEADLINE_UPDATE.reset(token)
            require(return_value or ops.hex64(digest),"DB_R2_CHECKER_OUTCOME")
            d._send(child,{"receipt":digest},remaining)
        except BaseException as exc:
            try:
                from .md08_f5n_r4g_checker import CleanupHold
                failure={"failure":transition.error_code(exc)}
                if isinstance(exc,CleanupHold):
                    failure.update(primary=exc.primary_code,cleanup=list(exc.cleanup_codes))
                d._send(child,failure,remaining)
            except BaseException:
                pass
            os._exit(1)
        os._exit(0)
    child.close()
    reaped=False
    try:
        result=d._recv(parent,remaining)
        while type(result) is dict and set(result)=={"phase"}:
            data=result["phase"]
            require(phase_cap is not None and type(data) is list and len(data)==3,"R4G_PHASE_CHANNEL")
            phase_cap.advance(data[0],data[1:])
            result=d._recv(parent,remaining)
        if type(result) is dict and set(result)=={"deadline"}:
            import math
            ends=result["deadline"]
            require(deadline_updates and type(ends) is list and len(ends)==2
                    and all(type(x) in (float,int) and math.isfinite(x) for x in ends)
                    and 0<ends[0]<=hard_end[0] and 0<ends[1]<=hard_end[1],
                    "R4G_DEADLINE_UPDATE")
            if phase_cap is not None:phase_cap.finalize(ends)
            hard_end=tuple(ends)
            if phase_cap is not None:phase_cap.current=hard_end
            expires=min(expires,ends[0]-d.REAP_SECONDS)
            mono_end=min(mono_end,ends[1]-d.REAP_SECONDS)
            result=d._recv(parent,remaining)
        while True:
            done,status=os.waitpid(pid,os.WNOHANG)
            if done:
                reaped=True
                if os.WIFEXITED(status) and os.WEXITSTATUS(status)==1 and type(result) is dict:
                    from .md08_f5n_r4g_checker import CleanupHold
                    import re
                    valid=lambda v:type(v) is str and re.fullmatch("[A-Z][A-Z0-9_]{0,63}",v)
                    if set(result)=={"failure","primary","cleanup"} and valid(result["failure"]) and valid(result["primary"]) and type(result["cleanup"]) is list and all(valid(x) for x in result["cleanup"]):
                        raise CleanupHold(transition.tx.Hold(result["primary"]) if result["primary"]!="NONE" else None,result["cleanup"])
                    if set(result)=={"failure"} and valid(result["failure"]):
                        raise transition.tx.Hold(result["failure"])
                require(os.WIFEXITED(status) and os.WEXITSTATUS(status)==0
                        and type(result) is dict and set(result)=={"receipt"}
                        and (return_value or ops.hex64(result["receipt"])),"DB_R3_CHECKER_WORKER")
                remaining()
                return result["receipt"]
            time.sleep(min(.01,remaining()))
    finally:
        parent.close()
        if not reaped:
            try:
                try:os.kill(pid,signal.SIGKILL)
                except ProcessLookupError:pass
                end=time.monotonic()+d.REAP_SECONDS
                if hard_end is not None:end=min(end,hard_end[1])
                kill_wall=hard_end[0] if hard_end is not None else float("inf")
                if phase_cap is not None:
                    end=min(end,phase_cap.current[1]);kill_wall=min(kill_wall,phase_cap.current[0])
                while time.monotonic()<end and time.time()<kill_wall:
                    done,_=os.waitpid(pid,os.WNOHANG)
                    if done:
                        reaped=True
                        break
                    left=end-time.monotonic()
                    left=min(left,kill_wall-time.time())
                    if left>0:time.sleep(min(.01,left))
            except OSError:
                require(False,"DB_R2_CHECKER_UNREAPED")
            require(reaped,"DB_R2_CHECKER_UNREAPED")


def serve_reviewed_r2(review_sha, connect, listener, *, open_service=None, admin_observer=None):
    """Independent root launch API for the candidate engine. No automatic
    launcher/install, no approval issuance. A root-owned exact listener must
    already be provided by the separately reviewed deployment.
    """
    import socket
    from . import md08_f5n_deadline as d, md08_f5n_ready as ready
    require(d.LIVE_ENABLED, "DB_R2_LIVE_OFF")
    require(os.geteuid() == 0 and ops.hex64(review_sha), "DB_OBSERVER_SCOPE")
    launched_wall,launched_mono=time.time(),time.monotonic()
    from . import md08_f5n_r4g_checker as check
    from .md08_f5n_r4g_connect import Connections, BoundedMonitorClient
    concrete = type(getattr(connect,"__self__",None)) is Connections
    path=ready.channel_path(review_sha)
    def startup():
        transition._runtime_off()
        review,document,pin=_review(review_sha)
        prearm.verify_runtime(document)
        if concrete:
            adapter=connect.__self__
            require(connect==adapter.admin and open_service==adapter.service
                    and admin_observer==adapter.observer and adapter.review==review
                    and adapter.document==document,"R4G_CONNECT_BINDING")
        else:
            for opener in (connect,open_service,admin_observer):
                _verify_connector(opener)
        timing_pin,_=ready.load_timing(transition.REVIEW_DIR,document)
        refresh_pin=ready.load_refresh(transition.REVIEW_DIR,document)
        root_parents(path.parent)
        info=path.lstat()
        require(stat.S_ISSOCK(info.st_mode) and info.st_uid==0 and info.st_gid==1000
                and stat.S_IMODE(info.st_mode)==0o660,"DB_R2_CHECKER_SOCKET")
        expires=min(launched_wall+60,review["expires"],prearm.observation_epoch(document)+60)
        return {"review":review,"document":document,"pin":pin,"timing_pin":timing_pin,
                "refresh_pin":refresh_pin,"socket":list(prearm._sig(info)),"expires":expires}
    startup_result=_bounded_work(startup,launched_wall+2,launched_mono+2,
            hard_end=(launched_wall+2.2,launched_mono+2.2),return_value=True)
    review,document,pin,timing_pin,refresh_pin=(startup_result[k] for k in
            ("review","document","pin","timing_pin","refresh_pin"))
    bound=ready.binding(review_sha,pin,document,timing_pin,refresh_pin)
    require(type(listener) is socket.socket and listener.family==socket.AF_UNIX
            and listener.getsockname()==str(path),"DB_R2_CHECKER_SOCKET")
    expires=startup_result["expires"]
    end=launched_mono+expires-launched_wall
    common_cap=None
    def remaining():
        left = min(expires-time.time(),end-time.monotonic())
        if common_cap is not None:
            left=min(left,common_cap["wall_end"]-time.time(),common_cap["monotonic_end"]-time.monotonic())
        require(left > 0,"DB_R2_CHECKER_DEADLINE")
        return left
    from . import md08_f5n_authority as authority
    from .md08_path_contracts import host_layout
    from types import SimpleNamespace
    checker_pid=os.getpid()
    machine = SimpleNamespace(root=WATCHDOG, paths=host_layout(Path("/home/ramza")),
                              config=transition.REVIEW_DIR, review=review, review_sha=review_sha,
                              prearm_sha=pin, prearm_document=document)
    def authorize(phase, expected, parent_pid):
        require(_review(review_sha) == (review,document,pin),"DB_R3_REVIEW_DRIFT")
        witness, left = authority.state(machine,parent_pid,checker_pid,phase)
        raw = encode(witness)
        require(left > 0 and expected == ops.digest(raw),"DB_R3_WITNESS_BINDING")
        path = authority.root_path(review_sha,phase)
        _publish_once(path.parent,path.name,raw,uid=0)
        authority.confirm(machine,parent_pid,checker_pid,phase)
        return expected

    def publish(phase, expected, parent_pid):
        authority.confirm(machine,parent_pid,checker_pid,phase)
        require(_review(review_sha) == (review,document,pin)
                and ready.load_timing(transition.REVIEW_DIR,document)[0] == timing_pin
                and ready.load_refresh(transition.REVIEW_DIR,document) == refresh_pin,
                "DB_R2_CHECKER_DRIFT")
        request = _phase_records(review,review_sha,phase,pin,document,r2_bound=bound,checker_pid=checker_pid)
        require(expected == ops.digest(encode(request))
                and request["expires"] <= request["wall_end"]-d.FINAL_SECONDS
                and request["phase_monotonic_end"] <= request["monotonic_end"]-d.FINAL_SECONDS,
                "DB_R2_CHECKER_REQUEST")
        proof_path = transition._proof_path(review_sha,phase)
        require(not os.path.lexists(proof_path),"DB_OBSERVER_REPLAY")
        _publish_once(proof_path.parent,proof_path.name+".attempt",encode({
            "purpose":prearm.PURPOSE,"review_sha":review_sha,"phase":phase,
            "request_sha":expected}),uid=0)
        # This entire callback already runs in the single bounded worker.
        # Do not fork a grandchild or leave a connector after worker termination.
        started=time.time()
        with check.reviewed_connections(review,request["phase_monotonic_end"],
                connect,open_service,admin_observer,peers=True) as (admin,connections):
            proof=transition.independent_receipt(review,review_sha,phase,admin,
                {role:connections[role] for role in check.ROLES},started)
            transition.verify_receipt(proof,review,review_sha,phase,request["generation"],
                    request["hba"],request["reload"],request["phase_started"],time.time())
            proof["peer_observation"] = check.peer_observation(admin,connections["relay"],
                connections["comparison"],review,comparison_address=check._comparison(review),
                begun=started,guard=lambda:check._remaining(request["phase_monotonic_end"],request["expires"]),
                expected_loaded=(proof["generation"],proof["hba"],proof["reload"]))
        authority.confirm(machine,parent_pid,checker_pid,phase)
        proof["observed"] = time.time()
        transition.verify_receipt(proof,review,review_sha,phase,request["generation"],
                    request["hba"],request["reload"],request["phase_started"],time.time())
        proof["request_sha"] = expected
        require(_review(review_sha) == (review,document,pin)
                and _phase_records(review,review_sha,phase,pin,document,r2_bound=bound,checker_pid=checker_pid) == request,
                "DB_OBSERVER_DRIFT")
        prearm.verify_request_receipt(proof,request,review,review_sha,phase,
            now=time.time(),monotonic=time.monotonic())
        raw = encode(proof)
        require(len(raw)<=8192,"DB_OBSERVER_RECEIPT_CAP")
        _publish_once(proof_path.parent,proof_path.name,raw,uid=0)
        prearm.verify_request_receipt(proof,request,review,review_sha,phase,
            now=time.time(),monotonic=time.monotonic())
        return ops.digest(raw)
    def catalog(phase, expected, parent_pid):
        """One additional independent readback AFTER ACL commit/reload. No SQL mutation."""
        authority.confirm(machine,parent_pid,checker_pid,phase)
        require(_review(review_sha) == (review,document,pin), "R4G_CATALOG_REVIEW_DRIFT")
        path = WATCHDOG/check.CATALOG_REQUESTS[phase]
        phase_path = WATCHDOG/d.PHASE_RECORDS[phase]
        req, raw = _read_user(path)
        phase_record, phase_raw = _read_user(phase_path)
        proof, proof_identity = transition._root_record_snapshot(transition._proof_path(review_sha,phase))
        require(expected == ops.digest(raw), "R4G_CATALOG_REQUEST_PIN")
        check.validate_catalog_request(req,phase,review_sha,review,proof,phase_record,
                                       now=time.time(),mono=time.monotonic())
        def acl_state():
            if phase == "forward":
                intent, intent_raw = _read_user(WATCHDOG/transition.ACL_INTENT,65536)
                approved, ready_raw = _read_user(WATCHDOG/transition.ACL_READY,65536)
                committed, commit_raw = _read_user(WATCHDOG/transition.ACL_COMMIT,65536)
                require(intent["review_sha"] == review_sha and approved == committed
                        and approved["intent"] == ops.digest(intent_raw)
                        and intent["installed_catalog"] == review["installed_catalog"]
                        and req["loaded"] == [intent["generation"],intent["hba"],intent["reload"]],
                        "R4G_CATALOG_ACL_COMMIT")
                return (intent_raw,ready_raw,commit_raw)
            inverse = WATCHDOG/transition.ACL_INVERSE
            if os.path.lexists(inverse):
                value, data = _read_user(inverse,65536)
                intent, intent_raw = _read_user(WATCHDOG/transition.ACL_INTENT,65536)
                approved, ready_raw = _read_user(WATCHDOG/transition.ACL_READY,65536)
                require(req["expected"] == "inverse" and value ==
                        {"ready":approved,"review_sha":review_sha,"phase":"acl-inverse"}
                        and intent["review_sha"] == review_sha
                        and approved["intent"] == ops.digest(intent_raw)
                        and intent["baseline_catalog"] == review["baseline_catalog"]
                        and intent["installed_catalog"] == review["installed_catalog"],
                        "R4G_CATALOG_ACL_INVERSE")
                return (data,intent_raw,ready_raw)
            require(req["expected"] == "baseline", "R4G_CATALOG_ACL_INVERSE")
            return ()
        state = acl_state()
        def guard():
            return check._remaining(req["mono_end"],req["expires"])
        guard()
        out = check.catalog_path(review_sha,phase)
        require(not os.path.lexists(out),"R4G_CATALOG_REPLAY")
        _publish_once(out.parent,out.name+".attempt",encode({
            "purpose":check.CATALOG_PURPOSE,"run":review_sha,"phase":phase,
            "request_sha":expected,"production_admission":"HOLD"}),uid=0)
        guard()
        with check.reviewed_connections(review,req["mono_end"],connect,open_service,
                                        admin_observer,catalog_only=True) as (admin,connections):
            observation = check.catalog_observation(admin,review,req["expected"],guard)
        from .md08_f5n_r4g_trace import pair
        seen_wall,seen_mono = pair()
        receipt = check.catalog_receipt(req,observation,seen_wall,seen_mono)
        check.verify_catalog_receipt(receipt,req,review)
        authority.confirm(machine,parent_pid,checker_pid,phase)
        require(_review(review_sha) == (review,document,pin)
                and _read_user(path) == (req,raw) and _read_user(phase_path) == (phase_record,phase_raw)
                and transition._root_record_snapshot(transition._proof_path(review_sha,phase)) ==
                (proof,proof_identity) and acl_state() == state,"R4G_CATALOG_REQUEST_DRIFT")
        guard()
        result = encode(receipt)
        _publish_once(out.parent,out.name,result,uid=0)
        guard()
        return ops.digest(result)

    from . import md08_f5n_r4g_sessions as sessions
    # The parent owns one already established monitor through both phases.
    # Never use its inherited driver fd in a forked child.
    monitor=admin_observer(end)
    try:
        require(type(monitor) is BoundedMonitorClient,"R4G_CHECKER_BOUNDED_MONITOR_REQUIRED")
        monitor_pid=check._driver_pid(monitor)
        def confirm_monitor():
            require(check._admin(monitor,review,remaining)==monitor_pid,"R4G_CHECKER_MONITOR")
            return ops.digest(encode(monitor_pid))
        _bounded_work(confirm_monitor,min(expires-.2,time.time()+1),
            min(end-.2,time.monotonic()+1),hard_end=(expires,end),keep_fds=(monitor.sock.fileno(),))
    except BaseException:
        monitor.close()
        raise
    sequence=0
    def common_record():
        common,_=_read_user(WATCHDOG/prearm.BUDGET_RECORD)
        prearm.verify_budget_record(common,common,review_sha,pin,document)
        require(common["wall_end"]<=expires and common["monotonic_end"]<=end,
                "R4G_COMMON_EXTENSION")
        return common

    def owned_work(phase,operation,work, wall_end, mono_end):
        nonlocal sequence,common_cap
        from .md08_f5n_r4g_checker import _remaining
        # Read the durable reservation in the bounded worker, never rebase.
        now_common=_bounded_work(common_record,wall_end-.15,mono_end-.15,
                                 hard_end=(wall_end-.05,mono_end-.05),return_value=True)
        require(common_cap is None or common_cap==now_common,"R4G_COMMON_DRIFT")
        common_cap=now_common
        wall_end=min(wall_end,common_cap["wall_end"])
        mono_end=min(mono_end,common_cap["monotonic_end"])
        _remaining(mono_end,wall_end)
        monitor.tighten(mono_end,wall_end)
        sequence+=1
        # Root proof directory, separate from user-controlled watchdog.
        return sessions.bounded_scoped_work(path.parent/("r4g-"+review_sha+"-sessions-"+str(sequence)),
                        review_sha,review,phase,operation,monitor,work,wall_end,mono_end,_bounded_work)
    from . import md08_f5n_r4g_terminal as terminal

    def finalize(phase, expected, parent_pid, wall_end, mono_end, catalog_sha):
        require(common_cap is not None,"R4G_TERMINAL_NO_COMMON")
        wall_end=min(wall_end,common_cap["wall_end"])
        mono_end=min(mono_end,common_cap["monotonic_end"])
        def snapshot():
            value,raw=_read_user(WATCHDOG/terminal.INTENT)
            require(expected==ops.digest(raw) and common_record()==common_cap and
                    value["catalog_sha"]==catalog_sha,"R4G_TERMINAL_INTENT_DRIFT")
            req,req_raw=_read_user(WATCHDOG/check.CATALOG_REQUESTS[phase])
            catalog_record,catalog_identity=transition._root_record_snapshot(check.catalog_path(review_sha,phase))
            require(ops.digest(encode(catalog_record))==catalog_sha,"R4G_TERMINAL_CATALOG_DRIFT")
            check.verify_catalog_receipt(catalog_record,req,review)
            require(_read_user(WATCHDOG/check.CATALOG_REQUESTS[phase])==(req,req_raw) and
                    transition._root_record_snapshot(check.catalog_path(review_sha,phase))==
                    (catalog_record,catalog_identity),"R4G_TERMINAL_CATALOG_DRIFT")
            terminal.validate_intent(value,review_sha,phase,common_cap,now=time.time(),
                mono=time.monotonic(),expires=wall_end,mono_end=mono_end)
            authority.verify_review_pins(machine)
            authority.verify_ready_pins(bound)
            witness,_=authority.read_root(review_sha,phase)
            authority.verify_publication_owners(machine,witness,parent_pid,checker_pid)
            require(witness["binding"]==bound and
                    witness["common_sha"]==ops.digest(encode(common_cap))
                    and not os.path.lexists(WATCHDOG/transition.RESULT)
                    and not os.path.lexists(WATCHDOG/d.LATE_RECORD)
                    and (phase=="inverse")==os.path.lexists(WATCHDOG/transition.INVERSE)
                    and (phase=="forward" or _read_user(WATCHDOG/transition.INVERSE)[0]==
                         {"review_sha":review_sha,"phase":"inverse"}),
                    "R4G_TERMINAL_OWNERSHIP")
            return value
        value=_bounded_work(snapshot,wall_end-.4,mono_end-.4,
                             hard_end=(wall_end-.25,mono_end-.25),return_value=True)
        # Leave time for stable root publication, readback and final ACK.
        monitor.tighten(mono_end-.5,wall_end-.5)
        try:
            observed=_bounded_work(monitor.finish,wall_end-.6,mono_end-.6,
                hard_end=(wall_end-.4,mono_end-.4),keep_fds=(monitor.sock.fileno(),),
                return_value=True)
        finally:
            monitor.invalid=True
            monitor.close()
        def publish_terminal():
            require(snapshot()==value,"R4G_TERMINAL_INTENT_DRIFT")
            receipt={"purpose":terminal.PURPOSE,"run":review_sha,"phase":phase,
                "intent_sha":expected,"monitor":observed,"observed":time.time(),
                "observed_mono":time.monotonic(),"production_admission":"HOLD"}
            digest=terminal.verify_receipt(receipt,value,monitor_pid,now=time.time(),mono=time.monotonic())
            out=terminal.root_path(review_sha)
            _publish_once(out.parent,out.name,encode(receipt),uid=0)
            require(transition._root_record_snapshot(out)[0]==receipt and snapshot()==value,
                    "R4G_TERMINAL_RECEIPT_DRIFT")
            return digest
        return _bounded_work(publish_terminal,wall_end-.2,mono_end-.2,
                             hard_end=(wall_end-.05,mono_end-.05))

    channels = {}
    try:
        for phase in ready.PHASES:
            listener.settimeout(remaining())
            channel, _ = listener.accept()
            channels[phase] = channel
            def socket_recheck():
                require(startup_result["socket"]==list(prearm._sig(path.lstat())),"DB_R2_CHECKER_SOCKET_DRIFT")
                return ops.digest(encode(startup_result["socket"]))
            _bounded_work(socket_recheck,min(expires-.2,time.time()+.5),
                min(end-.2,time.monotonic()+.5),hard_end=(expires,end))
        require(ops.hex64(ready.serve_channels(channels,bound,authorize,publish,remaining=remaining,run=_bounded_work,catalog=catalog,run_scoped=owned_work,finalize=finalize)),
                "R4G_TERMINAL_MISSING")
        remaining()
    finally:
        for channel in channels.values(): channel.close()
        monitor.close()


def serve_concrete_r4g(review_sha, listener):
    """Fixed reviewed adapter, no setup/launch/authorization side effect."""
    from .md08_f5n_r4g_connect import Connections
    from . import md08_f5n_deadline as d
    require(d.LIVE_ENABLED,"DB_R2_LIVE_OFF")
    wall,mono=time.time(),time.monotonic()
    prepared=_bounded_work(lambda:list(_review(review_sha)),wall+2,mono+2,
                           hard_end=(wall+2.2,mono+2.2),return_value=True)
    review,document,_=prepared
    adapter=Connections(review,document)
    return serve_reviewed_r2(review_sha,adapter.admin,listener,
                             open_service=adapter.service,admin_observer=adapter.observer)
