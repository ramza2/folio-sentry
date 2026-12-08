"""C5-D1 synthetic Docker lifecycle contracts; no actual daemon in CI."""
from __future__ import annotations

from dataclasses import replace
import json
import os
from pathlib import Path
import subprocess
import tempfile
import time

import pytest

from app.md08_c4b_harness import prepare_scratch_workspace
from app.md08_c4b_oneshot import (
    LABEL_POLICY, LABEL_PROJECT, LABEL_RUN_ID, POLICY_VERSION,
    OneshotError, hold_common_launcher_flock, validate_mount_plan,
)
from app import md08_c5d1_watchdog as watchdog
from app.md08_c5d1_watchdog import execute_supervised_synthetic

IMAGE = "sha256:" + "a" * 64
REVISION = "b" * 40
RUN = "c" * 32
CID = "d" * 64


@pytest.fixture(autouse=True)
def private_watchdog_registry(tmp_path, monkeypatch):
    registry = tmp_path / "registry"
    registry.mkdir(mode=0o700)
    monkeypatch.setattr(watchdog, "_registry_root", lambda: registry)
    return registry


class Docker:
    def __init__(self, fault="", run_id=RUN):
        self.fault = fault
        self.run_id = run_id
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
                        LABEL_PROJECT: "oneshot", LABEL_RUN_ID: self.run_id,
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
                        "Propagation": fields["bind-propagation"],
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
                    "SecurityOpt": ["no-new-privileges:true"], "Memory": 1024 ** 3,
                    "CpuQuota": 50000, "PidsLimit": 128, "PublishAllPorts": False,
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
    assert not (tmp_path / "registry" / "pending.json").exists()
    assert json.loads((Path(result.scratch) / "watchdog-container-id.json").read_text())["container_id"] == CID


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
    with pytest.raises(OneshotError, match="MD08_C5D2_UNRESOLVED_RUN"):
        _run(tmp_path, retry)
    assert retry.commands == []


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


@pytest.mark.parametrize("fault", ["unknown-create", "residual-query-fail"])
def test_unresolved_run_blocks_another_parent_and_run_id(tmp_path, private_watchdog_registry, fault):
    first = _run(tmp_path, Docker(fault))
    assert not first.cleanup_verified
    pending = private_watchdog_registry / "pending.json"
    assert json.loads(pending.read_text())["run_id"] == RUN
    assert pending.stat().st_mode & 0o777 == 0o600
    other = tmp_path / "other-parent"
    other.mkdir(mode=0o700)
    runner = Docker(run_id="e" * 32)
    with pytest.raises(OneshotError, match="MD08_C5D2_UNRESOLVED_RUN"):
        execute_supervised_synthetic(
            parent=other, image_id=IMAGE, expected_revision=REVISION,
            run_id="e" * 32, runner=runner, mono_clock=lambda: 100.0,
        )
    assert runner.commands == []
    assert list(other.iterdir()) == []


def test_verified_cleanup_allows_distinct_run(tmp_path, private_watchdog_registry):
    assert _run(tmp_path, Docker()).cleanup_verified
    other = tmp_path / "other-parent"
    other.mkdir(mode=0o700)
    next_id = "e" * 32
    result = execute_supervised_synthetic(
        parent=other, image_id=IMAGE, expected_revision=REVISION,
        run_id=next_id, runner=Docker(run_id=next_id), mono_clock=lambda: 100.0,
    )
    assert result.reason == "PASS" and result.cleanup_verified
    assert not (private_watchdog_registry / "pending.json").exists()


def test_registry_lock_covers_different_run_before_docker(tmp_path, private_watchdog_registry):
    runner = Docker()
    with hold_common_launcher_flock(private_watchdog_registry):
        with pytest.raises(OneshotError, match="MD08_C4B_DUPLICATE_RUN_ACTIVE"):
            _run(tmp_path, runner)
    assert runner.commands == []


def test_malformed_pending_blocks_without_read_or_mutation(tmp_path, private_watchdog_registry):
    pending = private_watchdog_registry / "pending.json"
    pending.write_text("incomplete")
    pending.chmod(0o600)
    runner = Docker()
    with pytest.raises(OneshotError, match="MD08_C5D2_UNRESOLVED_RUN"):
        _run(tmp_path, runner)
    assert pending.read_text() == "incomplete"
    assert runner.commands == []


