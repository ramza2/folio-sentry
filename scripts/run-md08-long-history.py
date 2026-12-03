#!/usr/bin/env python3
"""Host-only MD08C3 wrapper (default OFF). Not installed/activated by merge.

Always routes mutating collect through ``--isolated`` so the in-container CLI
supervises a worker process group. Outer ``timeout(1)`` and inner MD08 hard
timeout both target process groups (timeout uses its own group; CLI isolation
uses start_new_session). Caps align with MD06 headroom — no unbounded override.

Live HTTPS remains gated by separate private env approval.
"""
from __future__ import annotations

import argparse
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
# Inner MD08 hard timeout max is 90s (< MD06 headroom 120). Outer timeout covers
# supervisor + TERM/KILL grace so docker-exec leftovers do not outlive the host.
INNER_HARD_TIMEOUT_SEC = 90
TERM_GRACE_SEC = 5
KILL_WAIT_SEC = 15
WRAPPER_EXEC_TIMEOUT_SEC = INNER_HARD_TIMEOUT_SEC + TERM_GRACE_SEC + KILL_WAIT_SEC + 30
HOST_CLIENT_TIMEOUT_SEC = WRAPPER_EXEC_TIMEOUT_SEC + 30
ISOLATED_COMMANDS = frozenset({"start", "collect-window"})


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
        import json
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
    directory = Path.home() / ".config" / "folio-sentry"
    try:
        config = read_config(directory)
    except (OSError, ValueError) as exc:
        print(f"MD08C3_ERROR={exc}")
        return 1
    if not config["enabled"]:
        print("MD08C3_STATUS=DISABLED")
        return 2
    # Do not overwrite a pre-set mismatched approval env on the host.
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

    cli = [
        "python", "-m", "app.md08_collector_cli", args.command,
        "--approval-id", config["approval_id"],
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

    cmd = [
        "exec", "--user", expected_user,
        "-e", "FOLIOSENTRY_MD08_LONG_HISTORY_ENABLED=yes",
        "-e", "FOLIOSENTRY_MD08_NEW_TOKEN_ISSUE_ALLOWED="
        + ("yes" if config["allow_new_token"] else "no"),
        "-e", "FOLIOSENTRY_MD08_OPS_LIVE_HTTPS_APPROVED="
        + ("yes" if config["ops_live_https"] else "no"),
        "-e", f"FOLIOSENTRY_MD08_OWNER_APPROVAL_ID={config['approval_id']}",
        "-e", f"FOLIOSENTRY_MD08_PROCESS_HARD_TIMEOUT_SECONDS={INNER_HARD_TIMEOUT_SEC}",
        cid,
        # timeout(1) sends signals to its process group; CLI --isolated uses a
        # nested new session for the worker — both must exit before we return.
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
