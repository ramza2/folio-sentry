#!/usr/bin/env python3
"""Host-only systemd entry point. Explicit private approval, pinned backend, no retry."""
import argparse
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import tempfile

PROJECT = "foliosentry-prod"
IMAGE = re.compile(r"sha256:[0-9a-f]{64}")
CONTAINER = re.compile(r"[0-9a-f]{64}")
RESULT = re.compile(
    r"MD06_STATUS=(COMPLETE|COMPLETE_WITH_CONFLICTS|STOPPED_ON_ERROR|NO_TARGETS|ALREADY_ATTEMPTED_OR_BUSY|"
    r"TOKEN_NOT_READY_GAP|TOKEN_NOT_READY_DENIED)"
    r" ATTEMPTS=([0-9]+) INSERTED=([0-9]+) UNCHANGED=([0-9]+) EMPTY=([0-9]+)"
    r"(?: CONFLICTS=([0-9]{1,4}))?"
)
FAILURE = re.compile(
    r"MD06_FAILURE_STAGE=(PROVIDER_INIT|WINDOW|FETCH|BATCH_CONTRACT|QUALITY|STORE)"
    r" MD06_FAILURE_REASON=(TOKEN|RATE_LIMIT|KIS_ERROR|DATA_CONTRACT|QUALITY|"
    r"PRICE_CONFLICT|STORAGE|DB_ERROR|COLLECTION_GUARD|UNKNOWN)"
)
KEYS = {"enabled", "allow_new_token", "backend_image"}
# Stay under systemd TimeoutStartSec=20min. Inner `timeout` SIGTERM/KILL the
# collector inside the container so a host-side kill of `docker exec` does not
# leave orphan KIS/DB work (docker exec clients do not always propagate signals).
WRAPPER_EXEC_TIMEOUT_SEC = 19 * 60
KILL_GRACE_SEC = 30
HOST_CLIENT_TIMEOUT_SEC = WRAPPER_EXEC_TIMEOUT_SEC + KILL_GRACE_SEC + 15


def private(info, kind, mode):
    return kind(info.st_mode) and info.st_uid == os.geteuid() and stat.S_IMODE(info.st_mode) == mode


