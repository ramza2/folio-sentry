"""C5-D1 synthetic Docker lifecycle contracts; no actual daemon in CI."""
from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess

import pytest

from app.md08_c4b_harness import prepare_scratch_workspace
from app.md08_c4b_oneshot import (
    LABEL_POLICY, LABEL_PROJECT, LABEL_RUN_ID, POLICY_VERSION,
    OneshotError, hold_common_launcher_flock, validate_mount_plan,
)
from app.md08_c5d1_watchdog import execute_supervised_synthetic

IMAGE = "sha256:" + "a" * 64
REVISION = "b" * 40
RUN = "c" * 32
CID = "d" * 64


class Docker:
    def __init__(self, fault=""):
        self.fault = fault
        self.commands = []
        self.item = None
        self.removed = False

    @staticmethod
    def response(args, stdout="", rc=0):
        return subprocess.CompletedProcess(args, rc, stdout, "")

    def __call__(self, args, timeout):
        assert 0 < timeout <= 110
        self.commands.append(tuple(args))
        if args[:2] == ["image", "inspect"]:
            return self.response(args, json.dumps([{
                "Id": IMAGE,
                "Config": {
                    "Labels": {
                        LABEL_PROJECT: "oneshot", LABEL_RUN_ID: RUN,
                        LABEL_POLICY: POLICY_VERSION,
                        "org.opencontainers.image.revision": REVISION,
                    },
                    "Entrypoint": ["python", "-m", "app.md08_c4b_entrypoint"],
                },
            }]))
        if args[0] == "ps":
            if self.removed and self.fault == "residual-query-fail":
                return self.response(args, rc=1)
            return self.response(args, CID + "\n" if self.item else "")
        if args[0] == "create":
            assert "--pull=never" in args and "--init=false" in args
            assert "--rm" not in args
            assert args[args.index("--network") + 1] == "none"
            if self.fault == "unknown-create":
                raise subprocess.TimeoutExpired(args, timeout)
            labels = dict(args[i+1].split("=", 1) for i, x in enumerate(args) if x == "--label")
            mounts = []
            for i, x in enumerate(args):
                if x == "--mount":
                    fields = dict(part.split("=", 1) for part in args[i+1].split(","))
                    mounts.append({
                        "Type": "bind", "Source": fields["src"],
                        "Destination": fields["dst"], "RW": fields["readonly"] == "false",
                    })
            self.item = {
                "Id": CID, "Image": IMAGE,
                "Name": "/" + args[args.index("--name") + 1],
                "Config": {
                    "Labels": labels, "User": args[args.index("--user") + 1],
                    "Entrypoint": ["python", "-m", "app.md08_c4b_entrypoint"],
                },
                "HostConfig": {
                    "NetworkMode": "none", "Privileged": False,
                    "ReadonlyRootfs": True, "Init": False, "CapDrop": ["ALL"],
                    "RestartPolicy": {"Name": "no"},
                },
                "Mounts": mounts, "State": {"Status": "created", "ExitCode": 0},
            }
            if self.fault == "foreign-label":
                labels[LABEL_POLICY] = "foreign"
            if self.fault == "wrong-network":
                self.item["HostConfig"]["NetworkMode"] = "bridge"
            if self.fault == "swap-mount":
                path = Path(next(m["Source"] for m in mounts
                                 if m["Source"].endswith("/kis_appkey")))
                path.rename(path.with_name("old_key"))
                path.write_bytes(b"synthetic-appkey")
                path.chmod(0o600)
            return self.response(args, CID + "\n")
        if args[:2] == ["container", "inspect"]:
            assert args[2] == CID
            return self.response(args, json.dumps([self.item]))
        if args[0] == "start":
            assert args == ["start", "-a", CID]
            if self.fault == "start-timeout":
                self.item["State"]["Status"] = "running"
                raise subprocess.TimeoutExpired(args, timeout)
            self.item["State"] = {"Status": "exited", "ExitCode": 0}
            return self.response(
                args, "MD08C3_STATUS=EMPTY_ADVANCED_UNVERIFIED KEY=KR:005930 I=0 U=0 SYNTHETIC=yes\n",
            )
        if args[0] == "rm":
            assert args[-1] == CID
            self.item = None
            self.removed = True
            return self.response(args, CID + "\n")
        raise AssertionError(args)