def test_whole_run_budget_includes_scratch_preparation(tmp_path, monkeypatch):
    current = 100.0
    real_prepare = watchdog.prepare_scratch_workspace

    def delayed_prepare(*args, **kwargs):
        nonlocal current
        value = real_prepare(*args, **kwargs)
        current += 51.0
        return value

    monkeypatch.setattr(watchdog, "prepare_scratch_workspace", delayed_prepare)
    runner = Docker()
    tmp_path.chmod(0o700)
    result = execute_supervised_synthetic(
        parent=tmp_path, image_id=IMAGE, expected_revision=REVISION,
        run_id=RUN, runner=runner, mono_clock=lambda: current,
    )
    assert result.reason == "MD08_C5D_WATCHDOG_DEADLINE"
    assert runner.commands == []
    assert not (tmp_path / "registry" / "pending.json").exists()


def test_nonisolated_network_denied_in_plan_and_argv(tmp_path):
    from app.md08_c4b_oneshot import build_oneshot_launch_plan, docker_run_argv

    _, mounts, _ = prepare_scratch_workspace(tmp_path)
    kwargs = dict(image_digest=IMAGE, approval_id="synthetic", mounts=mounts,
                  hard_timeout_seconds=30, uid=1000, gid=1000)
    with pytest.raises(OneshotError, match="MD08_C5D2_LIVE_NETWORK_BLOCKED"):
        build_oneshot_launch_plan(**kwargs, network_mode="bridge")
    plan = build_oneshot_launch_plan(**kwargs)
    with pytest.raises(OneshotError, match="MD08_C5D2_LIVE_NETWORK_BLOCKED"):
        docker_run_argv(replace(plan, network_mode="bridge"), linked_snapshot_digest="a" * 64)


def test_prior_oneshot_residual_blocks_new_create(tmp_path):
    runner = Docker()
    runner.item = {"Id": CID}
    result = _run(tmp_path, runner)
    assert result.reason == "MD08_C5D_RESIDUAL_RUN_BLOCKED"
    assert not any(c[0] in ("create", "start", "rm") for c in runner.commands)


def test_missing_registry_fails_without_provisioning(tmp_path, monkeypatch):
    missing = tmp_path / "absent-registry"
    monkeypatch.setattr(watchdog, "_registry_root", lambda: missing)
    runner = Docker()
    with pytest.raises(OneshotError, match="MD08_C5D2_REGISTRY_UNAVAILABLE"):
        _run(tmp_path, runner)
    assert not missing.exists() and runner.commands == []


class MutableClock:
    def __init__(self):
        self.value = 100.0

    def __call__(self):
        return self.value


def _run_clock(tmp_path, runner, clock):
    tmp_path.chmod(0o700)
    return execute_supervised_synthetic(
        parent=tmp_path, image_id=IMAGE, expected_revision=REVISION,
        run_id=RUN, runner=runner, mono_clock=clock,
    )


@pytest.mark.parametrize("command", ["image", "create", "start", "rm", "residual-ps"])
def test_late_success_cannot_bypass_command_deadline(tmp_path, private_watchdog_registry, command):
    docker = Docker()
    clock = MutableClock()

    def runner(args, timeout):
        result = docker(args, timeout)
        if args[0] == command or (command == "residual-ps" and args[0] == "ps" and docker.removed):
            clock.value += timeout + 0.01
        return result

    result = _run_clock(tmp_path, runner, clock)
    pending = private_watchdog_registry / "pending.json"
    assert result.reason != "PASS"
    if command == "image":
        assert result.reason == "MD08_C5D_WATCHDOG_DEADLINE"
        assert result.container_id is None and not pending.exists()
        assert not any(c[0] == "create" for c in docker.commands)
    elif command == "create":
        assert result.reason == "MD08_C5D_WATCHDOG_DEADLINE"
        assert result.container_id == CID and result.cleanup_verified
        assert not any(c[0] == "start" for c in docker.commands)
        assert json.loads((Path(result.scratch) / "watchdog-container-id.json").read_text())["container_id"] == CID
        assert not pending.exists()
    elif command == "start":
        assert result.reason == "MD08_C5D_WATCHDOG_DEADLINE"
        assert result.cleanup_verified and not result.synthetic_outcome_seen
        assert not pending.exists()
    else:
        assert result.reason == "MD08_C5D_CLEANUP_REVIEW_REQUIRED"
        assert not result.cleanup_verified and pending.exists()
        assert docker.removed  # late success is NOT verified cleanup evidence


