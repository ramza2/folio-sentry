"""Offline guard and command-contract tests; no Docker or host service access."""
import contextlib
import io
import itertools
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import md08f5b_minipc_isolated as f
from md08f4c2_recovery_contract import abandonment_record, never_started, ordered_intents

RID = "a" * 24
CID = "b" * 64
PG = "sha256:" + "c" * 64
BEFORE = {"db": ("d" * 64, PG, "true|old|0"),
          "backend": ("e" * 64, f.BACKEND_IMAGE, "true|old|0")}
CREATED = {"Status": "created", "Running": False, "StartedAt": "0001-01-01T00:00:00Z"}


class TestSharedContract(unittest.TestCase):
    def test_never_started_exact(self):
        self.assertTrue(never_started(CREATED))
        for change in ({"Status": "exited"}, {"Running": True},
                       {"StartedAt": "2026-12-18T00:00:00Z"}):
            self.assertFalse(never_started(dict(CREATED, **change)))

    def test_ordered_all_eight_combinations(self):
        for state in itertools.product((False, True), repeat=3):
            self.assertEqual(ordered_intents(*state), state in
                             [(False, False, False), (True, False, False),
                              (True, True, False), (True, True, True)])

    def test_abandonment_record_exact(self):
        self.assertEqual(abandonment_record(RID, "1"*64, "2"*64),
                         {"decision": "ABANDON_UNSTARTED_NO_RECOLLECT", "run_id": RID,
                          "pending_sha256": "1"*64, "receipt_sha256": "2"*64})


