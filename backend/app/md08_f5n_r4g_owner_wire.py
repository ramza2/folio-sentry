"""Fixed isolated UID1000 configuration-owner wire protocol.

The independently pinned role owns one ConfigOwner for its lifetime. Inputs
are bounded exact bytes and phase names only, never file paths, SQL or
arbitrary calls. Neither endpoint reloads PostgreSQL or issues approval.
"""
import base64
import json
import os
import socket
import stat
import time

from . import md08_f5d_ops as ops, md08_f5n_deadline as d
from . import md08_f5d_transition as tx, md08_f5n_r4g_validation as v
from . import md08_f5n_r4g_checker as check, md08_f5n_r4g_owner as owner
from .md08_f5d_evidence import encode
from .md08_f5n_authority import process_identity,validate_process_identity
from .md08_f5n_ready import peer
from .md08_f5i_access import file_identity

SOCKET=owner.JOURNALS/"owner.sock"
MAX_CONFIG=8192

def endpoint(run):
    # Abstract Linux socket: the cap-zero runner never traverses or writes
    # the UID1000 private journal. Both roles share the pinned net namespace.
    tx.require(ops.hex64(run),"R4G_R10_OWNER_ENDPOINT")
    return "\0f5n-r4g-owner-"+run



def parse_config(value):
    tx.require(type(value) is dict and set(value)=={"hba","tls"},"R4G_R9_OWNER_CONFIG")
    def content(text):
        tx.require(type(text) is str and len(text)<=4*((MAX_CONFIG+2)//3),"R4G_R9_OWNER_CONFIG")
        raw=base64.b64decode(text,validate=True)
        tx.require(len(raw)<=MAX_CONFIG and base64.b64encode(raw).decode()==text,"R4G_R9_OWNER_CONFIG")
        return raw
    return tx.Config(content(value["hba"]),content(value["tls"]))


def config_wire(config):
    tx.require(type(config) is tx.Config and max(len(config.hba),len(config.tls))<=MAX_CONFIG,
               "R4G_R9_OWNER_CONFIG")
    return {k:base64.b64encode(getattr(config,k)).decode() for k in ("hba","tls")}


def authority(run):
    pinpath=owner.ROOT/("owner-peer-"+run+".json")
    raw=owner._root_control(pinpath);value=json.loads(raw)
    tx.require(encode(value)==raw and set(value)=={"run","runner","owner","review_pin","epoch",
               "generation","production_admission"} and value["run"]==run
               and value["production_admission"]=="HOLD"
               and ops.hex64(value["review_pin"]) and ops.hex64(value["generation"])
               and type(value["epoch"]) in (int,float) and value["epoch"]>0,
               "R4G_R9_OWNER_AUTHORITY")
    for role in ("runner","owner"):validate_process_identity(value[role])
    tx.require(value["runner"]["pid"]!=value["owner"]["pid"]
               and value["runner"]["boot"]==value["owner"]["boot"],"R4G_R9_OWNER_ALIAS")
    return value,raw


def socket_signature():
    path=SOCKET
    first=path.lstat(); parent=path.parent.lstat()
    tx.require(path.resolve(strict=True)==path and stat.S_ISSOCK(first.st_mode)
               and stat.S_IMODE(first.st_mode)==0o600 and first.st_uid==1000
               and stat.S_ISDIR(parent.st_mode) and parent.st_uid==1000
               and stat.S_IMODE(parent.st_mode)==0o700,"R4G_R9_OWNER_SOCKET")
    return file_identity(first),file_identity(parent)[:6]


def serve(run,listener,wall_end,mono_end):
    """Actual fixed UID1000 endpoint, never launched by development tests."""
    review,review_pin=owner._review(run)
    expected,raw=authority(run)
    tx.require(expected["review_pin"]==review_pin and process_identity(os.getpid())==expected["owner"]
               and type(listener) is socket.socket and listener.family==socket.AF_UNIX
               and listener.getsockname()==os.fsencode(endpoint(run)),"R4G_R9_OWNER_ENDPOINT")
    def guard():
        tx.require(owner._review(run)==(review,review_pin) and authority(run)==(expected,raw)
                   and listener.getsockname()==os.fsencode(endpoint(run)),"R4G_R9_OWNER_DRIFT")
        return check._remaining(mono_end,wall_end)
    listener.settimeout(guard())
    channel,_=listener.accept()
    with channel:
        tx.require(process_identity(peer(channel,0))==expected["runner"],"R4G_R9_OWNER_PEER")
        # Client connects during lab.build, before Deadline.reserve. The owner
        # 55s mutation window must start at the first command so the 23s phase
        # end still leaves the 32s inverse/final reserve.
        config=_DeferredOwner(run,expected["epoch"],expected["generation"],wall_end,mono_end)
        return serve_owned(config,channel,guard,expected["runner"])


class _DeferredOwner:
    """Create ConfigOwner on the first authenticated command, not at accept."""
    def __init__(self,run,epoch,generation,wall_end,mono_end):
        self._run,self._epoch,self._generation=run,epoch,generation
        self._wall_end,self._mono_end=wall_end,mono_end
        self._config=None

    def _ready(self):
        if self._config is None:
            wall=min(self._wall_end,time.time()+55.)
            mono=min(self._mono_end,time.monotonic()+55.)
            self._config=owner.ConfigOwner(self._run,self._epoch,self._generation,wall,mono)
        return self._config

    def __getattr__(self,name):
        return getattr(self._ready(),name)


def serve_owned(config,channel,guard,runner):
    """Bounded exact command state machine; no retry after unknown result."""
    sequence=0
    while True:
        request=d._recv(channel,guard)
        tx.require(type(request) is dict and type(request.get("sequence")) is int
                   and request["sequence"]==sequence+1
                   and request.get("run")==config.run and
                   process_identity(peer(channel,0))==runner,"R4G_R9_OWNER_SEQUENCE")
        sequence+=1
        op=request.get("op")
        common={"run","sequence","op"}
        if op=="publish":
            tx.require(set(request)==common|{"phase","old","new"},"R4G_R9_OWNER_REQUEST")
            before,after=parse_config(request["old"]),parse_config(request["new"])
            result=config.publish_phase(request["phase"],before,after)
        elif op=="pending":
            tx.require(set(request)==common and config.ownership.pending_reload is not None,
                       "R4G_R10_OWNER_PENDING")
            config.ownership.verify_snapshot(config.snapshot())
            result=config.ownership.pending_reload
        elif op=="records":
            tx.require(set(request)==common|{"phase"},"R4G_R10_OWNER_RECORD_REQUEST")
            result=config.phase_originals(request["phase"])
        elif op=="seal":
            tx.require(set(request)==common,"R4G_R10_OWNER_SEAL_REQUEST")
            config.ownership.verify_snapshot(config.snapshot())
            result=config.ownership.loaded_seal()
        elif op=="loaded":
            tx.require(set(request)==common|{"epoch","generation"},"R4G_R9_OWNER_REQUEST")
            result=config.finish_reload(request["epoch"],request["generation"])
        elif op=="close":
            tx.require(set(request)==common and config.ownership.pending_reload is None,
                       "R4G_R9_OWNER_CLOSE")
            result=config.finish()
        else:raise tx.Hold("R4G_R9_OWNER_OPERATION")
        guard()
        d._send(channel,{"request":ops.digest(encode(request)),"result":result},guard)
        if op=="close":
            guard()
            return result


class Client:
    def __init__(self,manifest,review,end,wall_end):
        from .md08_f5n_r4g_supervisor import Scope
        self.scope=Scope(manifest,review,end,wall_end)
        self.run=manifest["run"];self.identity,self.raw=authority(self.run)
        tx.require(self.identity["runner"]==self.scope.runner()==process_identity(os.getpid()),
                   "R4G_R9_OWNER_RUNNER")
        self.address=endpoint(self.run)
        self.sock=socket.socket(socket.AF_UNIX,socket.SOCK_STREAM)
        self.sequence=0;self.invalid=False
        try:
            self.sock.settimeout(self.scope.guard());self.sock.connect(self.address)
            tx.require(process_identity(peer(self.sock,1000))==self.identity["owner"],
                       "R4G_R9_OWNER_PEER")
            self.guard()
        except BaseException:
            self.close();raise

    def guard(self):
        tx.require(not self.invalid and authority(self.run)==(self.identity,self.raw)
                   and self.sock.getpeername()==os.fsencode(self.address)
                   and process_identity(self.identity["owner"]["pid"])==self.identity["owner"],
                   "R4G_R9_OWNER_DRIFT")
        return self.scope.guard()

    def _call(self,op,fields):
        self.sequence+=1
        request={"run":self.run,"sequence":self.sequence,"op":op,**fields}
        try:
            d._send(self.sock,request,self.guard)
            response=d._recv(self.sock,self.scope.guard if op=="close" else self.guard)
            tx.require(type(response) is dict and set(response)=={"request","result"}
                       and response["request"]==ops.digest(encode(request)),"R4G_R9_OWNER_ACK")
            (self.scope.guard if op=="close" else self.guard)()
            return response["result"]
        except BaseException:
            self.close();raise

    def publish(self,phase,old,new):
        tx.require(phase in ("forward","inverse"),"R4G_R9_OWNER_PHASE")
        return self._call("publish",{"phase":phase,"old":config_wire(old),"new":config_wire(new)})

    def pending(self):
        return self._call("pending",{})

    def records(self,phase):
        tx.require(phase in ("forward","inverse"),"R4G_R10_OWNER_RECORD_PHASE")
        return self._call("records",{"phase":phase})

    def seal(self):
        value=self._call("seal",{})
        tx.require(ops.hex64(value),"R4G_R10_OWNER_SEAL")
        return value

    def loaded(self,epoch,generation):
        return self._call("loaded",{"epoch":epoch,"generation":generation})

    def finish(self):
        try:
            tx.require(self._call("close",{})=={"closed":True},"R4G_R9_OWNER_CLOSE")
        finally:self.close()

    def close(self):
        self.invalid=True
        self.sock.close()