@pytest.mark.parametrize("field,value", [
    ("Config", []),
    ("HostConfig", "invalid"),
    ("Mounts", {}),
    ("Mounts", [None]),
    ("State", []),
    ("State", {"Status": "unknown"}),
])
def test_nested_malformed_inspect_is_fail_closed(tmp_path, field, value):
    docker = Docker()
    inspect_count = 0

    def runner(args, timeout):
        nonlocal inspect_count
        result = docker(args, timeout)
        if args[:2] == ["container", "inspect"]:
            inspect_count += 1
            if inspect_count == 1:
                item = json.loads(result.stdout)[0]
                item[field] = value
                return Docker.response(args, json.dumps([item]))
        return result

    evidence = _run(tmp_path, runner)
    assert evidence.reason == "MD08_C5D_INSPECT_INVALID"
    assert evidence.cleanup_verified
    assert not any(c[0] == "start" for c in docker.commands)


def test_nested_labels_malformed_retains_pending(tmp_path, private_watchdog_registry):
    docker = Docker()

    def runner(args, timeout):
        result = docker(args, timeout)
        if args[0] == "create":
            docker.item["Config"]["Labels"] = []
        return result

    evidence = _run(tmp_path, runner)
    assert evidence.reason == "MD08_C5D_CLEANUP_REVIEW_REQUIRED"
    assert not evidence.cleanup_verified
    assert (private_watchdog_registry / "pending.json").exists()
    assert not any(c[0] in ("start", "rm") for c in docker.commands)


def test_second_prestart_inspect_detects_drift(tmp_path):
    docker = Docker()
    seen = 0

    def runner(args, timeout):
        nonlocal seen
        if args[:2] == ["container", "inspect"]:
            seen += 1
            if seen == 2:
                docker.item["HostConfig"]["NetworkMode"] = "bridge"
        return docker(args, timeout)

    evidence = _run(tmp_path, runner)
    assert evidence.reason == "MD08_C5D_CONTAINER_POLICY_MISMATCH"
    assert evidence.cleanup_verified and seen >= 3
    assert not any(c[0] == "start" for c in docker.commands)


@pytest.mark.parametrize("field,value", [
    ("Image", "sha256:" + "f"*64),
    ("Name", "/foreign"),
    ("Config", {"Labels": {}}),
])
def test_poststart_foreign_identity_is_not_removed(tmp_path, private_watchdog_registry, field, value):
    docker = Docker()

    def runner(args, timeout):
        result = docker(args, timeout)
        if args[0] == "start":
            docker.item[field] = value
        return result

    evidence = _run(tmp_path, runner)
    assert evidence.reason == "MD08_C5D_CLEANUP_REVIEW_REQUIRED"
    assert not evidence.cleanup_verified
    assert (private_watchdog_registry / "pending.json").exists()
    assert not any(c[0] == "rm" for c in docker.commands)


def test_poststart_policy_change_cannot_report_success(tmp_path):
    docker = Docker()

    def runner(args, timeout):
        result = docker(args, timeout)
        if args[0] == "start":
            docker.item["HostConfig"]["NetworkMode"] = "bridge"
        return result

    evidence = _run(tmp_path, runner)
    assert evidence.reason == "MD08_C5D_CONTAINER_POLICY_MISMATCH"
    assert evidence.cleanup_verified


def test_boolean_exit_code_is_not_integer_evidence(tmp_path):
    docker = Docker()

    def runner(args, timeout):
        result = docker(args, timeout)
        if args[0] == "start":
            docker.item["State"]["ExitCode"] = False
        return result

    evidence = _run(tmp_path, runner)
    assert evidence.reason == "MD08_C5D_CONTAINER_EXIT_UNVERIFIED"
    assert evidence.cleanup_verified


@pytest.mark.parametrize("invalid", [99.0, float("nan"), "bad"])
def test_invalid_monotonic_clock_after_create_preserves_pending(
        tmp_path, private_watchdog_registry, invalid):
    docker = Docker()
    clock = MutableClock()

    def runner(args, timeout):
        result = docker(args, timeout)
        if args[0] == "create":
            clock.value = invalid
        return result

    evidence = _run_clock(tmp_path, runner, clock)
    assert evidence.reason == "MD08_C5D_CLEANUP_REVIEW_REQUIRED"
    assert evidence.container_id == CID and not evidence.cleanup_verified
    assert (private_watchdog_registry / "pending.json").exists()
    assert not any(c[0] in ("start", "rm") for c in docker.commands)


def test_malformed_docker_result_is_rejected(tmp_path):
    docker = Docker()

    def runner(args, timeout):
        if args[0] == "image":
            return Docker.response(args, stdout=None, rc=True)
        return docker(args, timeout)

    result = _run(tmp_path, runner)
    assert result.reason == "MD08_C5D_DOCKER_RESPONSE_INVALID"
    assert not any(c[0] == "create" for c in docker.commands)


