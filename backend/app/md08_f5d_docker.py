"""Local Docker transport for a separately provisioned F5D worker image."""
import json
import os
import subprocess
import time

from . import md08_f5d_ops as ops
from .md08_f5d_transition import require


def command(*args):
    require(ops.ENABLED, "F5D_OFF")
    result = subprocess.run(["/usr/bin/docker", "--host", "unix:///var/run/docker.sock", *args],
                            timeout=4, capture_output=True, text=True, env={"LC_ALL": "C",
                            "PATH": "/usr/bin:/bin", "HOME": "/nonexistent"})
    require(result.returncode == 0, "DOCKER")
    return result.stdout.strip()


def create_args(run, plan, directory, deadline_name, deadline):
    run.validate()
    m = plan.mounts
    args = ["create", "--pull=never", "--init=false", "--name", "md08-f5d-"+run.uid,
            "--label", "folio.md08.f5d="+run.uid, "--network=none", "--restart=no",
            "--cap-drop=ALL", "--read-only", "--user", plan.user,
            "--security-opt", "no-new-privileges:true", "--pids-limit=128", "--memory=1g",
            "--cpu-quota=50000", "--tmpfs", "/tmp:rw,noexec,nosuid,nodev,size=64m,mode=1777",
            "--log-driver=local", "--log-opt=max-size=1m", "--log-opt=max-file=1",
            "--log-opt=compress=false"]
    for src, dst, mode in (
        (m.host_kis_shared, m.container_kis_state, "false"),
        (m.host_md06_ro, m.container_md06_ro, "true"),
        (m.host_md08_progress, m.container_md08_progress, "false"),
        (m.host_kis_appkey, m.container_kis_appkey, "true"),
        (m.host_kis_appsecret, m.container_kis_appsecret, "true"),
        (directory, "/run/md08-relays", "true"),
    ):
        require("," not in str(src) and src.resolve(strict=True) == src, "MOUNT")
        args.extend(["--mount", f"type=bind,src={src},dst={dst},readonly={mode},bind-propagation=rprivate"])
    for flag in ("FOLIOSENTRY_MD08_LONG_HISTORY_ENABLED", "FOLIOSENTRY_MD08_OPS_LIVE_HTTPS_APPROVED"):
        require(os.environ.get(flag) == "yes", "LIVE_FLAGS_OFF")
        args.extend(["--env", flag+"="+os.environ[flag]])
    for name, value in ((deadline_name, str(deadline)), ("FOLIOSENTRY_MD08_F5D_BINDING", run.uid),
                        ("FOLIOSENTRY_MD08_OWNER_APPROVAL_ID", run.approval),
                        ("FOLIOSENTRY_MD08_NEW_TOKEN_ISSUE_ALLOWED", "no")):
        args.extend(["--env", name+"="+value])
    return [*args, run.image]


