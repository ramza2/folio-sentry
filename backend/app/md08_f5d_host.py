"""Host composition. Host-specific provisioning stays outside the image."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
import os
import secrets
import subprocess
import time

from . import md08_f5d_ops as ops
from .md08_f5d_transition import _admin, lease, revoke, require, Hold
from .md08_f5d_relay import FixedRelay, DB, HTTPS


def system_schedule(*, timeout=lambda seconds: seconds):
    def output(*args):
        return subprocess.run(args, capture_output=True, check=True, timeout=timeout(2),
                              env={"LC_ALL": "C", "XDG_RUNTIME_DIR": f"/run/user/{os.geteuid()}"},
                              text=True).stdout.strip()

    def jobs():
        return output("/usr/bin/systemctl", "--user", "list-jobs", "--no-legend",
                      "--no-pager").splitlines()

    pending = jobs()
    units = {}
    for name in (*ops.UNITS, *ops.UNITS.values()):
        raw = output("/usr/bin/systemctl", "--user", "show", "--all", "--no-pager",
                     "--property=Id,LoadState,ActiveState,SubState,Unit,NextElapseUSecRealtime", name)
        fields = dict(line.split("=", 1) for line in raw.splitlines())
        if name in ops.UNITS:
            stamp = fields["NextElapseUSecRealtime"]
            require(bool(stamp) and stamp not in ("n/a", "infinity"), "TIMER")
            fields["due_epoch"] = int(output("/usr/bin/date", "--date", stamp, "+%s"))
        units[name] = fields
    return units, pending + jobs()


class SupervisorHost:
    """Site owns review data, secret tmpfs, Docker daemon and independent readback."""
    schedule = staticmethod(system_schedule)

    def __init__(self, site):
        self.site = site
        self.listeners = []
        self.stack = ExitStack()
        self.futures = []
        self.deadline = None

    def verify_owner_and_release(self, run):
        from .md08_f5d_transition import TRANSITION_ENABLED
        from .md08_https_adapter import MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED
        return (TRANSITION_ENABLED and MD08C3_LIVE_HTTPS_RUNTIME_ACTIVATED
                and os.getenv("FOLIOSENTRY_MD08_LONG_HISTORY_ENABLED") == "yes"
                and os.getenv("FOLIOSENTRY_MD08_OPS_LIVE_HTTPS_APPROVED") == "yes"
                and os.getenv("FOLIOSENTRY_MD08_NEW_TOKEN_ISSUE_ALLOWED", "no") == "no"
                and self.matches_binding(run))

    def matches_binding(self, run):
        return (self.site.owner_record(run.approval) == run.encode()
                and self.site.current_binding() == (run.release, run.image, run.evidence)
                and self.site.reviewed_state_matches(run) is True
                and self.site.absent(run) is True)

    def snapshot(self):
        from .md08_c4b_oneshot import load_and_bind_linked_snapshot_for_worker, snapshot_digest
        from .md08_path_contracts import host_layout
        paths = host_layout()
        return snapshot_digest(load_and_bind_linked_snapshot_for_worker(
            projection_dir=paths.md06_ro, kis_shared_dir=paths.kis_shared,
            now=datetime.now(timezone.utc), run_budget_seconds=90))

    def md06_idle(self):
        return self.site.priority_clear()

    def prepare(self, run, deadline):
        require(ops.ENABLED and not ops.recovering(), "F5D_OFF")
        self.site.capture(run)
        ops.watchdog(self, run, deadline)

    def lease(self, run, deadline):
        require(ops.ENABLED and not ops.recovering(), "F5D_OFF")
        self.run = run
        self.deadline = deadline
        secret = secrets.token_urlsafe(36).encode()
        directory = self.site.stage_private_tmpfs(run, secret)
        with self.site.local_admin() as db:
            with db.transaction():
                _admin(db)
                self.site.check_loaded(db)
                require(self.site.catalog_digest(db) == self.site.review["acl_digest"], "ACL_DRIFT")
                ops.watchdog(self, run, deadline)
                lease(db, run, secret)
        # SQL lease must commit before any positive Writer connection. A failure
        # propagates into Supervisor._contain, before Docker or either relay.
        require(self.site.verify_writer(run, directory, secret, deadline,
                    lambda: ops.watchdog(self, run, deadline)) is True, "WRITER_PROBE")
        require(time.monotonic() < deadline, "EXPIRED")
        pool = ThreadPoolExecutor(max_workers=2)
        self.stack.callback(pool.shutdown, wait=False, cancel_futures=True)
        for name, addr in ((DB, self.site.db_ip), (HTTPS, self.site.kis_ip)):
            relay = self.stack.enter_context(FixedRelay(
                directory, name, addr, deadline,
                source=self.site.review.get("source") if name == DB else None))
            self.listeners.append(relay)
            self.site.record_socket(run, relay.path)
        for relay in self.listeners:
            self.futures.append(pool.submit(relay.serve_one))
        return True

    def create_stopped(self, run, deadline):
        return self.site.create_worker(run, deadline)

    def inspect(self, cid):
        return self.site.inspect_full_id(cid)

    def verify_policy(self, run, obj):
        require(obj["Config"]["Cmd"] in ([], None), "WORKER_ARGS")
        _assert_container_policy(obj, self.site.worker_plan(run), relay_dir=self.site.directory(run))
        return self.site.verify_entrypoint_and_permit(run, obj)

    def start(self, cid):
        self.site.start_exact(cid)

    def poll(self, cid, timeout):
        for future in self.futures:
            if future.done():
                future.result()
        status = self.site.poll_exact(cid, timeout)
        if type(status) is int and status == 0:
            require(len(self.futures) == 2, "RELAYS")
            for future in self.futures:
                remaining = timeout if self.deadline is None else self.deadline - time.monotonic()
                require(remaining > 0, "EXPIRED")
                future.result(timeout=min(3, remaining))
            from .md08_f5d_evidence import encode
            run = self.run
            obj = self.inspect(cid)
            ops.owned(run, cid, obj)
            state = obj["State"]
            require(state["Status"] == "exited" and type(state["ExitCode"]) is int
                    and state["ExitCode"] == 0 and state["OOMKilled"] is False and state["Error"] == "",
                    "EXIT_CHANGED")
            require(self.deadline is None or time.monotonic() < self.deadline, "EXPIRED")
            ops.once(self.site.root/(run.uid+".terminal"),
                     encode([run.uid, cid, "EXIT_0", "RELAYS_OK"]))
        return status

    def remove_exact(self, run, cid):
        self.site.kill_remove_full_id(run, cid)

    def absent(self, run):
        return self.site.absent(run)

    def revoke_and_check(self, run):
        try:
            with self.site.local_admin() as db:
                revoke(db, run)
        finally:
            for relay in self.listeners:
                relay.cancel()
            for future in self.futures:
                try:
                    future.result(timeout=6)
                except Exception:
                    # Cleanup is required even on stream failure. observe() propagates it.
                    pass
            self.stack.close()
        return self.site.clear_verified_tmpfs(run)

    def observe(self, run):
        for future in self.futures:
            future.result(timeout=1)
        return self.site.readback(run)


MOUNT_TARGET = "/run/md08-relays"


def _inspect_mapping(value: object) -> dict:
    if not isinstance(value, dict):
        raise Hold("MD08_C5D_INSPECT_INVALID")
    return value


def _assert_container_policy(item: dict, plan, *, relay_dir: Path) -> None:
    host = _inspect_mapping(item.get("HostConfig"))
    config = _inspect_mapping(item.get("Config"))
    restart = _inspect_mapping(host.get("RestartPolicy"))
    if (host.get("NetworkMode") != "none" or host.get("Privileged") is not False
            or host.get("ReadonlyRootfs") is not True or host.get("Init") is not False
            or host.get("CapDrop") != ["ALL"] or host.get("PortBindings")
            or host.get("PidMode") == "host" or host.get("IpcMode") == "host"
            or restart.get("Name") != "no"
            or config.get("User") != plan.user
            or config.get("Entrypoint") != ["python", "-m", "app.md08_f5d_pid1"]):
        raise Hold("MD08_C5D_CONTAINER_POLICY_MISMATCH")
    if relay_dir is not None:
        # Additional assertions for the new relay-enabled candidate.
        # Exact Docker metadata representation still needs MiniPC acceptance.
        if (host.get("SecurityOpt") != ["no-new-privileges:true"]
                or host.get("Memory") != 1024 ** 3
                or host.get("CpuQuota") != int(plan.cpu_quota)
                or host.get("PidsLimit") != plan.pids_limit
                or host.get("PublishAllPorts") is not False
                or host.get("CapAdd") not in (None, [])
                or host.get("Devices") not in (None, [])
                or host.get("DeviceRequests") not in (None, [])
                or host.get("DeviceCgroupRules") not in (None, [])
                or host.get("UsernsMode") not in ("", None)
                or host.get("UTSMode") not in ("", None)):
            raise Hold("MD08_C5D_CONTAINER_POLICY_MISMATCH")
    m = plan.mounts
    expected = {
        str(m.container_kis_state): (str(m.host_kis_shared), True),
        str(m.container_md06_ro): (str(m.host_md06_ro), False),
        str(m.container_md08_progress): (str(m.host_md08_progress), True),
        str(m.container_kis_appkey): (str(m.host_kis_appkey), False),
        str(m.container_kis_appsecret): (str(m.host_kis_appsecret), False),
    }
    if relay_dir is not None:
        expected[MOUNT_TARGET] = (str(relay_dir), False)
    actual = {}
    mounts = item.get("Mounts")
    if not isinstance(mounts, list):
        raise Hold("MD08_C5D_INSPECT_INVALID")
    for raw_mount in mounts:
        mount = _inspect_mapping(raw_mount)
        dest = mount.get("Destination")
        if not isinstance(dest, str):
            raise Hold("MD08_C5D_INSPECT_INVALID")
        if mount.get("Type") == "tmpfs" and dest == "/tmp":
            continue
        if (mount.get("Type") != "bind" or dest in actual
                or type(mount.get("RW")) is not bool):
            raise Hold("MD08_C5D_CONTAINER_MOUNT_MISMATCH")
        if dest == MOUNT_TARGET and (relay_dir is None or mount.get("Propagation") != "rprivate"):
            raise Hold("MD08_C5D_CONTAINER_MOUNT_MISMATCH")
        actual[dest] = (mount.get("Source"), mount.get("RW"))
    if actual != expected:
        raise Hold("MD08_C5D_CONTAINER_MOUNT_MISMATCH")