class TestCommandBoundaries(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.fx = f.Fixtures(self.root, RID, BEFORE)

    def test_default_readonly_only(self):
        with patch.object(f, "preflight") as pre, patch.object(f, "execute") as exe, \
             contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(f.main(["--candidate-sha", "f"*40]), 0)
            pre.assert_called_once()
            exe.assert_not_called()
            self.assertIn("READONLY_PREFLIGHT_PASS", out.getvalue())
            self.assertIn("PRODUCTION_ADMISSION=HOLD", out.getvalue())

    def test_execution_requires_exact_phrase(self):
        with patch.object(f, "execute") as exe, contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                f.main(["--candidate-sha", "f"*40, "--execute", "yes"])
            exe.assert_not_called()

    def test_hold_does_not_print_pass(self):
        with patch.object(f, "execute", side_effect=f.Hold("TEST")), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(f.main(["--candidate-sha", "f"*40, "--execute", f.CONFIRM]), 1)
            self.assertNotIn("MINIPC_ISOLATED_PASS", out.getvalue())
            self.assertIn("F5B_HOLD=TEST", out.getvalue())

    def test_invalid_id_or_duplicate_census_denied(self):
        for data in ("bad", CID + "\n" + CID, CID[:12]):
            with self.assertRaises(f.Hold):
                f.ids(data)

    def test_sanitized_command_environment(self):
        with patch.dict(os.environ, {"DOCKER_HOST": "tcp://bad", "KIS_TOKEN": "secret",
                                      "HTTP_PROXY": "http://bad", "PGHOST": "bad"}), \
             patch.object(f.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "", "")) as call:
            f.run(["/usr/bin/docker", "ps"])
            env = call.call_args.kwargs["env"]
            self.assertTrue(all(k not in env for k in ("DOCKER_HOST", "KIS_TOKEN", "HTTP_PROXY", "PGHOST")))
            self.assertEqual(env["DOCKER_CONFIG"], "/nonexistent")

    def test_local_docker_socket_pinned(self):
        with patch.object(f, "run", return_value=Mock(stdout=CID)) as call:
            f.docker("ps")
            self.assertEqual(call.call_args.args[0][:3],
                             ["/usr/bin/docker", "--host", "unix:///var/run/docker.sock"])

    def test_candidate_worktree_refused_before_git(self):
        with patch.object(f, "git") as git:
            with self.assertRaises(f.Hold):
                f.check_candidate(f.OPERATING, "a"*40)
            git.assert_not_called()

    def test_run_id_not_injectable(self):
        with self.assertRaises(f.Hold):
            f.Fixtures(self.root, "';DROP TABLE", BEFORE)

    def test_preflight_prior_resource_blocks(self):
        with patch.object(f, "check_host"), patch.object(f, "check_candidate"), \
             patch.object(f, "operating_snapshot", return_value=BEFORE), \
             patch.object(f, "container_ids", return_value=[CID]), \
             patch.object(f, "image_volumes") as images:
            with self.assertRaisesRegex(f.Hold, "PRIOR_FIXTURE_REMAINS"):
                f.preflight(self.root, "a"*40)
            images.assert_not_called()

    def test_busy_timer_blocks(self):
        # Retain the original busy-service regression with the named snapshot.
        service = "foliosentry-collect@KR.service"
        with patch.object(f, "run", return_value=Mock(stdout="")), \
             patch.object(f, "systemd_properties", return_value={
                 "Id": service, "LoadState": "loaded",
                 "ActiveState": "active", "SubState": "running"}):
            with self.assertRaisesRegex(f.Hold, "OPERATING_SERVICE_BUSY.*unit=" + service):
                f.quiet()

    def test_create_postgres_no_pull_no_prod_mount(self):
        with patch.object(f, "quiet"), patch.object(f, "docker", return_value=CID) as docker, \
             patch.object(self.fx, "inventory", return_value=[CID]), \
             patch.object(self.fx, "inspect", return_value={"State": CREATED}):
            self.assertEqual(self.fx.create("postgres"), CID)
            cmd = docker.call_args.args
            self.assertEqual(cmd[0], "create")
            self.assertIn("--pull=never", cmd)
            self.assertEqual(cmd[cmd.index("--network")+1], "none")
            self.assertEqual(cmd[-1], PG)
            self.assertNotIn("--volume", cmd)
            self.assertNotIn("--publish", cmd)
            self.assertNotIn("--privileged", cmd)
            self.assertTrue((self.root/"postgres-planned.json").is_file())
            self.assertFalse(any(str(f.OPERATING) in arg for arg in cmd))

    def test_worker_create_nonroot_no_real_secrets(self):
        with patch.object(f, "quiet"), patch.object(f, "docker", return_value=CID) as docker, \
             patch.object(self.fx, "inventory", return_value=[CID]), \
             patch.object(self.fx, "inspect", return_value={"State": CREATED}):
            self.fx.create("synthetic-http")
            cmd = docker.call_args.args
            self.assertEqual(cmd[cmd.index("--user")+1], "65534:65534")
            self.assertIn("--read-only", cmd)
            self.assertIn("--cap-drop", cmd)
            self.assertIn("ALL", cmd)
            self.assertNotIn("--env", cmd)
            self.assertIn(f.BACKEND_IMAGE, cmd)

    def test_never_started_worker_cannot_start(self):
        with patch.object(f, "quiet"), patch.object(self.fx, "inspect", return_value={"State": CREATED}), \
             patch.object(f, "docker") as docker:
            with self.assertRaisesRegex(f.Hold, "NEVER_STARTED_POLICY"):
                self.fx.start(CID, "never-started")
            docker.assert_not_called()

    def test_lost_create_response_retains_planned_identity(self):
        with patch.object(f, "quiet"), patch.object(f, "docker", side_effect=f.Hold("TIMEOUT")):
            with self.assertRaises(f.Hold):
                self.fx.create("postgres")
            self.assertIn("postgres", self.fx.specs)
            self.assertTrue((self.root/"postgres-planned.json").exists())

    def test_cleanup_unknown_role_refused_before_rm(self):
        with patch.object(self.fx, "inventory", return_value=[CID]), \
             patch.object(f, "one_inspect", return_value="unknown"), patch.object(f, "docker") as docker:
            with self.assertRaisesRegex(f.Hold, "CLEANUP_UNKNOWN_OBJECT"):
                self.fx.cleanup()
            docker.assert_not_called()

    def test_cleanup_only_proven_full_id(self):
        self.fx.specs["postgres"] = self.fx.spec("postgres")
        with patch.object(self.fx, "inventory", side_effect=[[CID], []]), \
             patch.object(f, "one_inspect", return_value="postgres"), \
             patch.object(self.fx, "inspect") as inspect, patch.object(f, "docker", return_value=CID) as docker:
            self.fx.cleanup()
            self.assertEqual(inspect.call_count, 2)
            self.assertEqual(docker.call_args.args, ("rm", "-f", CID))

    def test_bad_identity_denies_full_inspect(self):
        self.fx.specs["postgres"] = self.fx.spec("postgres")
        with patch.object(f, "one_inspect", return_value="wrong") as inspect:
            with self.assertRaisesRegex(f.Hold, "FIXTURE_OWNER_MISMATCH"):
                self.fx.inspect(CID, "postgres")
            self.assertEqual(inspect.call_count, 1)

    def test_inspect_rejects_bind_mount_or_bridge(self):
        self.fx.specs["postgres"] = spec = self.fx.spec("postgres")
        owner = "|".join((CID, "/" + spec["name"], PG, RID, "postgres"))
        host = {"NetworkMode": "none", "IpcMode": "private", "RestartPolicy": {"Name": "no"},
                "Tmpfs": spec["tmpfs"], "Memory": 384*1024**2, "NanoCpus": 500_000_000,
                "PidsLimit": 64, "SecurityOpt": ["no-new-privileges"]}
        item = {"Id": CID, "Name": "/"+spec["name"], "Image": PG, "State": CREATED,
                "Config": {"Labels": {f.RUN_LABEL: RID, f.ROLE_LABEL: "postgres", "traefik.enable": "false"}},
                "HostConfig": host, "Mounts": [], "NetworkSettings": {"Networks":{"none":{}}}}
        with patch.object(f, "one_inspect", side_effect=[owner, json.dumps(item)]):
            self.assertEqual(self.fx.inspect(CID, "postgres")["Id"], CID)
        for change in ({"Binds": ["/home/ramza:/host"]}, {"NetworkMode": "bridge"},
                       {"Privileged": True}, {"PortBindings": {"5432/tcp": [{}]}}):
            bad = dict(item, HostConfig=dict(host, **change))
            with patch.object(f, "one_inspect", side_effect=[owner, json.dumps(bad)]):
                with self.assertRaisesRegex(f.Hold, "FIXTURE_IDENTITY_OR_POLICY"):
                    self.fx.inspect(CID, "postgres")

    def test_sql_no_host_connection(self):
        with patch.object(self.fx, "inspect", return_value={"State": {"Running": True}}), \
             patch.object(f, "docker", return_value="1") as call:
            self.assertEqual(self.fx.sql(CID, "SELECT 1"), "1")
            self.assertEqual(call.call_args.args[:4], ("exec", "--user", "postgres", CID))
            self.assertIn("/var/run/postgresql", call.call_args.args)
            self.assertIn(f.PG_DB, call.call_args.args)

    def test_write_once_preserves_record(self):
        path = f.write_once(self.root, "pending.json", {"x": 1})
        original = f.digest(path)
        with self.assertRaises(FileExistsError):
            f.write_once(self.root, "pending.json", {"x": 2})
        self.assertEqual(f.digest(path), original)

    def test_recovery_out_of_order_or_wrong_digest_denied(self):
        path = f.write_once(self.root, "scope-intent.json", {"plan_sha256": "1"*64})
        with self.assertRaisesRegex(f.Hold, "FIXTURE_STEP_ORDER"):
            self.fx.recovery_intents("1"*64)
        path.unlink()
        f.write_once(self.root, "remove-intent.json", {"plan_sha256": "2"*64})
        with self.assertRaisesRegex(f.Hold, "FIXTURE_INTENT_DRIFT"):
            self.fx.recovery_intents("1"*64)

    def test_execute_cleanup_on_exercise_failure(self):
        state = self.root / "state"
        state.mkdir(mode=0o700)
        real_fd = os.open(state, os.O_RDONLY | os.O_DIRECTORY)
        fake = Mock()
        fake.exercise.side_effect = f.Hold("EXERCISE_FAILED")
        with patch.object(f, "STATE", state), patch.object(f, "state_lock", return_value=real_fd), \
             patch.object(f, "preflight", return_value=BEFORE), patch.object(f, "Fixtures", return_value=fake), \
             patch.object(f, "container_ids", return_value=[]), patch.object(f, "operating_snapshot", return_value=BEFORE), \
             patch.object(f, "quiet"), contextlib.redirect_stdout(io.StringIO()) as out:
            with self.assertRaisesRegex(f.Hold, "EXERCISE_FAILED"):
                f.execute(self.root, "a"*40)
            fake.cleanup.assert_called_once()
            self.assertIn("PRIVATE_FAILURE_EVIDENCE_RETAINED", out.getvalue())
            self.assertEqual(len(list(state.iterdir())), 1)

    def test_exercise_sequence_and_durable_records(self):
        db, child, http = "1"*64, "2"*64, "3"*64
        outputs = ["", "1", "", "true|false", RID, "0", "", "false|true", "", "0", "1", "0"]
        with patch.object(self.fx, "create", side_effect=[db, child, http]) as create, \
             patch.object(self.fx, "start") as start, patch.object(self.fx, "wait_db"), \
             patch.object(self.fx, "sql", side_effect=outputs) as sql, patch.object(f, "quiet"), \
             patch.object(self.fx, "inspect", side_effect=[{"State": CREATED}, {"State": CREATED},
                 {"State": {"Status": "exited", "ExitCode": 0}}]), \
             patch.object(self.fx, "inventory", return_value=[db]), \
             patch.object(f, "docker", side_effect=[child, "0", "F5B_SYNTHETIC_LOOPBACK_GET=1"]) as docker, \
             contextlib.redirect_stdout(io.StringIO()) as out:
            self.fx.exercise()
            self.assertEqual([x.args for x in create.call_args_list],
                             [("postgres",), ("never-started",), ("synthetic-http",)])
            self.assertEqual([x.args for x in start.call_args_list],
                             [(db, "postgres"), (http, "synthetic-http")])
            self.assertTrue(all(x.args[0] == db for x in sql.call_args_list))
            self.assertEqual(docker.call_args_list[0].args, ("rm", child))
            self.assertTrue((self.root/"pending.json").exists())
            approval = json.loads((self.root/"synthetic-abandonment-record.json").read_text())
            self.assertEqual(approval["receipt_sha256"], f.digest(self.root/"receipt.json"))
            self.assertEqual(approval["pending_sha256"], f.digest(self.root/"pending.json"))
            self.assertIn("F5B_SYNTHETIC_LOOPBACK_GET=1", out.getvalue())

    def test_loopback_payload_has_no_live_endpoint(self):
        compile(f.HTTP_FIXTURE, "<fixture>", "exec")
        self.assertIn('{"lo"}', f.HTTP_FIXTURE)
        self.assertIn("127.0.0.1", f.HTTP_FIXTURE)
        self.assertNotIn("koreainvestment", f.HTTP_FIXTURE)