class DockerSite:
    """Mixin for the host. No name-only deletion and no destructive fallback."""
    def worker_plan(self, run):
        from .md08_path_contracts import host_layout, container_layout
        from .md08_c4b_oneshot import MountPlan, build_oneshot_launch_plan
        h, c = host_layout(), container_layout()
        mounts = MountPlan(h.kis_shared, h.md06_ro, h.md08_progress, h.kis_appkey, h.kis_appsecret,
                           c.kis_shared, c.md06_ro, c.md08_progress, c.kis_appkey, c.kis_appsecret)
        return build_oneshot_launch_plan(image_digest=run.image, approval_id=run.approval,
                                         mounts=mounts, hard_timeout_seconds=60)

    def create_worker(self, run, deadline):
        from .md08_c5c2_host_admission import ENV_HOST_DEADLINE_MONOTONIC
        return command(*create_args(run, self.worker_plan(run), self.directory(run),
                                    ENV_HOST_DEADLINE_MONOTONIC, deadline))

    def inspect_full_id(self, cid):
        require(ops.hex64(cid), "CID")
        ids = command("ps", "-aq", "--no-trunc").splitlines()
        require(all(map(ops.hex64, ids)), "LIST")
        if cid not in ids:
            return None
        obj, = json.loads(command("inspect", "--type=container", cid))
        require(obj["Id"] == cid, "CID")
        return obj

    def absent(self, run):
        return not command("ps", "-aq", "--no-trunc", "--filter", "label=folio.md08.f5d="+run.uid)

    def start_exact(self, cid):
        require(ops.hex64(cid), "CID")
        command("start", cid)

    def poll_exact(self, cid, timeout):
        state = self.inspect_full_id(cid)["State"]
        if state["Status"] == "running":
            time.sleep(timeout)
            return None
        require(state["Status"] == "exited" and not state["OOMKilled"] and not state["Error"], "EXIT")
        return state["ExitCode"]

    def kill_remove_full_id(self, run, cid):
        ops.owned(run, cid, self.inspect_full_id(cid))
        command("rm", "--force", cid)
        require(self.inspect_full_id(cid) is None, "REMOVE")

    def directory(self, run):
        from pathlib import Path
        return Path("/run/user") / str(os.geteuid()) / ("f5d-" + run.uid[:24])

    def stage_private_tmpfs(self, run, secret):
        require(ops.ENABLED, "F5D_OFF")
        root = self.directory(run)
        ops.private(root.parent.lstat(), True)
        require(root.parent.resolve(strict=True) == root.parent and
                subprocess.run(["/usr/bin/findmnt", "-n", "-o", "FSTYPE", "-T", str(root.parent)],
                               check=True, timeout=2, text=True, capture_output=True).stdout.strip()
                == "tmpfs", "TMPFS")
        root.mkdir(mode=0o700)
        ops.once(root / "run.json", run.encode())
        ops.once(root / "writer.secret", secret)
        ca = self.reviewed_ca(run)
        require(ops.digest(ca) == self.ca_sha256, "CA")
        ops.once(root / "server-ca.crt", ca)
        self.pin_resources(run, root)
        return root

    def pin_resources(self, run, root):
        require(ops.ENABLED, "F5D_OFF")
        manifest = {".": [root.stat().st_dev, root.stat().st_ino], "binding": run.uid}
        for name in ("writer.secret", "server-ca.crt", "run.json"):
            path = root/name
            info = path.lstat()
            manifest[name] = [info.st_dev, info.st_ino, ops.digest(ops.read(path))]
        ops.once(root/"manifest", json.dumps(manifest, sort_keys=True).encode())

    def clear_verified_tmpfs(self, run):
        require(ops.ENABLED, "F5D_OFF")
        root = self.directory(run)
        if not os.path.lexists(root):
            return True
        require(root.resolve(strict=True) == root and self.absent(run), "RESOURCE")
        info = root.lstat()
        ops.private(info, True)
        require(ops.read(root/"run.json") == run.encode(), "OWNER")
        manifest = json.loads(ops.read(root/"manifest"))
        require(manifest["binding"] == run.uid and manifest["."] == [info.st_dev, info.st_ino],
                "MANIFEST")
        allowed = ("writer.secret", "server-ca.crt", "run.json", "manifest")
        entries = {p.name: p.lstat() for p in root.iterdir()}
        require(set(entries) <= set(allowed), "UNKNOWN_RESOURCE")
        for item in entries.values():
            ops.private(item)
        for name, item in entries.items():
            if name != "manifest":
                require(manifest[name] == [item.st_dev, item.st_ino, ops.digest(ops.read(root/name))],
                        "RESOURCE_REPLACED")
        for name in allowed:
            if name in entries:
                path = root/name
                require(os.path.samestat(entries[name], path.lstat())
                        and os.path.samestat(info, root.lstat()), "RESOURCE_DRIFT")
                path.unlink()
        require(os.path.samestat(info, root.lstat()), "RESOURCE_DRIFT")
        root.rmdir()
        ops.sync(root.parent)
        return True
