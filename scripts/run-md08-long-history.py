#!/usr/bin/env python3
"""Host-only MD08C3 wrapper (default OFF). Not installed/activated by merge.

Pins a healthy FolioSentry backend container and runs the owner CLI under an
in-container hard timeout. No auto retry/schedule. Live HTTPS remains gated by
separate private env approval — this script does not enable MiniPC collection.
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
COMMANDS = ("plan", "status", "start", "pause", "resume", "recover", "cancel")
# Stay under a conservative host budget; inner timeout SIGTERM/KILL the child.
WRAPPER_EXEC_TIMEOUT_SEC = 19 * 60
KILL_GRACE_SEC = 30
HOST_CLIENT_TIMEOUT_SEC = WRAPPER_EXEC_TIMEOUT_SEC + KILL_GRACE_SEC + 15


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
    if not args.confirm_owner_command:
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
    # Default-off live HTTPS even when wrapper enabled for plan/status/start.
    if config["ops_live_https"]:
        # Still requires container env + separate owner approval; never silent.
        pass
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
    cmd = [
        "exec", "--user", expected_user,
        "-e", "FOLIOSENTRY_MD08_LONG_HISTORY_ENABLED=yes",
        "-e", "FOLIOSENTRY_MD08_NEW_TOKEN_ISSUE_ALLOWED="
        + ("yes" if config["allow_new_token"] else "no"),
        "-e", "FOLIOSENTRY_MD08_OPS_LIVE_HTTPS_APPROVED="
        + ("yes" if config["ops_live_https"] else "no"),
        "-e", f"FOLIOSENTRY_MD08_OWNER_APPROVAL_ID={config['approval_id']}",
        cid, "timeout", f"--kill-after={KILL_GRACE_SEC}s", f"{WRAPPER_EXEC_TIMEOUT_SEC}s",
        "python", "-m", "app.md08_collector_cli", args.command,
        "--approval-id", config["approval_id"],
        "--confirm-owner-command",
    ]
    if args.instrument:
        cmd.extend(["--instrument", args.instrument])
    if args.target_end:
        cmd.extend(["--target-end", args.target_end])
    try:
        result = docker(cmd, timeout=HOST_CLIENT_TIMEOUT_SEC)
    except subprocess.TimeoutExpired:
        print("MD08C3_STATUS=HARD_TIMEOUT")
        return 1
    line = (result.stdout or "").strip().splitlines()
    # Echo only MD08C3_* lines (counts/codes). Never raw upstream bodies.
    for row in line:
        if row.startswith("MD08C3_"):
            print(row)
    if result.returncode in (124, 137):
        print("MD08C3_STATUS=HARD_TIMEOUT")
        return 1
    return 0 if result.returncode == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
