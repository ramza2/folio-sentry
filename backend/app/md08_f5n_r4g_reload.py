"""Fixed lab-local reload boundary (no approval or production entry).

The UID1000 actor publishes exact owned config bytes; the root runner may
signal only the reviewed isolated PG17 socket. A separate read-only admin
samples the loaded generation, and the preexisting monitor checks closure
of the transient write connection. No guessed receipt or repeated reload.
"""
import json
import math
import os
import stat
import time

from . import md08_f5d_ops as ops, md08_f5n_deadline as d
from . import md08_f5n_r4g_lab as lab, md08_f5n_r4g_owner as owner
from . import md08_f5n_r4g_owner_wire as wire, md08_f5n_r4g_checker as check
from . import md08_f5n_r4g_validation as v, md08_f5n_ownership as own
from .md08_f5d_evidence import encode
from .md08_f5d_transition import Hold, Config, require

RELOAD = "SELECT pg_reload_conf()"
# Fixed catalogue/file metadata; never read the private key, password file,
# arbitrary file name, or data directory contents.
STATE_SQL = """SELECT
extract(epoch FROM pg_conf_load_time())::float8,
encode(sha256(pg_read_binary_file(current_setting('hba_file'),0,1048577)),'hex'),
encode(sha256(pg_read_binary_file('/run/f5n-r4g-validation/config/md08-tls.conf',0,1048577)),'hex'),
current_setting('ssl')='on',
NOT EXISTS(SELECT FROM pg_hba_file_rules WHERE error IS NOT NULL),
NOT EXISTS(SELECT FROM pg_file_settings WHERE error IS NOT NULL)"""


def state(db, guard):
    row = check._query(db, STATE_SQL, guard)
    require(len(row)==6 and type(row[0]) in (float,int) and
            math.isfinite(row[0]) and row[0]>0 and all(ops.hex64(x) for x in row[1:3])
            and all(type(x) is bool for x in row[3:]),
            "R4G_R10_RELOAD_STATE")
    return row


def _control_once(path, raw):
    """New, content-only root control visible to UID1000 (not a secret).
    Root-private journal and evidence modes are unchanged. Never overwrite.
    """
    require(path.parent==owner.ROOT and path.resolve()==path and os.geteuid()==0,
            "R4G_R10_CONTROL_DIRECTORY")
    root_id=owner.runtime_root()
    require(type(raw) is bytes and 0<len(raw)<=65536,"R4G_R10_CONTROL_BYTES")
    require(not os.path.lexists(path) and not os.path.lexists(path.with_suffix(".sha256")),
            "R4G_R10_CONTROL_REPLAY")
    for name,data in ((path,raw),(path.with_suffix(".sha256"),(ops.digest(raw)+"\n").encode())):
        fd=os.open(name,os.O_WRONLY|os.O_CREAT|os.O_EXCL|os.O_NOFOLLOW|os.O_CLOEXEC,0o600)
        try:
            first=os.fstat(fd)
            require(first.st_uid==0 and first.st_nlink==1 and stat.S_ISREG(first.st_mode),
                    "R4G_R10_CONTROL_ID")
            require(os.write(fd,data)==len(data),"R4G_R10_CONTROL_SHORT")
            os.fchmod(fd,0o644)
            os.fsync(fd)
            require(v.p._sig(os.fstat(fd))==v.p._sig(name.lstat()),"R4G_R10_CONTROL_DRIFT")
        finally:os.close(fd)
        ops.sync(path.parent)
        require(owner.runtime_root()==root_id,"R4G_R10_CONTROL_DIRECTORY_DRIFT")
    require(owner._root_control(path)==raw,"R4G_R10_CONTROL_READBACK")


