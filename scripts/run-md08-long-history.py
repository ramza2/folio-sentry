#!/usr/bin/env python3
"""Host-only MD08C3 wrapper (default OFF). Not installed/activated by merge.

Always routes mutating collect through ``--isolated`` so the in-container CLI
supervises a worker process group. Outer ``timeout(1)`` and inner MD08 hard
timeout both target process groups. Caps align with MD06 headroom.

MD06 timer/service/next-fire observation is delivered via
``~/.local/state/folio-sentry/kis-shared/md06-host-observation.json`` (host
writes, container reads at ``/run/kis-state/...``). This wrapper does not invent
facts; it only forwards a pre-written private observation file when present.

Path contracts (MD08C4-A): secrets ``/run/kis/appkey|appsecret``, progress
``/run/md08-progress``, schedule RO ``/run/md06-ro``.

**Hard block (C4-A/C4-B):** ``collect-window`` via this docker-exec wrapper remains
refused. Dedicated oneshot collector is MD08C4-B
(``scripts/run-md08-oneshot-collector.py``) and is itself code-blocked until
C4-C. Do not treat path alignment as collect authorization. Live HTTPS remains
gated separately.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

PROJECT = "foliosentry-prod"
IMAGE = re.compile(r"sha256:[0-9a-f]{64}")
CONTAINER = re.compile(r"[0-9a-f]{64}")
COMMANDS = (
    "plan", "plan-create", "status", "start", "pause", "resume", "recover", "cancel",
    "collect-window",
)
INNER_HARD_TIMEOUT_SEC = 90
TERM_GRACE_SEC = 5
KILL_WAIT_SEC = 15
WRAPPER_EXEC_TIMEOUT_SEC = INNER_HARD_TIMEOUT_SEC + TERM_GRACE_SEC + KILL_WAIT_SEC + 30
HOST_CLIENT_TIMEOUT_SEC = WRAPPER_EXEC_TIMEOUT_SEC + 30
ISOLATED_COMMANDS = frozenset({"start", "collect-window"})
OBS_SCHEMA = "MD08C3_MD06_OBS_FILE_V1"
OBS_NAME = "md06-host-observation.json"
# Existing KIS secret path contract (docs/KIS_FIRST_READONLY_PROBE.md).
KIS_APPKEY_NAME = "kis_appkey"
KIS_APPSECRET_NAME = "kis_appsecret"
# Container destinations aligned with MiniPC MD05 binds + MD08C4-A progress.
CONTAINER_KIS_STATE = "/run/kis-state"
CONTAINER_KIS_APPKEY = "/run/kis/appkey"
CONTAINER_KIS_APPSECRET = "/run/kis/appsecret"
CONTAINER_MD08_PROGRESS = "/run/md08-progress"
CONTAINER_MD06_RO = "/run/md06-ro"
FORBIDDEN_PREFIXES = ("/run/foliosentry/", "/var/foliosentry/")


def private(info, kind, mode):
    return kind(info.st_mode) and info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == mode


def read_config(directory: Path) -> dict:
    if not private(directory.lstat(), stat.S_ISDIR, 0o700):
        raise ValueError("UNSAFE_CONFIG_DIR")
    path = directory / "md08-schedule.json"
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not private(info, stat.S_ISREG, 0o600) or info.st_nlink != 1 or info.st_size > 4096:
            raise ValueError("UNSAFE_CONFIG")
        data = json.load(stream)
    keys = {"enabled", "allow_new_token", "ops_live_https", "backend_image", "approval_id"}
    if not isinstance(data, dict) or set(data) != keys:
        raise ValueError("INVALID_CONFIG")
    if not all(type(data[k]) is bool for k in ("enabled", "allow_new_token", "ops_live_https")):
        raise ValueError("INVALID_FLAGS")
    if not isinstance(data["backend_image"], str) or IMAGE.fullmatch(data["backend_image"]) is None:
        raise ValueError("INVALID_IMAGE")
    if not isinstance(data["approval_id"], str) or not data["approval_id"]:
        raise ValueError("INVALID_APPROVAL")
    return data


def validate_observation_file(path: Path) -> Path:
    """Reuse MD06 shared-state privacy contract; require both markets + schema."""
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not private(info, stat.S_ISREG, 0o600) or info.st_nlink != 1 or info.st_size > 16_384:
            raise ValueError("UNSAFE_OBS_FILE")
        data = json.load(stream)
    if not isinstance(data, dict) or data.get("schema") != OBS_SCHEMA:
        raise ValueError("INVALID_OBS_SCHEMA")
    if "KR" not in data or "US" not in data or "written_at" not in data:
        raise ValueError("INVALID_OBS_MARKETS")
    return path


def validate_secret_file(path: Path) -> Path:
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        info = os.fstat(fd)
        if not private(info, stat.S_ISREG, 0o600) or (info.st_mode & 0o077):
            raise ValueError("UNSAFE_SECRET_FILE")
    finally:
        os.close(fd)
    return path


def docker(args, timeout=None):
    return subprocess.run(
        ["docker", *args], text=True, stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, check=False, timeout=timeout,
    )


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=COMMANDS)
    parser.add_argument("--confirm-owner-command", action="store_true")
    parser.add_argument("--instrument", default="")
    parser.add_argument("--target-end", default="")
    args = parser.parse_args(argv)
    if args.command != "plan" and args.command != "status" and not args.confirm_owner_command:
        print("MD08C3_ERROR=MD08_C3_OWNER_CONFIRM_REQUIRED")
        return 2
    if os.geteuid() == 0:
        print("MD08C3_ERROR=ROOT_FORBIDDEN")
        return 2
    # C4-A: docker-exec collect-window is not an authorized ops path.
    if args.command == "collect-window":
        print("MD08C3_ERROR=MD08_C4A_COLLECT_WINDOW_BLOCKED_UNTIL_C4B")
        return 2
    directory = Path.home() / ".config" / "folio-sentry"
    try:
        config = read_config(directory)
    except (OSError, ValueError) as exc:
        print(f"MD08C3_ERROR={exc}")
        return 1
    if not config["enabled"]:
        print("MD08C3_STATUS=DISABLED")
        return 2
    existing = os.environ.get("FOLIOSENTRY_MD08_OWNER_APPROVAL_ID", "").strip()
    if existing and existing != config["approval_id"]:
        print("MD08C3_ERROR=MD08_C3_ISOLATED_APPROVAL_ENV_CONFLICT")
        return 1
    ids = docker([
        "ps", "--no-trunc", "-q",
        "--filter", f"label=com.docker.compose.project={PROJECT}",
        "--filter", "label=com.docker.compose.service=backend",
    ]).stdout.strip().splitlines()
    if len(ids) != 1 or CONTAINER.fullmatch(ids[0]) is None:
        print("MD08C3_ERROR=BACKEND_NOT_UNIQUE")
        return 1
    cid = ids[0]
    expected_user = f"{os.geteuid()}:{os.getegid()}"
    check = docker(["inspect", "--format",
        '{{.Image}}|{{.State.Health.Status}}|{{.Config.User}}|'
        '{{index .Config.Labels "com.docker.compose.project"}}|'
        '{{index .Config.Labels "com.docker.compose.service"}}', cid]).stdout.strip()
    if check != "|".join((config["backend_image"], "healthy", expected_user, PROJECT, "backend")):
        print("MD08C3_ERROR=BACKEND_IDENTITY_MISMATCH")
        return 1

    # Observation delivery: real MiniPC kis-shared under ~/.local/state (MD05 mount).
    state_root = Path.home() / ".local" / "state" / "folio-sentry"
    kis_shared = state_root / "kis-shared"
    obs_host = kis_shared / OBS_NAME
    for bad in FORBIDDEN_PREFIXES:
        if CONTAINER_KIS_APPKEY.startswith(bad) or CONTAINER_KIS_STATE.startswith(bad):
            print("MD08C3_ERROR=MD08_C4A_FORBIDDEN_PATH")
            return 1
    env_extra: list[str] = [
        "-e", f"FOLIOSENTRY_MD06_STATE_DIR={CONTAINER_KIS_STATE}",
        "-e", f"FOLIOSENTRY_MD06_RO_DIR={CONTAINER_MD06_RO}",
        "-e", f"FOLIOSENTRY_MD08_PROGRESS_DIR={CONTAINER_MD08_PROGRESS}",
        "-e", f"FOLIOSENTRY_MD08_MD06_OBSERVATION_FILE={CONTAINER_KIS_STATE}/{OBS_NAME}",
    ]
    if obs_host.exists():
        try:
            validate_observation_file(obs_host)
        except (OSError, ValueError) as exc:
            print(f"MD08C3_ERROR={exc}")
            return 1

    cli = [
        "python", "-m", "app.md08_collector_cli", args.command,
        "--approval-id", config["approval_id"],
        "--md06-dir", CONTAINER_KIS_STATE,
        "--md06-ro-dir", CONTAINER_MD06_RO,
        "--progress-dir", CONTAINER_MD08_PROGRESS,
        "--require-split-roots",
    ]
    if args.command not in ("plan", "status"):
        cli.append("--confirm-owner-command")
    if args.command in ISOLATED_COMMANDS:
        cli.extend([
            "--isolated",
            "--hard-timeout-seconds", str(INNER_HARD_TIMEOUT_SEC),
        ])
    if args.instrument:
        cli.extend(["--instrument", args.instrument])
    if args.target_end:
        cli.extend(["--target-end", args.target_end])
    if args.command == "collect-window" and config["ops_live_https"]:
        # Existing secret path policy — never invent alternate credential stores.
        appkey = directory / KIS_APPKEY_NAME
        appsecret = directory / KIS_APPSECRET_NAME
        try:
            validate_secret_file(appkey)
            validate_secret_file(appsecret)
        except (OSError, ValueError) as exc:
            print(f"MD08C3_ERROR={exc}")
            return 1
        # Paths inside the container must match existing RO binds (MiniPC preflight).
        cli.extend([
            "--appkey-file", CONTAINER_KIS_APPKEY,
            "--appsecret-file", CONTAINER_KIS_APPSECRET,
        ])

    cmd = [
        "exec", "--user", expected_user,
        "-e", "FOLIOSENTRY_MD08_LONG_HISTORY_ENABLED=yes",
        "-e", "FOLIOSENTRY_MD08_NEW_TOKEN_ISSUE_ALLOWED="
        + ("yes" if config["allow_new_token"] else "no"),
        "-e", "FOLIOSENTRY_MD08_OPS_LIVE_HTTPS_APPROVED="
        + ("yes" if config["ops_live_https"] else "no"),
        "-e", f"FOLIOSENTRY_MD08_OWNER_APPROVAL_ID={config['approval_id']}",
        "-e", f"FOLIOSENTRY_MD08_PROCESS_HARD_TIMEOUT_SECONDS={INNER_HARD_TIMEOUT_SEC}",
        *env_extra,
        cid,
        "timeout", f"--kill-after={KILL_WAIT_SEC}s", f"{WRAPPER_EXEC_TIMEOUT_SEC}s",
        *cli,
    ]
    try:
        result = docker(cmd, timeout=HOST_CLIENT_TIMEOUT_SEC)
    except subprocess.TimeoutExpired:
        print("MD08C3_STATUS=HARD_TIMEOUT")
        return 1
    for row in (result.stdout or "").strip().splitlines():
        if row.startswith("MD08C3_"):
            print(row)
    if result.returncode in (124, 137):
        print("MD08C3_STATUS=HARD_TIMEOUT")
        return 1
    return 0 if result.returncode == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