def read_config(directory):
    if not private(directory.lstat(), stat.S_ISDIR, 0o700):
        raise ValueError("UNSAFE_CONFIG_DIR")
    fd = os.open(directory / "md06-schedule.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not private(info, stat.S_ISREG, 0o600) or info.st_nlink != 1 or info.st_size > 4096:
            raise ValueError("UNSAFE_CONFIG")
        data = json.load(stream)
    if not isinstance(data, dict) or set(data) != KEYS:
        raise ValueError("INVALID_CONFIG")
    if type(data["enabled"]) is not bool or type(data["allow_new_token"]) is not bool:
        raise ValueError("INVALID_FLAGS")
    if not isinstance(data["backend_image"], str) or IMAGE.fullmatch(data["backend_image"]) is None:
        raise ValueError("INVALID_IMAGE")
    return data


def docker(args, timeout=None):
    return subprocess.run(["docker", *args], text=True, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL, check=False, timeout=timeout)


def checked(run, args):
    result = run(args)
    if result.returncode != 0:
        raise ValueError("DOCKER_PREFLIGHT_FAILED")
    return result.stdout.strip()


def collect(market, config, run=docker, *, on_failure=None):
    if market not in ("KR", "US"):
        raise ValueError("INVALID_MARKET")
    if not config["enabled"]:
        return "DISABLED", None, 2
    if os.geteuid() == 0:
        raise ValueError("ROOT_FORBIDDEN")
    ids = checked(run, ["ps", "--no-trunc", "-q",
        "--filter", f"label=com.docker.compose.project={PROJECT}",
        "--filter", "label=com.docker.compose.service=backend"]).splitlines()
    if len(ids) != 1 or CONTAINER.fullmatch(ids[0]) is None:
        raise ValueError("BACKEND_NOT_UNIQUE")
    cid = ids[0]
    expected_user = f"{os.geteuid()}:{os.getegid()}"
    check = checked(run, ["inspect", "--format",
        '{{.Image}}|{{.State.Health.Status}}|{{.Config.User}}|'
        '{{index .Config.Labels "com.docker.compose.project"}}|'
        '{{index .Config.Labels "com.docker.compose.service"}}', cid])
    if check != "|".join((config["backend_image"], "healthy", expected_user, PROJECT, "backend")):
        raise ValueError("BACKEND_IDENTITY_MISMATCH")
    exec_args = ["exec", "--user", expected_user,
        "-e", "FOLIOSENTRY_MD06_AUTO_COLLECT_ENABLED=yes",
        "-e", "FOLIOSENTRY_MD06_STORAGE_ENABLED=yes",
        "-e", "FOLIOSENTRY_MD06_SAFE_DIAGNOSTICS=yes",
        "-e", "FOLIOSENTRY_MD06_NEW_TOKEN_ISSUE_ALLOWED=" + ("yes" if config["allow_new_token"] else "no"),
        cid, "timeout", f"--kill-after={KILL_GRACE_SEC}s", f"{WRAPPER_EXEC_TIMEOUT_SEC}s",
        "python", "-m", "app.md06_daily_collector", "--market", market,
        "--confirm-reference-collection"]
    try:
        result = run(exec_args, timeout=HOST_CLIENT_TIMEOUT_SEC)
    except TypeError:
        # Test fakes may only accept args; production docker() accepts timeout=.
        result = run(exec_args)
    except subprocess.TimeoutExpired:
        # Host client timed out; inner timeout should already have stopped work.
        return "REVIEW_REQUIRED", None, 1
    line = result.stdout.strip()
    lines = line.split("\n")
    match = RESULT.fullmatch(lines[0])
    failure = FAILURE.fullmatch(lines[1]) if len(lines) == 2 else None
    if len(lines) != 1 and not (
        failure and match and match.group(1) == "STOPPED_ON_ERROR"
        and result.returncode == 1
    ):
        return "REVIEW_REQUIRED", None, 1
    if match:
        status = match.group(1)
        counts = dict(zip(("attempts", "inserted", "unchanged", "empty"),
                          (int(v) for v in match.groups()[1:5])))
        raw_conflicts = match.group(6)
        if raw_conflicts is not None:
            conflicts = int(raw_conflicts)
            attempts = counts["attempts"]
            total = counts["inserted"] + counts["unchanged"] + conflicts
            # 15 targets, <=90 calendar dates/target, including empty responses.
            # Only committed earlier targets count even if a later fetch fails.
            if (attempts > 15 or counts["empty"] > attempts
                    or total > 90 * (attempts - counts["empty"])
                    or (status == "COMPLETE_WITH_CONFLICTS" and conflicts == 0)
                    or (status == "COMPLETE" and conflicts != 0)
                    or (status not in ("COMPLETE", "COMPLETE_WITH_CONFLICTS",
                                       "STOPPED_ON_ERROR")
                        and any((*counts.values(), conflicts)))):
                return "REVIEW_REQUIRED", None, 1
            counts["conflicts"] = conflicts
        elif status == "COMPLETE_WITH_CONFLICTS":
            return "REVIEW_REQUIRED", None, 1
        if result.returncode == (1 if status == "STOPPED_ON_ERROR" else 0):
            if failure and on_failure is not None:
                on_failure(*failure.groups())
            return status, counts, result.returncode
    if result.returncode == 0 and line == "MD06_STATUS=OUTSIDE_WINDOW":
        return "OUTSIDE_WINDOW", None, 0
    # timeout(1) exits 124/137 when it kills the child; treat as review, no echo.
    # Never echo unknown subprocess output (may include private values).
    return "REVIEW_REQUIRED", None, 1


def write_status(directory, market, status, counts):
    # Latest invocation only; original durable per-date attempt markers remain
    # authoritative for duplicate prevention, not proof of success.
    payload = {"market": market, "recorded_at": datetime.now(timezone.utc).isoformat(),
               "status": status, "counts": counts}
    fd, tmp = tempfile.mkstemp(prefix=".md06-status-", dir=directory)
    try:
        with os.fdopen(fd, "w") as stream:
            json.dump(payload, stream, sort_keys=True)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, directory / f"md06-last-{market}.json")
        dirfd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(dirfd)
        finally:
            os.close(dirfd)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--market", choices=("KR", "US"), required=True)
    parser.add_argument("--confirm-scheduled-collection", action="store_true")
    args = parser.parse_args()
    if not args.confirm_scheduled_collection:
        print("MD06_SCHEDULE_DISABLED")
        return 2
    directory = Path.home() / ".config" / "folio-sentry"
    try:
        config = read_config(directory)
        if not config["enabled"]:
            print("MD06_SCHEDULE_DISABLED")
            return 2
    except Exception:
        print("MD06_SCHEDULE_CONFIG_UNAVAILABLE_OR_UNSAFE")
        return 2
    failures = []
    try:
        status, counts, code = collect(
            args.market, config, on_failure=lambda stage, reason: failures.append((stage, reason)),
        )
    except Exception:
        status, counts, code = "PREFLIGHT_FAILED", None, 1
    try:
        write_status(directory, args.market, status, counts)
    except Exception:
        print("MD06_SCHEDULE_STATUS_WRITE_FAILED")
        return 1
    print("MD06_SCHEDULE_MARKET=" + args.market)
    print("MD06_SCHEDULE_STATUS=" + status)
    if counts is not None:
        print(" ".join(k.upper() + "=" + str(v) for k, v in counts.items()))
    if status == "STOPPED_ON_ERROR" and failures:
        stage, reason = failures[0]
        print(f"MD06_FAILURE_STAGE={stage} MD06_FAILURE_REASON={reason}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