class ReloadCoordinator:
    """One forward and at most one exact inverse under the SAME budget.

    Neither the owner ACK nor pg_reload_conf() alone is proof of load.
    Unknown publication/dispatch/load remains unresolved; do not try again.
    """
    def __init__(self, machine, client, admin, monitor):
        from .md08_f5n_r4g_connect import BoundedMonitorClient
        require(v.LAB_EXECUTION_READY and not d.LIVE_ENABLED and not ops.ENABLED and
                type(client) is wire.Client and type(monitor) is BoundedMonitorClient and
                machine.manifest["run"]==client.run==monitor.run and
                machine.review["approval"] is None and machine.independent_sql is True,
                "R4G_R10_RELOAD_OFF")
        require(check._admin(admin,machine.review,machine.require_budget)!=monitor.info.backend_pid,
                "R4G_R10_RELOAD_ADMIN_ALIAS")
        self.machine,self.client,self.admin,self.monitor=machine,client,admin,monitor
        self.attempts=set()
        self.loaded={}
        self.seal=None
        self.originals={}
        self.unresolved=False

    def _guard(self):
        self.machine.scope_guard()
        lab._write_scope(self.machine.manifest,self.machine.raw_manifest,self.machine.manifest_pin,
                         self.machine.namespace_facts,self.machine.root,self.machine.require_budget)
        return self.machine.require_budget()

    def _identity(self):
        seen=lab.identity(self.admin,self.machine.manifest,self._guard)
        require(seen["generation"]==self.machine.review["sql_generation"],
                "R4G_R10_RELOAD_GENERATION")
        return seen

    def _mirror(self, phase, pending, *, finished):
        """Copy fixed canonical originals from the authenticated owner RPC.
        Existing records are only read and compared, never overwritten.
        """
        records=self.client.records(phase)
        names={own.slot(phase,k,a) for k in ("hba","tls","reload") for a in ("intent","receipt")}
        if not finished:names.remove(own.slot(phase,"reload","receipt"))
        require(type(records) is dict and set(records)==names,"R4G_R10_RELOAD_RECORD_SET")
        binding={"review_sha":self.machine.review_sha,"db_cid":self.machine.review["db_cid"],
                 "sql_generation":self.machine.review["sql_generation"]}
        for name,value in records.items():
            require(type(value) is dict and value["binding"]==binding and value["phase"]==phase,
                    "R4G_R10_RELOAD_RECORD_BINDING")
        require(records[own.slot(phase,"reload","intent")]=={"binding":binding,"phase":phase,**pending},
                "R4G_R10_RELOAD_ORIGINAL_INTENT")
        for kind in ("hba","tls","reload"):
            intent=records[own.slot(phase,kind,"intent")]
            receipt=records.get(own.slot(phase,kind,"receipt"))
            if receipt is not None:
                require(receipt["intent"]==ops.digest(encode({k:x for k,x in intent.items() if k not in ("phase","binding")})),
                        "R4G_R10_RELOAD_ORIGINAL_RECEIPT")
        self._guard()
        for name,value in sorted(records.items()):
            path=self.machine.root/name;raw=encode(value)
            if name in self.originals:
                require(own.read_record(self.machine.root,name)==self.originals[name] and
                        self.originals[name][0]==raw,"R4G_R10_RELOAD_RECORD_DRIFT")
            else:
                ops.once(path,raw)
                self.originals[name]=own.read_record(self.machine.root,name)
                require(self.originals[name][0]==raw,"R4G_R10_RELOAD_RECORD_READBACK")
        self._guard()
        require(self.client.records(phase)==records,"R4G_R10_RELOAD_OWNER_DRIFT")
        return records

    def apply(self, phase, old, new):
        m=self.machine
        require(phase in ("forward","inverse") and phase==m.budget.phase and
                phase not in self.attempts and not self.unresolved and
                (phase=="forward" or "forward" in self.loaded) and
                type(old) is Config and type(new) is Config and old!=new,
                "R4G_R10_RELOAD_PHASE")
        old_kind,new_kind=("baseline","candidate") if phase=="forward" else ("candidate","baseline")
        def hashes(config,kind):
            values=ops.digest(config.hba),ops.digest(config.tls)
            require(values==(m.review[kind+"_hba"],m.review[kind+"_tls"]),
                    "R4G_R10_RELOAD_TARGET")
            return values
        prior,target=hashes(old,old_kind),hashes(new,new_kind)
        self._guard()
        before_id=self._identity()
        before=state(self.admin,self._guard)
        prior_meta=lab.loaded_metadata(self.admin)
        require(before[1:3]==prior and before[3:]==(phase=="inverse",True,True)
                and prior_meta[2]==before[0],"R4G_R10_RELOAD_BASELINE")
        if phase=="inverse":
            require(self.loaded["forward"]==(before,prior_meta),"R4G_R10_RELOAD_DRIFT")
        self.attempts.add(phase)
        self.unresolved=True  # includes an uncertain owner response
        run=m.manifest["run"]
        path=owner.ROOT/("owner-phase-"+run+"-"+phase+".json")
        _control_once(path,encode({"run":run,"phase":phase,"owner_pin":self.client.identity["review_pin"],
              "wall_end":m.budget.phase_wall_end,"mono_end":m.budget.phase_mono_end}))
        pending=self.client.publish(phase,old,new)
        require(type(pending) is dict and set(pending)=={"before","files","directory"} and
                pending["before"]["epoch"]==before[0] and
                pending["before"]["generation"]==prior_meta[0] and
                ops.hex64(pending["files"]) and self.client.pending()==pending,
                "R4G_R10_RELOAD_INTENT")
        # Publication may dirty the load; do not use loaded_metadata until
        # after the actual server reload. Still require exact files and old epoch.
        dirty=state(self.admin,self._guard)
        require(dirty[0]==before[0] and dirty[1:3]==target and dirty[4:]==(True,True)
                and self._identity()==before_id,"R4G_R10_RELOAD_PUBLICATION")
        originals=self._mirror(phase,pending,finished=False)
        record={"review_sha":run,"phase":phase,
                "intent_sha":ops.digest(encode(originals[own.slot(phase,"reload","intent")])),
                "production_admission":"HOLD"}
        self._guard()
        intent=m.root/d.RELOAD_DISPATCH[phase]
        ops.once(intent,encode(record))
        begun=time.time()
        pids=[]
        primary=None
        try:
            with lab.write_admin(m.manifest,m.raw_manifest,m.manifest_pin,m.namespace_facts,
                    m.root,m.budget.phase_mono_end,m.budget.phase_wall_end,
                    on_connected=pids.append) as (db,seen):
                require(len(pids)==1 and seen["pid"]==pids[0] and
                        seen["generation"]==before_id["generation"] and
                        self.client.pending()==pending and
                        state(self.admin,self._guard)==dirty,
                        "R4G_R10_RELOAD_PRE_DISPATCH")
                self._guard()
                require(v._read(intent,65536)==encode(record),"R4G_R10_RELOAD_INTENT_DRIFT")
                require(db.execute(RELOAD).fetchone()==(True,),"R4G_R10_RELOAD_DISPATCH")
        except BaseException as exc:
            primary=exc
            raise
        finally:
            # No reconnect and no inference based on a context manager return.
            try:
                require(len(pids)==1 and self.monitor.prove_absent(pids[0],begun,
                      m.budget.phase_wall_end,m.budget.phase_mono_end),
                      "R4G_R10_RELOAD_SESSION_UNRESOLVED")
            except BaseException:
                m.session_unreaped=True
                if primary is not None:
                    raise check.CleanupHold(primary,["RELOAD_SESSION_UNRESOLVED"]) from None
                raise Hold("R4G_R10_RELOAD_SESSION_UNRESOLVED") from None
        while True:
            self._guard()
            current=state(self.admin,self._guard)
            require(current[1:3]==target and current[4:]==(True,True) and
                    current[0]>=before[0] and self._identity()==before_id and
                    self.client.pending()==pending,"R4G_R10_RELOAD_DRIFT")
            if current[0]>before[0]:
                require(current[3] is (phase=="forward"),"R4G_R10_RELOAD_SSL")
                actual=lab.loaded_metadata(self.admin)
                require(actual[2]==current[0] and state(self.admin,self._guard)==current,
                        "R4G_R10_RELOAD_LOADED")
                break
            time.sleep(min(.01,self._guard()))
        loaded={"run":run,"phase":phase,"intent":ops.digest(encode(pending)),
                "epoch":current[0],"generation":actual[0],"production_admission":"HOLD"}
        _control_once(owner.ROOT/("loaded-"+run+"-"+phase+".json"),encode(loaded))
        ack=self.client.loaded(current[0],actual[0])
        require(ack=={"epoch":current[0],"generation":actual[0],"files":pending["files"]}
                and state(self.admin,self._guard)==current and
                lab.loaded_metadata(self.admin)==actual and self._identity()==before_id,
                "R4G_R10_RELOAD_ACK")
        self._mirror(phase,pending,finished=True)
        self.loaded[phase]=(current,actual)
        if phase=="forward":self.seal=self.client.seal()
        self.unresolved=False
        return {"generation":actual[0],"hba":actual[1],"reload":current[0],"config_seal":self.config_seal()}

    def config_seal(self):
        """SQL child can corroborate immutable originals without inheriting
        the owner IPC or an admin driver descriptor."""
        require(not self.unresolved and self.seal is not None and
                all(own.read_record(self.machine.root,k)==v for k,v in self.originals.items()),
                "R4G_R10_RELOAD_RECORD_DRIFT")
        return self.seal

    def verify(self, db):
        """SQL transaction boundary also verifies exact independently loaded state."""
        require(not self.unresolved and "forward" in self.loaded and self.seal is not None,
                "R4G_R10_RELOAD_UNRESOLVED")
        current,meta=self.loaded["forward"]
        require(state(db,self._guard)==current and lab.loaded_metadata(db)==meta,
                "R4G_R10_RELOAD_SQL_DRIFT")
        return {"generation":meta[0],"hba":meta[1],"reload":current[0],"config_seal":self.config_seal()}
