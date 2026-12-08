"""Offline host wrapper tests. Docker is faked; no real credentials/network."""
import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
spec = importlib.util.spec_from_file_location("schedule", ROOT / "scripts/run-reference-collection.py")
schedule = importlib.util.module_from_spec(spec)
spec.loader.exec_module(schedule)
IMAGE = "sha256:" + "1" * 64
CID = "2" * 64


class ScheduleTest(unittest.TestCase):
    def setUp(self):
        self.config = {"enabled": True, "allow_new_token": False, "backend_image": IMAGE}
        self.calls = []
        self.inspection = IMAGE + "|healthy|1000:1000|foliosentry-prod|backend"
        self.result = (0, "MD06_STATUS=COMPLETE ATTEMPTS=1 INSERTED=60 UNCHANGED=0 EMPTY=0")

    def fake(self, args, timeout=None):
        self.calls.append(args)
        self.last_timeout = timeout
        if args[0] == "ps":
            rc, output = 0, CID
        elif args[0] == "inspect":
            rc, output = 0, self.inspection
        else:
            self.assertEqual(args[0], "exec")
            rc, output = self.result
        return subprocess.CompletedProcess(args, rc, output)

    def run_collection(self, market="KR"):
        with patch.object(schedule.os, "geteuid", return_value=1000), patch.object(schedule.os, "getegid", return_value=1000):
            return schedule.collect(market, self.config, self.fake)

    def test_disabled_no_docker(self):
        self.config["enabled"] = False
        self.assertEqual(self.run_collection(), ("DISABLED", None, 2))
        self.assertEqual(self.calls, [])

    def test_exact_single_exec_and_flags(self):
        status, counts, code = self.run_collection()
        self.assertEqual((status, code), ("COMPLETE", 0))
        self.assertEqual(counts, {"attempts":1,"inserted":60,"unchanged":0,"empty":0})
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.calls[-1], ["exec", "--user", "1000:1000",
            "-e", "FOLIOSENTRY_MD06_AUTO_COLLECT_ENABLED=yes",
            "-e", "FOLIOSENTRY_MD06_STORAGE_ENABLED=yes",
            "-e", "FOLIOSENTRY_MD06_SAFE_DIAGNOSTICS=yes",
            "-e", "FOLIOSENTRY_MD06_NEW_TOKEN_ISSUE_ALLOWED=no", CID,
            "timeout", "--kill-after=30s", "1140s",
            "python", "-m", "app.md06_daily_collector", "--market", "KR",
            "--confirm-reference-collection"])
        self.assertEqual(self.last_timeout, schedule.HOST_CLIENT_TIMEOUT_SEC)
        self.config["allow_new_token"] = True
        self.run_collection("US")
        self.assertIn("FOLIOSENTRY_MD06_NEW_TOKEN_ISSUE_ALLOWED=yes", self.calls[-1])
        self.assertIn("timeout", self.calls[-1])

    def test_wrong_image_or_unhealthy_never_exec(self):
        for inspection in (self.inspection.replace(IMAGE, "sha256:"+"9"*64),
                           self.inspection.replace("healthy", "unhealthy"),
                           self.inspection.replace("1000:1000", "root")):
            self.inspection = inspection
            self.calls.clear()
            with self.assertRaises(ValueError):
                self.run_collection()
            self.assertEqual(len(self.calls), 2)

    def test_errors_no_retry_no_raw_output(self):
        self.result = (1, "private upstream details")
        self.assertEqual(self.run_collection(), ("REVIEW_REQUIRED", None, 1))
        self.assertEqual(len(self.calls), 3)
        self.result = (1, "MD06_STATUS=STOPPED_ON_ERROR ATTEMPTS=1 INSERTED=0 UNCHANGED=0 EMPTY=0")
        self.assertEqual(self.run_collection()[0], "STOPPED_ON_ERROR")
        self.assertEqual(len(self.calls), 6)

    def test_safe_failure_diagnostic_and_legacy_contract(self):
        base = "MD06_STATUS=STOPPED_ON_ERROR ATTEMPTS=1 INSERTED=0 UNCHANGED=0 EMPTY=0"
        observed = []
        def run():
            with patch.object(schedule.os, "geteuid", return_value=1000), patch.object(schedule.os, "getegid", return_value=1000):
                return schedule.collect("KR", self.config, self.fake,
                                        on_failure=lambda *x: observed.append(x))
        self.result = (1, base + "\nMD06_FAILURE_STAGE=FETCH MD06_FAILURE_REASON=TOKEN")
        self.assertEqual(run()[0], "STOPPED_ON_ERROR")
        self.assertEqual(observed, [("FETCH", "TOKEN")])
        self.result = (1, base)
        self.assertEqual(run()[0], "STOPPED_ON_ERROR")
        self.assertEqual(len(observed), 1)
        for suffix in (
            "MD06_FAILURE_STAGE=FETCH MD06_FAILURE_REASON=SECRET_PRIVATE",
            "MD06_FAILURE_STAGE=UNKNOWN MD06_FAILURE_REASON=TOKEN",
            "MD06_FAILURE_STAGE=FETCH MD06_FAILURE_REASON=TOKEN\nprivate",
            "private upstream detail",
        ):
            self.result = (1, base + "\n" + suffix)
            self.assertEqual(run(), ("REVIEW_REQUIRED", None, 1))
        self.result = (0, base.replace("STOPPED_ON_ERROR", "COMPLETE")
                       + "\nMD06_FAILURE_STAGE=FETCH MD06_FAILURE_REASON=TOKEN")
        self.assertEqual(run(), ("REVIEW_REQUIRED", None, 1))
        self.assertEqual(len(observed), 1)
        self.assertEqual(sum(args[0] == "exec" for args in self.calls), 7)

    def test_window_exit_and_duplicate(self):
        self.result = (0, "MD06_STATUS=OUTSIDE_WINDOW")
        self.assertEqual(self.run_collection(), ("OUTSIDE_WINDOW", None, 0))
        self.result = (0, "MD06_STATUS=ALREADY_ATTEMPTED_OR_BUSY ATTEMPTS=0 INSERTED=0 UNCHANGED=0 EMPTY=0")
        self.assertEqual(self.run_collection()[0], "ALREADY_ATTEMPTED_OR_BUSY")

    def test_token_not_ready_statuses(self):
        self.result = (0, "MD06_STATUS=TOKEN_NOT_READY_GAP ATTEMPTS=0 INSERTED=0 UNCHANGED=0 EMPTY=0")
        self.assertEqual(self.run_collection(), (
            "TOKEN_NOT_READY_GAP",
            {"attempts": 0, "inserted": 0, "unchanged": 0, "empty": 0}, 0))
        self.result = (0, "MD06_STATUS=TOKEN_NOT_READY_DENIED ATTEMPTS=0 INSERTED=0 UNCHANGED=0 EMPTY=0")
        self.assertEqual(self.run_collection()[0], "TOKEN_NOT_READY_DENIED")

    def test_host_client_timeout_is_review_required(self):
        def boom(args, timeout=None):
            self.calls.append(args)
            if args[0] in ("ps", "inspect"):
                output = CID if args[0] == "ps" else self.inspection
                return subprocess.CompletedProcess(args, 0, output)
            raise subprocess.TimeoutExpired(cmd=args, timeout=timeout)
        with patch.object(schedule.os, "geteuid", return_value=1000), patch.object(
                schedule.os, "getegid", return_value=1000):
            self.assertEqual(
                schedule.collect("KR", self.config, boom),
                ("REVIEW_REQUIRED", None, 1))
        self.assertEqual(self.calls[-1][0], "exec")

    def test_private_config_and_status(self):
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            directory.chmod(0o700)
            file = directory / "md06-schedule.json"
            file.write_text(json.dumps(self.config))
            file.chmod(0o600)
            self.assertEqual(schedule.read_config(directory), self.config)
            schedule.write_status(directory, "KR", "COMPLETE", {"attempts": 1})
            status = directory / "md06-last-KR.json"
            self.assertEqual(status.stat().st_mode & 0o777, 0o600)
            self.assertEqual(json.loads(status.read_text())["status"], "COMPLETE")
            schedule.write_status(directory, "KR", "REVIEW_REQUIRED", None)
            self.assertEqual(json.loads(status.read_text())["status"], "REVIEW_REQUIRED")
            file.chmod(0o644)
            with self.assertRaises(ValueError):
                schedule.read_config(directory)
            file.unlink()
            file.symlink_to(status)
            with self.assertRaises(OSError):
                schedule.read_config(directory)

    def test_units_market_local_and_no_retry(self):
        for market, zone in (("KR", "Asia/Seoul"), ("US", "America/New_York")):
            text = (ROOT / f"ops/systemd/foliosentry-collect-{market.lower()}.timer").read_text()
            self.assertIn("OnCalendar=Tue..Sat *-*-* 07:00:00 " + zone, text)
            self.assertIn("Persistent=false", text)
            self.assertIn("Unit=foliosentry-collect@" + market + ".service", text)
        service = (ROOT / "ops/systemd/foliosentry-collect@.service").read_text()
        self.assertIn("Restart=no", service)
        self.assertIn("--confirm-scheduled-collection", service)
        # Align with backend MAX_DEFER_SECONDS=600 plus collect headroom.
        self.assertIn("TimeoutStartSec=20min", service)
        self.assertGreaterEqual(20 * 60, 600)
        self.assertLess(schedule.WRAPPER_EXEC_TIMEOUT_SEC, 20 * 60)
        self.assertEqual(schedule.WRAPPER_EXEC_TIMEOUT_SEC, 19 * 60)


if __name__ == "__main__":
    unittest.main()