def test_late_evidence_fsync_does_not_release_pending(tmp_path, private_watchdog_registry, monkeypatch):
    docker = Docker()
    clock = MutableClock()
    write_once = watchdog._write_once

    def delayed(path, payload):
        write_once(path, payload)
        if path.name == "watchdog-result.json":
            clock.value += 90

    monkeypatch.setattr(watchdog, "_write_once", delayed)
    with pytest.raises(OneshotError, match="MD08_C5D_WATCHDOG_DEADLINE"):
        _run_clock(tmp_path, docker, clock)
    assert docker.removed
    assert (private_watchdog_registry / "pending.json").exists()


def test_snapshot_invalidated_during_final_inspect_blocks_start(tmp_path):
    from app.md08_md06_ops_refresh import OPS_LINK_FILENAME
    from app.md08_path_contracts import container_layout

    docker = Docker()
    inspected = 0

    def runner(args, timeout):
        nonlocal inspected
        result = docker(args, timeout)
        if args[:2] == ["container", "inspect"]:
            inspected += 1
            if inspected == 2:
                shared = Path(next(m["Source"] for m in docker.item["Mounts"]
                                   if m["Destination"] == str(container_layout().kis_shared)))
                (shared / OPS_LINK_FILENAME).unlink()
        return result

    result = _run(tmp_path, runner)
    assert result.reason == "MD08_C4A_OPS_LINK_MISSING"
    assert result.cleanup_verified
    assert not any(c[0] == "start" for c in docker.commands)


@pytest.fixture
def short_relay_parent():
    # sockaddr_un is at most 107 bytes. Preserve long-path failure policy.
    with tempfile.TemporaryDirectory(prefix="fsd2-") as path:
        yield Path(path)


@pytest.mark.parametrize("fault", ["", "missing-marker", "unknown-create",
                                    "wrong-relay-mount", "socket-replaced", "residual-query-fail", "resource-drift"])
def test_relay_lifecycle_under_watchdog(short_relay_parent, private_watchdog_registry, fault):
    from app.md08_c5f2d2_relay_lifecycle import (
        MOUNT_TARGET, NAMES, PROBE_MARKER, probe_synthetic_relays,
    )

    docker = Docker(fault if fault in ("unknown-create", "residual-query-fail") else "")
    pending = private_watchdog_registry / "pending.json"
    relay_dir = None
    seen_pids = []
    preserved = None

    def runner(args, timeout):
        nonlocal relay_dir, preserved
        if args[0] == "create":
            assert pending.is_file()
            journal = json.loads(pending.read_text())
            assert journal["synthetic_relays"] is True
            from app.md08_c5c2_host_admission import ENV_HOST_DEADLINE_MONOTONIC
            deadlines = [float(v.split("=", 1)[1]) for v in args
                         if v.startswith(ENV_HOST_DEADLINE_MONOTONIC + "=")]
            assert len(deadlines) == 1 and 0 < deadlines[0]-time.monotonic() <= 80
            relay_dir = Path(journal["scratch"]) / "relay"
            assert set(p.name for p in relay_dir.iterdir()) == set(NAMES)
            evidence = json.loads((relay_dir.parent / "watchdog-relays.json").read_text())
            seen_pids.extend(item["pid"] for item in evidence["children"].values())
            assert len(set(seen_pids)) == 2
            assert all(Path(f"/proc/{pid}").exists() for pid in seen_pids)
        result = docker(args, timeout)
        if args[0] == "create" and fault == "wrong-relay-mount":
            next(m for m in docker.item["Mounts"] if m["Destination"] == MOUNT_TARGET)["RW"] = True
        if args[0] == "create" and fault == "resource-drift":
            docker.item["HostConfig"]["CapAdd"] = ["NET_ADMIN"]
        if args[0] == "start":
            assert pending.is_file()
            probe_synthetic_relays(relay_dir, deadline=time.monotonic() + 5)
            if fault == "socket-replaced":
                # Replace an identified socket with a foreign file; never unlink it.
                preserved = relay_dir / NAMES[0]
                preserved.unlink()
                preserved.write_text("foreign")
            if fault != "missing-marker":
                result = Docker.response(args, result.stdout + PROBE_MARKER + "\n")
        return result

    evidence = execute_supervised_synthetic(
        parent=short_relay_parent, image_id=IMAGE, expected_revision=REVISION,
        run_id=RUN, runner=runner, synthetic_relays=True,
    )
    assert relay_dir is not None
    assert all(not Path(f"/proc/{pid}").exists() for pid in seen_pids)
    relay_clean = json.loads((relay_dir.parent / "watchdog-relay-cleanup.json").read_text())["cleanup_verified"]
    if fault == "socket-replaced":
        assert preserved.read_text() == "foreign"
        assert not relay_clean
    else:
        assert relay_clean
        assert not list(relay_dir.iterdir())
    if fault == "":
        assert evidence.reason == "PASS" and evidence.cleanup_verified
        assert not pending.exists()
    elif fault in ("missing-marker", "wrong-relay-mount", "resource-drift"):
        assert evidence.reason != "PASS" and evidence.cleanup_verified
        assert not pending.exists()
    else:
        assert evidence.reason != "PASS" and not evidence.cleanup_verified
        assert pending.exists()
    if fault in ("wrong-relay-mount", "unknown-create", "resource-drift"):
        assert not any(c[0] == "start" for c in docker.commands)