def _run(tmp_path, docker):
    tmp_path.chmod(0o700)
    return execute_supervised_synthetic(
        parent=tmp_path, image_id=IMAGE, expected_revision=REVISION,
        run_id=RUN, runner=docker, mono_clock=lambda: 100.0,
    )


def test_normal_supervised_run_and_exact_id_cleanup(tmp_path):
    docker = Docker()
    result = _run(tmp_path, docker)
    assert result.reason == "PASS" and result.cleanup_verified
    assert result.synthetic_outcome_seen and result.container_id == CID
    assert ("rm", CID) in docker.commands
    assert (tmp_path / f"md08c5d1-{RUN}.intent.json").is_file()
    assert json.loads((Path(result.scratch) / "watchdog-result.json").read_text())["reason"] == "PASS"


def test_timeout_force_removes_only_known_full_id(tmp_path):
    docker = Docker("start-timeout")
    result = _run(tmp_path, docker)
    assert result.reason == "MD08_C5D_DOCKER_TIMEOUT" and result.cleanup_verified
    assert ("rm", "-f", CID) in docker.commands


@pytest.mark.parametrize("fault,reason", [
    ("foreign-label", "MD08_C5D_CLEANUP_REVIEW_REQUIRED"),
    ("wrong-network", "MD08_C5D_CONTAINER_POLICY_MISMATCH"),
    ("swap-mount", "MD08_C5D_MOUNT_IDENTITY_CHANGED"),
])
def test_no_start_on_identity_or_policy_drift(tmp_path, fault, reason):
    docker = Docker(fault)
    result = _run(tmp_path, docker)
    assert result.reason == reason
    assert not any(c[0] == "start" for c in docker.commands)
    if fault == "foreign-label":
        assert not result.cleanup_verified
        assert not any(c[0] == "rm" for c in docker.commands)
    else:
        assert result.cleanup_verified


def test_residual_query_error_never_counts_as_clean(tmp_path):
    docker = Docker("residual-query-fail")
    result = _run(tmp_path, docker)
    assert result.reason == "MD08_C5D_CLEANUP_REVIEW_REQUIRED"
    assert not result.cleanup_verified


def test_unknown_create_retains_intent_and_blocks_same_run(tmp_path):
    docker = Docker("unknown-create")
    result = _run(tmp_path, docker)
    assert result.container_id is None and not result.cleanup_verified
    assert result.reason == "MD08_C5D_DOCKER_TIMEOUT"
    assert not any(c[0] == "rm" for c in docker.commands)
    retry = Docker()
    result = _run(tmp_path, retry)
    assert result.reason == "MD08_C5D_PRIOR_RUN_INTENT"
    assert not any(c[0] == "create" for c in retry.commands)


def test_mount_ancestor_symlink_is_not_hidden(tmp_path):
    root, mounts, _ = prepare_scratch_workspace(tmp_path)
    alias = tmp_path / "alias"
    alias.symlink_to(root, target_is_directory=True)
    with pytest.raises(OneshotError, match="MD08_C5D_MOUNT_SYMLINK_OR_ALIAS"):
        validate_mount_plan(replace(mounts, host_kis_shared=alias / "kis-shared"))


def test_hardlinked_launcher_lock_is_not_truncated(tmp_path):
    _, mounts, _ = prepare_scratch_workspace(tmp_path)
    sentinel = tmp_path / "sentinel"
    sentinel.write_text("must preserve")
    sentinel.chmod(0o600)
    os.link(sentinel, mounts.host_md08_progress / "md08c4b-launcher.lock")
    with pytest.raises(OneshotError, match="MD08_C5D_RUN_LOCK_UNSAFE"):
        with hold_common_launcher_flock(mounts.host_md08_progress):
            pytest.fail("unsafe lock accepted")
    assert sentinel.read_text() == "must preserve"