class TestMiniPCTimerMappingR1(unittest.TestCase):
    """F5B1 live diagnostic replay and fail-closed timer admission (offline)."""

    # Independent expectation from 2026-12-18 MiniPC output and ops/systemd.
    PAIRS = (
        ("foliosentry-collect@KR.service", "foliosentry-collect-kr.timer"),
        ("foliosentry-collect@US.service", "foliosentry-collect-us.timer"),
        ("foliosentry-backup.service", "foliosentry-backup.timer"),
    )
    STAMPS = ("Sat 2026-12-19 07:00:00 KST", "Fri 2026-12-18 21:00:00 KST",
              "Sat 2026-12-19 03:30:00 KST")

    def setUp(self):
        self.facts = {}
        self.dates = {}
        self.jobs = ["", ""]
        self.call_args = []
        self.clock = 1000.0
        self.monotonic = 0.0
        for (service, timer), stamp in zip(self.PAIRS, self.STAMPS):
            self.facts[service] = {"Id": service, "LoadState": "loaded",
                                   "ActiveState": "inactive", "SubState": "dead"}
            self.facts[timer] = {"Id": timer, "LoadState": "loaded",
                                 "ActiveState": "active", "SubState": "waiting",
                                 "Unit": service, "NextElapseUSecRealtime": stamp}
            self.dates[stamp] = "1600"

    def fake_run(self, args, **kwargs):
        self.call_args.append((tuple(args), kwargs))
        if args[:3] == ["/usr/bin/systemctl", "--user", "list-jobs"]:
            self.assertIn("--full", args)
            self.assertIn("--no-pager", args)
            return Mock(stdout=self.jobs.pop(0))
        if args[:3] == ["/usr/bin/systemctl", "--user", "show"]:
            unit = args[-2]
            self.assertIn(unit, self.facts, "wrong timer/service name queried")
            fields = args[-1].removeprefix("--property=").split(",")
            self.assertEqual(set(fields), set(f.TIMER_PROPERTIES if unit.endswith(".timer")
                                              else f.UNIT_STATE_PROPERTIES))
            observed = self.facts[unit]
            if isinstance(observed, Exception):
                raise observed
            if isinstance(observed, str):
                return Mock(stdout=observed)
            # systemctl may report properties in any order.
            return Mock(stdout="\n".join(k + "=" + observed[k] for k in reversed(fields)
                                        if k in observed))
        if args[:2] == ["/usr/bin/date", "--date"]:
            value = self.dates[args[2]]
            if isinstance(value, Exception):
                raise value
            return Mock(stdout=value)
        self.fail("unexpected mutating or external command: " + repr(args))

    def quiet(self):
        with patch.object(f, "run", side_effect=self.fake_run), \
             patch.object(f.time, "time", side_effect=self.clock if isinstance(self.clock, list) else None,
                          return_value=None if isinstance(self.clock, list) else self.clock), \
             patch.object(f.time, "monotonic",
                          side_effect=self.monotonic if isinstance(self.monotonic, list) else None,
                          return_value=None if isinstance(self.monotonic, list) else self.monotonic):
            f.quiet()

    def assert_hold(self, reason):
        with self.assertRaisesRegex(f.Hold, reason):
            self.quiet()

    def test_mapping_matches_all_installed_unit_definitions(self):
        self.assertEqual(f.OPERATING_SCHEDULE, self.PAIRS)
        self.assertEqual(f.MIN_TIMER_MARGIN_SECONDS, 600)
        root = Path(__file__).resolve().parents[2]
        for service, timer in self.PAIRS:
            path = root / "ops" / "systemd" / timer
            targets = [line.split("=", 1)[1] for line in path.read_text().splitlines()
                       if line.startswith("Unit=")]
            self.assertEqual(targets, [service])

    def test_registered_names_and_exact_600_second_margin_pass(self):
        self.quiet()
        unit_queries = [args[-2] for args, _ in self.call_args
                        if args[:3] == ("/usr/bin/systemctl", "--user", "show")]
        self.assertEqual(unit_queries, [unit for pair in self.PAIRS for unit in pair])
        self.assertEqual(len([args for args, _ in self.call_args
                              if args[:3] == ("/usr/bin/systemctl", "--user", "list-jobs")]), 2)
        self.assertTrue(all(kwargs.get("timeout") == 3
                            for args, kwargs in self.call_args if args[0].endswith("systemctl")))

    def test_all_three_real_pending_timers_block(self):
        for _, timer in self.PAIRS:
            with self.subTest(timer=timer):
                self.jobs = [f"21 {timer} start waiting", ""]
                self.assert_hold("OPERATING_JOB_PENDING unit=" + timer)

    def test_service_and_legacy_timer_jobs_still_block(self):
        for unit in ("foliosentry-collect@KR.service", "foliosentry-collect@US.timer",
                     "foliosentry-backup.service"):
            with self.subTest(unit=unit):
                self.jobs = [f"21 {unit} start waiting", ""]
                self.assert_hold("OPERATING_JOB_PENDING unit=" + unit)

    def test_new_job_during_observation_blocks(self):
        self.jobs = ["", "21 foliosentry-collect-us.timer start waiting"]
        self.assert_hold("OPERATING_JOB_PENDING unit=foliosentry-collect-us.timer")

    def test_unrelated_full_job_and_empty_summary_pass(self):
        self.jobs = ["21 unrelated.timer start waiting", "No jobs running."]
        self.quiet()

    def test_unknown_or_truncated_job_observation_holds(self):
        self.jobs = ["21 unrelated... start", ""]
        self.assert_hold("OPERATING_JOBS_UNKNOWN")

    def test_real_timer_not_found_reports_specific_state(self):
        timer = self.PAIRS[0][1]
        self.facts[timer] = {"Id": timer, "LoadState": "not-found",
                             "ActiveState": "inactive", "SubState": "dead"}
        self.assert_hold("OPERATING_TIMER_UNKNOWN unit=" + timer +
                         " property=LoadState expected=loaded observed=not-found")

    def test_inactive_or_nonwaiting_timer_blocks(self):
        timer = self.PAIRS[1][1]
        original = dict(self.facts[timer])
        for field, value in (("ActiveState", "inactive"), ("SubState", "elapsed")):
            with self.subTest(field=field):
                self.jobs = ["", ""]
                self.facts[timer] = dict(original, **{field: value})
                self.assert_hold("OPERATING_TIMER_UNKNOWN unit=" + timer + " property=" + field)

    def test_wrong_timer_target_blocks_before_its_date_query(self):
        service, timer = self.PAIRS[0]
        self.facts[timer]["Unit"] = self.PAIRS[1][0]
        self.assert_hold("OPERATING_TIMER_TARGET_MISMATCH unit=" + timer +
                         " property=Unit expected=" + service)
        self.assertFalse(any(args[0] == "/usr/bin/date" for args, _ in self.call_args))

    def test_missing_empty_and_multiple_targets_hold_without_raw_content(self):
        service, timer = self.PAIRS[0]
        original = dict(self.facts[timer])
        for value, expected in ((None, "MISSING"), ("", "EMPTY"),
                                (service + " unknown.service", "UNRECOGNIZED")):
            with self.subTest(value=value):
                self.jobs = ["", ""]
                self.facts[timer] = dict(original)
                if value is None:
                    self.facts[timer].pop("Unit")
                else:
                    self.facts[timer]["Unit"] = value
                self.assert_hold("OPERATING_TIMER_TARGET_MISMATCH.*observed=" + expected)

    def test_wrong_canonical_id_holds(self):
        _, timer = self.PAIRS[0]
        self.facts[timer]["Id"] = "other.timer"
        self.assert_hold("OPERATING_UNIT_IDENTITY_MISMATCH unit=" + timer + " property=Id")

    def test_missing_state_and_duplicate_property_hold(self):
        service, _ = self.PAIRS[0]
        del self.facts[service]["SubState"]
        self.assert_hold("OPERATING_SERVICE_BUSY_OR_UNKNOWN.*property=SubState.*observed=MISSING")
        self.jobs = ["", ""]
        self.facts[service] = "Id=" + service + "\nLoadState=loaded\nLoadState=not-found\n"
        self.assert_hold("OPERATING_UNIT_PROPERTIES_UNKNOWN unit=" + service)

    def test_systemctl_failure_has_unit_and_reason(self):
        _, timer = self.PAIRS[0]
        self.facts[timer] = f.Hold("COMMAND_UNAVAILABLE_OR_TIMEOUT")
        self.assert_hold("OPERATING_UNIT_QUERY_FAILED unit=" + timer +
                         " reason=COMMAND_UNAVAILABLE_OR_TIMEOUT")

    def test_unknown_timer_time_and_date_failure_hold(self):
        _, timer = self.PAIRS[0]
        original = dict(self.facts[timer])
        for stamp in (None, "", "n/a", "tomorrow", "bad date with secret"):
            with self.subTest(stamp=stamp):
                self.jobs = ["", ""]
                self.facts[timer] = dict(original)
                if stamp is None:
                    self.facts[timer].pop("NextElapseUSecRealtime")
                else:
                    self.facts[timer]["NextElapseUSecRealtime"] = stamp
                self.assert_hold("OPERATING_NEXT_TIMER_UNKNOWN unit=" + timer)
        self.facts[timer] = original
        self.jobs = ["", ""]
        self.dates[self.STAMPS[0]] = f.Hold("COMMAND_FAILED")
        self.assert_hold("OPERATING_NEXT_TIMER_UNKNOWN unit=" + timer + " reason=COMMAND_FAILED")

    def test_epoch_invalid_and_599_seconds_block(self):
        _, timer = self.PAIRS[0]
        self.dates[self.STAMPS[0]] = "not-epoch"
        self.assert_hold("OPERATING_NEXT_TIMER_UNKNOWN unit=" + timer + " reason=INVALID_EPOCH")
        self.jobs = ["", ""]
        self.dates[self.STAMPS[0]] = "1599"
        self.assert_hold("OPERATING_TIMER_IMMINENT unit=" + timer +
                         " minimum_seconds=600 observed_seconds=599")

    def test_final_600_second_recheck_blocks_elapsed_observation_time(self):
        self.clock = [1000.0, 1000.0, 1000.0, 1001.0]
        self.assert_hold("OPERATING_TIMER_IMMINENT unit=foliosentry-collect-kr.timer"
                         " minimum_seconds=600 observed_seconds=599")

    def test_readonly_entrypoint_retains_specific_hold_diagnostic(self):
        detail = ("OPERATING_TIMER_TARGET_MISMATCH unit=foliosentry-collect-kr.timer "
                  "property=Unit expected=foliosentry-collect@KR.service observed=other.service")
        with patch.object(f, "preflight", side_effect=f.Hold(detail)), \
             patch.object(f, "execute") as execute, contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(f.main(["--candidate-sha", "f"*40]), 1)
            self.assertIn("F5B_HOLD=" + detail, out.getvalue())
            self.assertIn("PRODUCTION_ADMISSION=HOLD", out.getvalue())
            self.assertNotIn("READONLY_PREFLIGHT_PASS", out.getvalue())
            execute.assert_not_called()

    def test_observation_deadline_is_still_12_seconds(self):
        self.monotonic = [0.0, 12.0]
        self.assert_hold("OPERATING_OBSERVATION_TIMEOUT unit=foliosentry-collect@KR.service")


if __name__ == "__main__":
    unittest.main(verbosity=2)