def test_relay_mode_rejects_injected_clock_before_docker(short_relay_parent):
    runner = Docker()
    with pytest.raises(OneshotError, match="MD08_F2D2_CLOCK_DOMAIN_INVALID"):
        execute_supervised_synthetic(
            parent=short_relay_parent, image_id=IMAGE, expected_revision=REVISION,
            run_id=RUN, runner=runner, synthetic_relays=True, mono_clock=lambda: 100.0,
        )
    assert not runner.commands


@pytest.mark.parametrize("fault", ["second-spawn-failed", "ready-child-killed"])
def test_relay_startup_failure_blocks_create_and_preserves_pending(
        short_relay_parent, private_watchdog_registry, monkeypatch, fault):
    from app.md08_c5f2d2_relay_lifecycle import RelayChildren

    docker = Docker()
    pending = private_watchdog_registry / "pending.json"
    processes = []
    original = RelayChildren.start

    def start(obj):
        assert pending.is_file()
        if fault == "second-spawn-failed":
            popen = subprocess.Popen
            def spawn(*args, **kwargs):
                if processes:
                    raise OSError("synthetic second child spawn failure")
                proc = popen(*args, **kwargs)
                processes.append(proc)
                return proc
            with monkeypatch.context() as mp:
                mp.setattr(subprocess, "Popen", spawn)
                original(obj)
        else:
            original(obj)
            processes.extend(obj.children.values())
            processes[0].kill()
            processes[0].wait(timeout=3)

    monkeypatch.setattr(RelayChildren, "start", start)
    evidence = execute_supervised_synthetic(
        parent=short_relay_parent, image_id=IMAGE, expected_revision=REVISION,
        run_id=RUN, runner=docker, synthetic_relays=True,
    )
    assert processes
    assert all(proc.poll() is not None for proc in processes)
    assert not evidence.cleanup_verified and evidence.reason != "PASS"
    assert pending.exists()
    assert not any(c[0] in ("create", "start", "rm") for c in docker.commands)
    scratch = Path(json.loads(pending.read_text())["scratch"])
    assert not list((scratch / "relay").iterdir())
    assert json.loads((scratch / "watchdog-relay-cleanup.json").read_text())["cleanup_verified"]


@pytest.mark.parametrize("blocked_at", [1, 2, 3])
def test_relay_admission_rechecked_under_same_deadline(
        short_relay_parent, private_watchdog_registry, monkeypatch, blocked_at):
    original = watchdog.validate_host_admission
    docker = Docker()
    deadlines = []
    pending = private_watchdog_registry / "pending.json"

    def admit(**kwargs):
        deadlines.append(kwargs["outer_deadline_monotonic"])
        if len(deadlines) == blocked_at:
            raise OneshotError("MD08_C5C2_HOST_PRIORITY_BLOCKED")
        return original(**kwargs)

    monkeypatch.setattr(watchdog, "validate_host_admission", admit)
    result = execute_supervised_synthetic(
        parent=short_relay_parent, image_id=IMAGE, expected_revision=REVISION,
        run_id=RUN, runner=docker, synthetic_relays=True,
    )
    assert len(deadlines) == blocked_at and len(set(deadlines)) == 1
    assert not any(c[0] == "start" for c in docker.commands)
    assert result.reason != "PASS"
    if blocked_at == 1:
        assert not pending.exists()
        assert not any(c[0] == "create" for c in docker.commands)
    elif blocked_at == 2:
        assert pending.exists() and not result.cleanup_verified
        assert not any(c[0] == "create" for c in docker.commands)
    else:
        assert result.cleanup_verified and not pending.exists()
        assert docker.removed
    if blocked_at > 1:
        scratch = Path(result.scratch)
        assert not list((scratch / "relay").iterdir())
        assert json.loads((scratch / "watchdog-relay-cleanup.json").read_text())["cleanup_verified"]
