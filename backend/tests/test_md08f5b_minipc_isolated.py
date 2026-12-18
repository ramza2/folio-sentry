"""Offline guard and command-contract tests; no Docker or host service access."""
import contextlib
import io
import itertools
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import md08f5b_minipc_isolated as f
import md08f5b_approval_contract as approval
from md08f4c2_recovery_contract import abandonment_record, never_started, ordered_intents

RID = "a" * 24
CID = "b" * 64
PG = "sha256:" + "c" * 64
BEFORE = {"db": ("d" * 64, PG, "true|old|0"),
          "backend": ("e" * 64, f.BACKEND_IMAGE, "true|old|0")}
CREATED = {"Status": "created", "Running": False, "StartedAt": "0001-01-01T00:00:00Z"}


def seed_execution(test, state):
    journal = state / "f5b-d_il51tm"
    journal.mkdir(mode=0o700)
    plan = journal / "postgres-planned.json"
    plan.write_bytes(b"{}")
    plan.chmod(0o600)
    pin = patch.object(f, "HISTORY_SHA256", f.digest(plan))
    pin.start()
    test.addCleanup(pin.stop)
    approval.write_issued_approval(state, approval.build_approval(
        approval_id="1"*32, candidate_sha="a"*40,
        reviewed_evidence_digest=approval.inspect_state_layout(state)[1],
        expires_at_utc=(datetime.now(timezone.utc)+timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ")))


def new_runs(state):
    return [p for p in state.glob("f5b-*") if p.name != "f5b-d_il51tm"]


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

    def postgres_inspect_data(self):
        self.fx.specs["postgres"] = spec = self.fx.spec("postgres")
        owner = "|".join((CID, "/" + spec["name"], PG, RID, "postgres"))
        host = {"NetworkMode": "none", "IpcMode": "private", "RestartPolicy": {"Name": "no"},
                "Tmpfs": spec["tmpfs"], "Memory": 384*1024**2, "NanoCpus": 500_000_000,
                "PidsLimit": 64, "SecurityOpt": ["no-new-privileges"]}
        item = {"Id": CID, "Name": "/"+spec["name"], "Image": PG, "State": CREATED,
                "Config": {"Labels": {f.RUN_LABEL: RID, f.ROLE_LABEL: "postgres", "traefik.enable": "false"}},
                "HostConfig": host, "Mounts": [], "NetworkSettings": {"Networks":{"none":{}}}}
        host["LogConfig"] = {"Type": "local", "Config": {
            "max-size": "1m", "max-file": "1", "compress": "false"}}
        return owner, item

    def test_inspect_rejects_bind_mount_or_bridge(self):
        owner, item = self.postgres_inspect_data()
        host = item["HostConfig"]
        with patch.object(f, "one_inspect", side_effect=[owner, json.dumps(item)]):
            self.assertEqual(self.fx.inspect(CID, "postgres")["Id"], CID)
        for change in ({"Binds": ["/home/ramza:/host"]}, {"NetworkMode": "bridge"},
                       {"Privileged": True}, {"PortBindings": {"5432/tcp": [{}]}}):
            bad = dict(item, HostConfig=dict(host, **change))
            with patch.object(f, "one_inspect", side_effect=[owner, json.dumps(bad)]):
                with self.assertRaisesRegex(f.Hold, "FIXTURE_IDENTITY_OR_POLICY"):
                    self.fx.inspect(CID, "postgres")

    def test_all_roles_create_with_single_uncompressed_local_log(self):
        for role in ("postgres", "never-started", "synthetic-http"):
            with self.subTest(role=role), patch.object(f, "quiet"), \
                 patch.object(f, "docker", return_value=CID) as docker, \
                 patch.object(self.fx, "inventory", return_value=[CID]), \
                 patch.object(self.fx, "inspect", return_value={"State": CREATED}) as inspect:
                self.fx.create(role)
                inspect.assert_called_once_with(CID, role)
                cmd = docker.call_args.args
                self.assertEqual(cmd.count("--log-driver"), 1)
                self.assertEqual(cmd[cmd.index("--log-driver")+1], "local")
                self.assertCountEqual([cmd[i+1] for i, flag in enumerate(cmd) if flag == "--log-opt"],
                                      ["max-size=1m", "max-file=1", "compress=false"])

    def test_incompatible_options_block_preflight_and_create(self):
        opts = f.LOG_OPTIONS
        for bad in (opts[:2], opts[:2]+(("compress", "true"),), opts+(opts[-1],),
                    (("max-size", "2m"),)+opts[1:], (opts[0], ("max-file", "2"), opts[2])):
            with self.subTest(options=bad), patch.object(f, "LOG_OPTIONS", bad), \
                 patch.object(f, "docker") as docker, patch.object(f, "quiet"):
                with self.assertRaisesRegex(f.Hold, "DOCKER_LOG_POLICY_INVALID"):
                    f.docker_compatibility()
                with self.assertRaisesRegex(f.Hold, "DOCKER_LOG_POLICY_INVALID"):
                    self.fx.create("postgres")
                docker.assert_not_called()
                self.assertFalse((self.root / "postgres-planned.json").exists())

    def test_wrong_driver_blocks_before_approval_consumption(self):
        with patch.object(f, "LOG_DRIVER", "json-file"), patch.object(f, "check_host"), \
             patch.object(f, "check_candidate"), patch.object(f, "operating_snapshot", return_value=BEFORE), \
             patch.object(f, "container_ids", return_value=[]), patch.object(f, "check_fixture_images"), \
             patch.object(f, "STATE", self.root/"absent"), patch.object(f, "resources"), \
             patch.object(f, "consume_prior_evidence_approval") as consume, patch.object(f, "docker") as docker:
            with self.assertRaisesRegex(f.Hold, "DOCKER_LOG_POLICY_INVALID"):
                f.execute(self.root, "a"*40, "1"*32)
            consume.assert_not_called()
            docker.assert_not_called()

    def test_log_config_drift_blocks_start(self):
        owner, item = self.postgres_inspect_data()
        config = item["HostConfig"].pop("LogConfig")
        options = config["Config"]
        for bad in (None, {}, dict(config, Type="json-file"), dict(config, Config={}),
                    dict(config, Config=dict(options, compress="true")),
                    dict(config, Config=dict(options, compress=False)),
                    dict(config, Config=dict(options, **{"max-size": "2m"})),
                    dict(config, Config=dict(options, **{"max-file": "2"})),
                    dict(config, Config=dict(options, env="SECRET"))):
            if bad is not None:
                item["HostConfig"]["LogConfig"] = bad
            with self.subTest(bad=bad), patch.object(f, "quiet"), patch.object(f, "docker") as docker, \
                 patch.object(f, "one_inspect", side_effect=[owner, json.dumps(item)]):
                with self.assertRaisesRegex(f.Hold, "FIXTURE_LOG_CONFIG_MISMATCH") as caught:
                    self.fx.start(CID, "postgres")
                self.assertEqual(f.command_detail(caught.exception), {"code": "FIXTURE_LOG_CONFIG_MISMATCH"})
                docker.assert_not_called()

    def test_bad_readback_after_create_still_allows_exact_cleanup(self):
        owner, item = self.postgres_inspect_data()
        self.fx.specs.clear()
        item["HostConfig"]["LogConfig"]["Config"].pop("compress")
        pair = [owner, json.dumps(item)]
        with patch.object(f, "quiet"), patch.object(f, "docker", return_value=CID) as docker, \
             patch.object(self.fx, "inventory", side_effect=[[CID], [CID], []]), \
             patch.object(f, "one_inspect", side_effect=pair+["postgres"]+pair+pair):
            with self.assertRaisesRegex(f.Hold, "FIXTURE_LOG_CONFIG_MISMATCH"):
                self.fx.create("postgres")
            self.fx.cleanup()
            self.assertEqual([call.args[0] for call in docker.call_args_list], ["create", "rm"])
            self.assertEqual(docker.call_args.args, ("rm", "-f", CID))

    def test_cleanup_log_mismatch_does_not_bypass_second_owner_check(self):
        owner, item = self.postgres_inspect_data()
        item["HostConfig"].pop("LogConfig")
        with patch.object(f, "docker") as docker, patch.object(self.fx, "inventory", return_value=[CID]), \
             patch.object(f, "one_inspect", side_effect=["postgres", owner, json.dumps(item), "wrong"]):
            with self.assertRaisesRegex(f.Hold, "FIXTURE_OWNER_MISMATCH"):
                self.fx.cleanup()
            docker.assert_not_called()

    def test_log_error_category_precedence_and_redaction(self):
        prefix = "Error: failed to create task: failed to initialize logging driver: "
        for suffix, expected in (("compression cannot be enabled when max file count is 1",
                                  "LOG_COMPRESSION_CONFLICT"),
                                 ("invalid argument", "LOG_DRIVER_INIT_FAILED")):
            with patch.object(f.subprocess, "run", return_value=Mock(
                    returncode=1, stderr=prefix+suffix+" SECRET", stdout="")):
                with self.assertRaises(f.CommandFailure) as caught:
                    f.docker("start", CID)
            self.assertEqual(f.command_detail(caught.exception), {
                "code": "COMMAND_FAILED", "operation": "DOCKER_START",
                "returncode": 1, "error_category": expected})
        self.assertEqual(f.error_category("logger truncated output"), "UNCLASSIFIED_STDERR")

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
        seed_execution(self, state)
        real_fd = os.open(state, os.O_RDONLY | os.O_DIRECTORY)
        fake = Mock()
        fake.journal.phase.side_effect = lambda *args, **kwargs: contextlib.nullcontext()
        fake.exercise.side_effect = f.Hold("EXERCISE_FAILED")
        with patch.object(f, "STATE", state), patch.object(f, "state_lock", return_value=real_fd), \
             patch.object(f, "preflight", return_value=BEFORE), patch.object(f, "Fixtures", return_value=fake), \
             patch.object(f, "container_ids", return_value=[]), patch.object(f, "operating_snapshot", return_value=BEFORE), \
             patch.object(f, "quiet"), contextlib.redirect_stdout(io.StringIO()) as out:
            with self.assertRaisesRegex(f.Hold, "EXERCISE_FAILED"):
                f.execute(self.root, "a"*40, "1"*32)
            fake.cleanup.assert_called_once()
            self.assertIn("PRIVATE_FAILURE_EVIDENCE_RETAINED", out.getvalue())
            self.assertEqual(len(new_runs(state)), 1)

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

class TestF5B2R2Diagnostics(unittest.TestCase):
    """Replay only fake command failures. No subprocess, real Docker or SQL."""
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.fx = f.Fixtures(self.root, RID, BEFORE)
        self.docker_prefix = ["/usr/bin/docker", "--host", "unix:///var/run/docker.sock"]

    def records(self):
        return [json.loads(p.read_text()) for p in sorted(self.root.glob("diagnostic-*.json"))]

    def test_checked_failure_metadata_has_no_raw_payload(self):
        marker = "SECRET_KIS_TOKEN_SQL_PATH"
        args = self.docker_prefix + ["create", "--env", marker]
        result = subprocess.CompletedProcess(args, 125, marker, "unknown flag: " + marker)
        with patch.object(f.subprocess, "run", return_value=result) as run:
            with self.assertRaises(f.CommandFailure) as ctx:
                f.run(args)
        self.assertEqual(ctx.exception.evidence(), {"code": "COMMAND_FAILED",
                         "operation": "DOCKER_CREATE", "returncode": 125,
                         "error_category": "UNSUPPORTED_FLAG"})
        self.assertNotIn(marker, str(ctx.exception))
        self.assertNotIn(marker, json.dumps(ctx.exception.evidence()))
        run.assert_called_once()

    def test_distinguishes_docker_operations(self):
        for args, expected in [
            (["create", "--help"], "DOCKER_CREATE_HELP"),
            (["create", "--pull=never"], "DOCKER_CREATE"),
            (["start", CID], "DOCKER_START"),
            (["container", "inspect", CID], "DOCKER_CONTAINER_INSPECT"),
            (["exec", "--user", "postgres", CID, "psql", "-c", "secret"], "DOCKER_EXEC_PSQL"),
            (["exec", "--user", "postgres", CID, "pg_isready"], "DOCKER_EXEC_PG_ISREADY"),
            (["exec", "--user", "postgres", CID, "cat", "/proc/1/comm"], "DOCKER_EXEC_PID1"),
            (["rm", "-f", CID], "DOCKER_RM"),
            (["unknown", "secret"], "DOCKER_UNKNOWN"),
        ]:
            with self.subTest(args=args[:1]):
                self.assertEqual(f.command_operation(self.docker_prefix + args), expected)

    def test_timeout_does_not_leak_command_or_stderr(self):
        args = self.docker_prefix + ["start", CID]
        err = subprocess.TimeoutExpired(args, 12, output="SECRET", stderr="SECRET")
        with patch.object(f.subprocess, "run", side_effect=err):
            with self.assertRaises(f.CommandFailure) as ctx:
                f.run(args)
        self.assertEqual(ctx.exception.evidence(), {"code": "COMMAND_UNAVAILABLE_OR_TIMEOUT",
                         "operation": "DOCKER_START", "returncode": None, "error_category": "TIMEOUT"})
        self.assertNotIn("SECRET", str(ctx.exception))

    def test_os_error_redacted(self):
        with patch.object(f.subprocess, "run", side_effect=OSError("SECRET")):
            with self.assertRaises(f.CommandFailure) as ctx:
                f.run(self.docker_prefix + ["info"])
        self.assertEqual(ctx.exception.category, "OS_ERROR")
        self.assertNotIn("SECRET", repr(ctx.exception))

    def test_nonzero_readiness_is_not_checked_failure(self):
        args = self.docker_prefix + ["exec", "--user", "postgres", CID, "pg_isready"]
        with patch.object(f.subprocess, "run", return_value=subprocess.CompletedProcess(args, 2, "", "")):
            self.assertEqual(f.run(args, check=False).returncode, 2)

    def test_error_categories_never_echo_stderr(self):
        for stderr, expected in (
            ("OCI runtime error: arbitrary", "OCI_RUNTIME_ERROR"),
            ("invalid mount config: SECRET", "MOUNT_CONFIG_INVALID"),
            ("password authentication failed for SECRET", "PG_AUTH_REJECTED"),
            ("permission denied: SECRET", "PERMISSION_DENIED"),
            ("SECRET unknown output", "UNCLASSIFIED_STDERR"),
            ("", "NO_STDERR"),
        ):
            self.assertEqual(f.error_category(stderr), expected)

    def test_stage_begin_and_pass_are_write_once_private(self):
        with self.fx.journal.phase("PG_CREATE"):
            records = self.records()
            self.assertEqual([(r["stage"], r["status"]) for r in records], [("PG_CREATE", "BEGIN")])
        self.assertEqual([r["status"] for r in self.records()], ["BEGIN", "PASS"])
        for p in self.root.glob("diagnostic-*.json"):
            self.assertEqual(p.stat().st_mode & 0o777, 0o600)
        self.assertEqual([r["sequence"] for r in self.records()], [1, 2])

    def test_pg_create_failure_is_exactly_journaled_once(self):
        failure = f.CommandFailure("COMMAND_FAILED", "DOCKER_CREATE", 125, "MOUNT_CONFIG_INVALID")
        with patch.object(self.fx, "create", side_effect=failure) as create, \
             patch.object(self.fx, "start") as start, contextlib.redirect_stdout(io.StringIO()) as out:
            with self.assertRaises(f.CommandFailure):
                self.fx.exercise()
        create.assert_called_once_with("postgres")
        start.assert_not_called()
        self.assertEqual([r["status"] for r in self.records()], ["BEGIN", "HOLD"])
        self.assertEqual(self.records()[-1]["error"], failure.evidence())
        self.assertIn("F5B_STAGE_HOLD=PG_CREATE", out.getvalue())

    def test_pg_start_failure_distinct_from_create(self):
        failure = f.CommandFailure("COMMAND_FAILED", "DOCKER_START", 125, "OCI_RUNTIME_ERROR")
        with patch.object(self.fx, "create", return_value=CID), \
             patch.object(self.fx, "start", side_effect=failure), \
             patch.object(self.fx, "wait_db") as wait, contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(f.CommandFailure):
                self.fx.exercise()
        wait.assert_not_called()
        self.assertEqual([(r["stage"], r["status"]) for r in self.records()],
                         [("PG_CREATE","BEGIN"),("PG_CREATE","PASS"),("PG_START","BEGIN"),("PG_START","HOLD")])

    def test_pg_readiness_socket_identity_and_version_phases(self):
        with patch.object(self.fx, "inspect", return_value={"State":{"Running":True}}), \
             patch.object(f, "run", side_effect=[Mock(returncode=2), Mock(returncode=0)]) as probe, \
             patch.object(f.time, "sleep"), patch.object(f, "docker", return_value="postgres"), \
             patch.object(self.fx, "sql", side_effect=[f.PG_DB+"|"+f.PG_USER+"|true","170016"]):
            self.fx.wait_db(CID)
        self.assertEqual(probe.call_count, 2)
        self.assertEqual([r["stage"] for r in self.records() if r["status"]=="PASS"],
                         ["PG_READY_PROBE","PG_SOCKET_IDENTITY","PG_VERSION"])

    def test_pg_readiness_deadline_reports_last_probe(self):
        with patch.object(self.fx, "inspect", return_value={"State":{"Running":True}}), \
             patch.object(f, "run", return_value=Mock(returncode=2)), patch.object(f.time, "sleep"), \
             patch.object(f.time, "monotonic", side_effect=[0, 0, 46]), \
             contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(f.CommandFailure, "FIXTURE_DB_NOT_READY"):
                self.fx.wait_db(CID)
        self.assertEqual(self.records()[-1]["error"], {"code":"FIXTURE_DB_NOT_READY",
                         "operation":"DOCKER_EXEC_PG_ISREADY","returncode":2,
                         "error_category":"READINESS_DEADLINE"})

    def test_readiness_exec_failure_not_retried(self):
        for rc in (3, 125, 126, 127):
            with self.subTest(rc=rc), patch.object(self.fx, "inspect", return_value={"State":{"Running":True}}), \
                 patch.object(f, "run", return_value=Mock(returncode=rc,stderr="permission denied SECRET")) as run, \
                 patch.object(f.time, "sleep") as sleep, contextlib.redirect_stdout(io.StringIO()) as out:
                with self.assertRaisesRegex(f.CommandFailure, "COMMAND_FAILED"):
                    self.fx.wait_db(CID)
                run.assert_called_once()
                sleep.assert_not_called()
                self.assertEqual(self.records()[-1]["error"]["returncode"],rc)
                self.assertNotIn("SECRET",out.getvalue())

    def test_execute_retains_failed_stage_and_cleanup_receipts(self):
        state=self.root/"state"
        state.mkdir(mode=0o700)
        seed_execution(self, state)
        fd=os.open(state,os.O_RDONLY|os.O_DIRECTORY)
        failure=f.CommandFailure("COMMAND_FAILED","DOCKER_CREATE",125,"MOUNT_CONFIG_INVALID")
        with patch.object(f,"STATE",state),patch.object(f,"state_lock",return_value=fd), \
             patch.object(f,"preflight",return_value=BEFORE),patch.object(f,"container_ids",return_value=[]), \
             patch.object(f,"operating_snapshot",return_value=BEFORE),patch.object(f,"quiet"), \
             patch.object(f.Fixtures,"create",side_effect=failure) as create, \
             patch.object(f.Fixtures,"cleanup") as cleanup,contextlib.redirect_stdout(io.StringIO()) as out:
            with self.assertRaises(f.CommandFailure):
                f.execute(self.root,"a"*40,"1"*32)
        create.assert_called_once_with("postgres")
        cleanup.assert_called_once()
        root=new_runs(state)[0]
        records=[json.loads(x.read_text()) for x in sorted(root.glob("diagnostic-*.json"))]
        self.assertEqual([(r["stage"],r["status"]) for r in records],
                         [("PG_CREATE","BEGIN"),("PG_CREATE","HOLD"),("CLEANUP_FIXTURES","BEGIN"),
                          ("CLEANUP_FIXTURES","PASS"),("FINAL_GUARDS","BEGIN"),("FINAL_GUARDS","PASS")])
        self.assertIn("F5B_PRIVATE_FAILURE_EVIDENCE_RETAINED=YES",out.getvalue())

    def test_execute_cleanup_failure_preserves_both_stage_records(self):
        state=self.root/"state"
        state.mkdir(mode=0o700)
        seed_execution(self, state)
        fd=os.open(state,os.O_RDONLY|os.O_DIRECTORY)
        create_failure=f.CommandFailure("COMMAND_FAILED","DOCKER_CREATE",125,"MOUNT_CONFIG_INVALID")
        cleanup_failure=f.CommandFailure("COMMAND_FAILED","DOCKER_RM",1,"PERMISSION_DENIED")
        with patch.object(f,"STATE",state),patch.object(f,"state_lock",return_value=fd), \
             patch.object(f,"preflight",return_value=BEFORE), \
             patch.object(f,"container_ids",return_value=[]), \
             patch.object(f.Fixtures,"create",side_effect=create_failure), \
             patch.object(f.Fixtures,"cleanup",side_effect=cleanup_failure) as cleanup, \
             contextlib.redirect_stdout(io.StringIO()) as out:
            with self.assertRaises(f.CommandFailure):
                f.execute(self.root,"a"*40,"1"*32)
        cleanup.assert_called_once()
        root=new_runs(state)[0]
        records=[json.loads(x.read_text()) for x in sorted(root.glob("diagnostic-*.json"))]
        self.assertEqual([r["error"] for r in records if r["status"]=="HOLD"],
                         [create_failure.evidence(),cleanup_failure.evidence()])
        self.assertNotIn("F5B_TEMP_RESOURCES_REMOVED=YES",out.getvalue())

    def test_execute_success_with_broken_cleanup_journal_is_hold(self):
        state=self.root/"state"
        state.mkdir(mode=0o700)
        seed_execution(self, state)
        fd=os.open(state,os.O_RDONLY|os.O_DIRECTORY)
        with patch.object(f,"STATE",state),patch.object(f,"state_lock",return_value=fd), \
             patch.object(f,"preflight",return_value=BEFORE),patch.object(f,"container_ids",return_value=[]), \
             patch.object(f,"operating_snapshot",return_value=BEFORE),patch.object(f,"quiet"), \
             patch.object(f.Fixtures,"exercise"),patch.object(f.Fixtures,"cleanup") as cleanup, \
             patch.object(f.DiagnosticJournal,"record",side_effect=OSError("private")), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            with self.assertRaisesRegex(f.Hold,"DIAGNOSTIC_JOURNAL_INCOMPLETE"):
                f.execute(self.root,"a"*40,"1"*32)
        cleanup.assert_called_once()
        self.assertEqual(len(new_runs(state)),1)
        self.assertIn("F5B_PRIVATE_FAILURE_EVIDENCE_RETAINED=YES",out.getvalue())
        self.assertNotIn("F5B_TEMP_RESOURCES_REMOVED=YES",out.getvalue())

    def test_pg_baseline_sql_failure_stops_before_pending(self):
        failure = f.CommandFailure("COMMAND_FAILED","DOCKER_EXEC_PSQL",1,"ERROR_REPORTED")
        with patch.object(self.fx, "create", return_value=CID), patch.object(self.fx, "start"), \
             patch.object(self.fx, "wait_db"), patch.object(f, "quiet"), \
             patch.object(self.fx,"sql",side_effect=failure) as sql, contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(f.CommandFailure):
                self.fx.exercise()
        sql.assert_called_once()
        self.assertFalse((self.root/"pending.json").exists())
        self.assertEqual(self.records()[-1]["stage"], "PG_BASELINE_SCHEMA")

    def test_unknown_exception_text_redacted(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            with self.assertRaises(ValueError):
                with self.fx.journal.phase("PG_CREATE"):
                    raise ValueError("SECRET")
        self.assertEqual(self.records()[-1]["error"], {"code":"UNEXPECTED_OR_INTERRUPTED"})
        self.assertNotIn("SECRET", out.getvalue())

    def test_unknown_contract_hold_redacted(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            with self.assertRaises(f.Hold):
                with self.fx.journal.phase("PG_CREATE"):
                    raise f.Hold("SECRET")
        self.assertEqual(self.records()[-1]["error"], {"code":"CONTRACT_HOLD"})
        self.assertNotIn("SECRET", out.getvalue())

    def test_existing_diagnostic_file_refuses_overwrite_and_mutation(self):
        p = self.root/"diagnostic-0001.json"
        p.write_text("prior evidence")
        called = Mock()
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(f.Hold,"DIAGNOSTIC_JOURNAL_WRITE_FAILED"):
                with self.fx.journal.phase("PG_CREATE"):
                    called()
        called.assert_not_called()
        self.assertEqual(p.read_text(),"prior evidence")
        self.assertTrue(self.fx.journal.broken)

    def test_cleanup_still_runs_when_journal_write_fails(self):
        called = Mock()
        with patch.object(self.fx.journal,"record",side_effect=OSError("secret")), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            with self.fx.journal.phase("CLEANUP_FIXTURES",cleanup=True):
                called()
        called.assert_called_once()
        self.assertTrue(self.fx.journal.broken)
        self.assertNotIn("secret",out.getvalue())

    def test_failure_record_write_failure_preserves_original_exception(self):
        failure = f.CommandFailure("COMMAND_FAILED","DOCKER_START",125,"OCI_RUNTIME_ERROR")
        with patch.object(self.fx.journal,"record",side_effect=[None,OSError("secret")]), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            with self.assertRaises(f.CommandFailure) as ctx:
                with self.fx.journal.phase("PG_START"):
                    raise failure
        self.assertIs(ctx.exception,failure)
        self.assertTrue(self.fx.journal.broken)
        self.assertIn("DOCKER_START",out.getvalue())
        self.assertNotIn("secret",out.getvalue())

    def test_root_identity_replacement_blocks_record(self):
        prior = self.root.with_name(self.root.name+"-prior")
        self.root.rename(prior)
        self.root.mkdir(mode=0o700)
        try:
            with contextlib.redirect_stdout(io.StringIO()):
                with self.assertRaisesRegex(f.Hold,"DIAGNOSTIC_JOURNAL_WRITE_FAILED"):
                    with self.fx.journal.phase("PG_CREATE"):
                        self.fail("operation must not run")
            self.assertEqual(list(self.root.iterdir()),[])
        finally:
            self.root.rmdir()
            prior.rename(self.root)

    def test_journal_limit_holds(self):
        self.fx.journal.sequence = f.MAX_DIAGNOSTIC_RECORDS
        with contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaises(f.Hold):
                with self.fx.journal.phase("PG_CREATE"):
                    self.fail("journal cap must block operation")

    def test_primary_and_cleanup_failure_both_recorded(self):
        a = f.CommandFailure("COMMAND_FAILED","DOCKER_CREATE",125,"UNSUPPORTED_FLAG")
        b = f.CommandFailure("COMMAND_FAILED","DOCKER_RM",1,"PERMISSION_DENIED")
        with contextlib.redirect_stdout(io.StringIO()):
            try:
                with self.fx.journal.phase("PG_CREATE"):
                    raise a
            except f.Hold:
                with self.assertRaises(f.CommandFailure):
                    with self.fx.journal.phase("CLEANUP_FIXTURES",cleanup=True):
                        raise b
        self.assertEqual([r["error"] for r in self.records() if r["status"]=="HOLD"],
                         [a.evidence(), b.evidence()])


class TestF5B2R2Compatibility(unittest.TestCase):
    def replies(self, *, version="1.53|1.53|1.44", missing=None,
                limits="linux|true|true|true|true|true", logs='["json-file","local"]',
                network="none|null|local"):
        flags = sorted(f.CREATE_FLAGS - ({missing} if missing else set()))
        help_text = "\n".join(("  -m, " if x=="--memory" else "      ")+x+" value" for x in flags)
        return [version, help_text, limits, logs, network]

    def probe(self, **kwargs):
        with patch.object(f,"docker",side_effect=self.replies(**kwargs)) as docker, \
             contextlib.redirect_stdout(io.StringIO()) as out:
            f.docker_compatibility()
        return docker,out.getvalue()

    def test_probe_readonly_verbs_and_timeout(self):
        docker,out=self.probe()
        self.assertEqual([call.args[:2] for call in docker.call_args_list],
                         [("version","--format"),("create","--help"),("info","--format"),
                          ("info","--format"),("network","inspect")])
        self.assertTrue(all(call.kwargs=={"timeout":5} for call in docker.call_args_list))
        self.assertIn("F5B_DOCKER_COMPATIBILITY_CHECKS=PASS",out)

    def test_bad_api_or_platform_held(self):
        for version in ("1.40|1.50|1.20","1.43|1.53|1.44","bad|1.53|1.44","1.53|1.53"):
            with self.subTest(version=version),self.assertRaises(f.Hold):
                self.probe(version=version)
        with self.assertRaisesRegex(f.Hold,"DOCKER_API_INCOMPATIBLE"):
            self.probe(limits="windows|true|true|true|true|true")

    def test_required_flags_fail_closed_without_raw_help(self):
        for flag in f.CREATE_FLAGS:
            with self.subTest(flag=flag),self.assertRaisesRegex(f.Hold,"DOCKER_CREATE_FLAGS_UNSUPPORTED"):
                self.probe(missing=flag)

    def test_resource_flags_fail_closed(self):
        for i in range(5):
            values=["true"]*5
            values[i]="false"
            with self.subTest(i=i),self.assertRaisesRegex(f.Hold,"DOCKER_RESOURCE_CAPABILITIES_UNSUPPORTED"):
                self.probe(limits="linux|"+"|".join(values))

    def test_log_driver_missing_or_malformed(self):
        for raw in ('["json-file"]','null','{"local":true}','SECRET'):
            with self.subTest(raw=raw),self.assertRaisesRegex(f.Hold,"DOCKER_LOG_DRIVER_UNSUPPORTED"):
                self.probe(logs=raw)

    def test_network_none_must_be_local_null_driver(self):
        for raw in ("none|bridge|local","none|null|swarm","other|null|local"):
            with self.subTest(raw=raw),self.assertRaisesRegex(f.Hold,"DOCKER_NONE_NETWORK_UNSUPPORTED"):
                self.probe(network=raw)

    def test_compatibility_cli_mode_not_execution_or_full_preflight(self):
        with patch.object(f,"compatibility_only") as compat, patch.object(f,"preflight") as pre, \
             patch.object(f,"execute") as execute,contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(f.main(["--candidate-sha","a"*40,"--docker-compatibility-only"]),0)
        compat.assert_called_once()
        pre.assert_not_called();execute.assert_not_called()
        self.assertIn("DOCKER_COMPATIBILITY_READONLY_PASS",out.getvalue())
        self.assertNotIn("MINIPC_ISOLATED_PASS",out.getvalue())

    def test_compatibility_and_execute_mutually_exclusive(self):
        with patch.object(f,"execute") as execute,contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit):
                f.main(["--candidate-sha","a"*40,"--docker-compatibility-only","--execute",f.CONFIRM])
        execute.assert_not_called()

    def test_retained_evidence_blocks_full_preflight_but_not_diagnostic(self):
        with tempfile.TemporaryDirectory() as path:
            state=Path(path)
            old=state/"old-failure.json";old.write_text("prior failure")
            with patch.object(f,"STATE",state),patch.object(f,"check_host"),patch.object(f,"check_candidate"), \
                 patch.object(f,"operating_snapshot",return_value=BEFORE),patch.object(f,"container_ids",return_value=[]), \
                 patch.object(f,"check_fixture_images"),patch.object(f,"docker_compatibility") as compat, \
                 patch.object(f,"state_lock") as lock:
                with self.assertRaisesRegex(f.Hold,"PRIOR_FAILURE_EVIDENCE_REQUIRES_REVIEW"):
                    f.preflight(state,"a"*40)
                compat.assert_not_called()
                f.compatibility_only(state,"a"*40)
                compat.assert_called_once()
                lock.assert_not_called()
            self.assertEqual(old.read_text(),"prior failure")
            self.assertEqual(list(state.iterdir()),[old])

    def test_compatibility_only_residual_stops_probe(self):
        with patch.object(f,"check_host"),patch.object(f,"check_candidate"), \
             patch.object(f,"operating_snapshot",return_value=BEFORE),patch.object(f,"container_ids",return_value=[CID]), \
             patch.object(f,"docker_compatibility") as compat:
            with self.assertRaisesRegex(f.Hold,"PRIOR_FIXTURE_REMAINS"):
                f.compatibility_only(Path("/candidate"),"a"*40)
        compat.assert_not_called()

    def test_compatibility_only_final_operating_drift_holds(self):
        with patch.object(f,"check_host"),patch.object(f,"check_candidate"), \
             patch.object(f,"operating_snapshot",side_effect=[BEFORE,{}]),patch.object(f,"container_ids",return_value=[]), \
             patch.object(f,"check_fixture_images"),patch.object(f,"docker_compatibility"):
            with self.assertRaisesRegex(f.Hold,"DOCKER_COMPATIBILITY_ONLY_BASELINE_DRIFT"):
                f.compatibility_only(Path("/candidate"),"a"*40)

    def test_full_preflight_checks_compatibility_before_quiet(self):
        order=[]
        with tempfile.TemporaryDirectory() as path:
            with patch.object(f,"STATE",Path(path)),patch.object(f,"check_host"),patch.object(f,"check_candidate"), \
                 patch.object(f,"operating_snapshot",return_value=BEFORE),patch.object(f,"container_ids",return_value=[]), \
                 patch.object(f,"check_fixture_images"),patch.object(f,"resources"), \
                 patch.object(f,"docker_compatibility",side_effect=lambda:order.append("compat")), \
                 patch.object(f,"quiet",side_effect=lambda:order.append("quiet")):
                self.assertEqual(f.preflight(Path(path),"a"*40),BEFORE)
        self.assertEqual(order,["compat","quiet"])

    def test_required_flags_match_actual_create_commands(self):
        with tempfile.TemporaryDirectory() as path:
            fx=f.Fixtures(Path(path),RID,BEFORE)
            with patch.object(f,"quiet"),patch.object(f,"docker",return_value=CID) as docker, \
                 patch.object(fx,"inventory",return_value=[CID]),patch.object(fx,"inspect",return_value={"State":CREATED}):
                fx.create("postgres"); fx.create("synthetic-http")
            flags={arg.split("=",1)[0] for call in docker.call_args_list for arg in call.args if arg.startswith("--")}
        self.assertEqual(flags,f.CREATE_FLAGS)


class TestF5B2R4Approval(unittest.TestCase):
    """Reviewed-evidence approval negatives. Temp files/mocks only; no Docker."""

    CANDIDATE = "a" * 40
    APPROVAL_ID = "1" * 32

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.state = Path(directory.name)
        os.chmod(self.state, 0o700)
        self.journal = self.state / "f5b-d_il51tm"
        self.journal.mkdir(mode=0o700)
        (self.journal / "postgres-planned.json").write_text(
            json.dumps({"plan": "prior-failure"}, sort_keys=True), encoding="utf-8")
        os.chmod(self.journal / "postgres-planned.json", 0o600)
        self.entries, self.digest = approval.inspect_state_layout(self.state)
        pin = patch.object(f, "HISTORY_SHA256", f.digest(self.journal / "postgres-planned.json"))
        pin.start()
        self.addCleanup(pin.stop)

    def _expiry(self, hours=1):
        return (datetime.now(timezone.utc) + timedelta(hours=hours)).strftime(
            "%Y-%m-%dT%H:%M:%SZ")

    def _issue(self, **overrides):
        payload = approval.build_approval(
            approval_id=self.APPROVAL_ID, candidate_sha=self.CANDIDATE,
            reviewed_evidence_digest=self.digest, expires_at_utc=self._expiry())
        payload.update(overrides)
        # Rebuild through helper when core identity fields change.
        if set(overrides) & {"approval_id", "candidate_sha",
                             "reviewed_evidence_digest", "expires_at_utc", "scope"}:
            payload = approval.build_approval(
                approval_id=payload["approval_id"],
                candidate_sha=payload["candidate_sha"],
                reviewed_evidence_digest=payload["reviewed_evidence_digest"],
                expires_at_utc=payload["expires_at_utc"],
                scope=payload.get("scope", approval.SCOPE_SYNTHETIC))
        return approval.write_issued_approval(self.state, payload)

    def test_missing_expired_and_candidate_mismatch(self):
        with patch.object(f, "STATE", self.state), patch.object(f, "container_ids", return_value=[]):
            with self.assertRaisesRegex(f.Hold, "APPROVAL_REQUIRED"):
                f.consume_prior_evidence_approval(self.CANDIDATE, None)
            self._issue()
            with self.assertRaisesRegex(f.Hold, "APPROVAL_CANDIDATE_MISMATCH"):
                f.consume_prior_evidence_approval("b" * 40, self.APPROVAL_ID)
            expired = approval.build_approval(
                approval_id="2" * 32, candidate_sha=self.CANDIDATE,
                reviewed_evidence_digest=self.digest,
                expires_at_utc=(datetime.now(timezone.utc) - timedelta(seconds=1))
                .strftime("%Y-%m-%dT%H:%M:%SZ"))
            approval.write_issued_approval(self.state, expired)
            with self.assertRaisesRegex(f.Hold, "APPROVAL_EXPIRED"):
                f.consume_prior_evidence_approval(self.CANDIDATE, "2" * 32)

    def test_tampered_added_or_missing_evidence_holds(self):
        self._issue()
        planned = self.journal / "postgres-planned.json"
        original = planned.read_bytes()
        planned.write_bytes(original + b"\n")
        with patch.object(f, "STATE", self.state), patch.object(f, "container_ids", return_value=[]):
            with self.assertRaisesRegex(f.Hold, "APPROVAL_EVIDENCE_DIGEST_MISMATCH"):
                f.consume_prior_evidence_approval(self.CANDIDATE, self.APPROVAL_ID)
        planned.write_bytes(original)
        extra = self.journal / "extra.json"
        extra.write_text("{}", encoding="utf-8")
        with patch.object(f, "STATE", self.state), patch.object(f, "container_ids", return_value=[]):
            with self.assertRaisesRegex(f.Hold, "APPROVAL_EVIDENCE_DIGEST_MISMATCH"):
                f.consume_prior_evidence_approval(self.CANDIDATE, self.APPROVAL_ID)
        extra.unlink()
        planned.unlink()
        with patch.object(f, "STATE", self.state), patch.object(f, "container_ids", return_value=[]):
            with self.assertRaisesRegex(f.Hold, "APPROVAL_EVIDENCE_DIGEST_MISMATCH"):
                f.consume_prior_evidence_approval(self.CANDIDATE, self.APPROVAL_ID)

    def test_reuse_and_concurrent_consume_denied(self):
        self._issue()
        with patch.object(f, "STATE", self.state), patch.object(f, "container_ids", return_value=[]):
            first = f.consume_prior_evidence_approval(self.CANDIDATE, self.APPROVAL_ID)
            self.assertEqual(first["approval_id"], self.APPROVAL_ID)
            with self.assertRaisesRegex(f.Hold, "APPROVAL_ALREADY_CONSUMED"):
                f.consume_prior_evidence_approval(self.CANDIDATE, self.APPROVAL_ID)
        # Fresh issued id: concurrent consumers under threads; only one wins.
        second_id = "3" * 32
        approval.write_issued_approval(self.state, approval.build_approval(
            approval_id=second_id, candidate_sha=self.CANDIDATE,
            reviewed_evidence_digest=self.digest, expires_at_utc=self._expiry()))
        results = []
        barrier = threading.Barrier(2)

        def worker():
            barrier.wait()
            try:
                approval.consume_approval(
                    state=self.state, approval_id=second_id,
                    candidate_sha=self.CANDIDATE)
                results.append("ok")
            except approval.ApprovalHold as exc:
                results.append(str(exc))

        threads = [threading.Thread(target=worker) for _ in range(2)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(sorted(results), ["APPROVAL_ALREADY_CONSUMED", "ok"])

    def test_consume_then_interrupt_blocks_reuse_without_docker(self):
        self._issue()
        with patch.object(f, "STATE", self.state), patch.object(f, "container_ids", return_value=[]), \
             patch.object(f, "preflight", return_value=BEFORE), \
             patch.object(f, "operating_snapshot", return_value=BEFORE), \
             patch.object(f, "quiet"), patch.object(f, "Fixtures") as fixtures, \
             patch.object(f.tempfile, "mkdtemp",
                          side_effect=f.Hold("F5B_INTERRUPTED")), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            fd = os.open(self.state, os.O_RDONLY | os.O_DIRECTORY)
            with patch.object(f, "state_lock", return_value=fd):
                with self.assertRaisesRegex(f.Hold, "F5B_INTERRUPTED"):
                    # Approval is consumed under flock before mkdtemp/Docker.
                    f.execute(self.state, self.CANDIDATE, approval_id=self.APPROVAL_ID)
            fixtures.assert_not_called()
            self.assertIn("F5B_APPROVAL_CONSUMED=" + self.APPROVAL_ID, out.getvalue())
            self.assertIn("PRIOR_EVIDENCE_INTEGRITY=PASS", out.getvalue())
            with self.assertRaisesRegex(f.Hold, "APPROVAL_ALREADY_CONSUMED"):
                f.consume_prior_evidence_approval(self.CANDIDATE, self.APPROVAL_ID)
        self.assertTrue((self.journal / "postgres-planned.json").is_file())
        self.assertTrue(approval.consumed_path(self.state, self.APPROVAL_ID).is_file())

    def test_consume_write_failure_blocks_before_docker(self):
        self._issue()
        with patch.object(f, "STATE", self.state), patch.object(f, "container_ids", return_value=[]), \
             patch.object(approval, "write_consumed_record",
                          side_effect=approval.ApprovalHold("APPROVAL_CONSUME_WRITE_FAILED")), \
             patch.object(f, "Fixtures") as fixtures:
            with self.assertRaisesRegex(f.Hold, "APPROVAL_CONSUME_WRITE_FAILED"):
                f.consume_prior_evidence_approval(self.CANDIDATE, self.APPROVAL_ID)
        fixtures.assert_not_called()
        self.assertFalse(approval.consumed_path(self.state, self.APPROVAL_ID).exists())

    def test_unreviewed_journal_and_residual_fixture_hold(self):
        with patch.object(f, "STATE", self.state), patch.object(f, "check_host"), \
             patch.object(f, "check_candidate"), patch.object(f, "operating_snapshot",
                                                              return_value=BEFORE), \
             patch.object(f, "container_ids", return_value=[]), \
             patch.object(f, "check_fixture_images"), patch.object(f, "resources"), \
             patch.object(f, "docker_compatibility") as compat, patch.object(f, "quiet"):
            with self.assertRaisesRegex(f.Hold, "PRIOR_FAILURE_EVIDENCE_REQUIRES_REVIEW"):
                f.preflight(self.state, self.CANDIDATE)
            compat.assert_not_called()
        self._issue()
        with patch.object(f, "STATE", self.state), \
             patch.object(f, "container_ids", return_value=[CID]):
            with self.assertRaisesRegex(f.Hold, "RESIDUAL_FIXTURE_AFTER_REVIEW"):
                f.consume_prior_evidence_approval(self.CANDIDATE, self.APPROVAL_ID)

    def test_execute_path_cannot_bypass_approval(self):
        with patch.object(f, "STATE", self.state), patch.object(f, "preflight", return_value=BEFORE), \
             patch.object(f, "container_ids", return_value=[]), \
             patch.object(f, "operating_snapshot", return_value=BEFORE), \
             patch.object(f, "quiet"), patch.object(f, "Fixtures") as fixtures, \
             contextlib.redirect_stdout(io.StringIO()):
            fd = os.open(self.state, os.O_RDONLY | os.O_DIRECTORY)
            with patch.object(f, "state_lock", return_value=fd):
                with self.assertRaisesRegex(f.Hold, "APPROVAL_REQUIRED"):
                    f.execute(self.state, self.CANDIDATE)
            fixtures.assert_not_called()
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(
                f.main(["--candidate-sha", self.CANDIDATE,
                        "--approval-id", self.APPROVAL_ID]), 1)
        self.assertIn("F5B_HOLD=APPROVAL_BYPASS_FORBIDDEN", out.getvalue())
        self.assertNotIn("MINIPC_ISOLATED_PASS", out.getvalue())

    def test_readonly_modes_do_not_consume_or_mutate(self):
        before = sorted((p, p.stat().st_mtime_ns, p.read_bytes()
                         if p.is_file() else None)
                        for p in self.state.rglob("*"))
        with patch.object(f, "STATE", self.state), patch.object(f, "check_host"), patch.object(f, "check_candidate"), contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(
                f.main(["--candidate-sha", self.CANDIDATE, "--print-evidence-digest"]), 0)
            self.assertIn(self.digest, out.getvalue())
            self.assertIn("EVIDENCE_DIGEST_READONLY_PASS", out.getvalue())
        self.assertFalse((self.state / "approval-registry").exists())
        after = sorted((p, p.stat().st_mtime_ns, p.read_bytes()
                        if p.is_file() else None)
                       for p in self.state.rglob("*"))
        self.assertEqual(before, after)
        with patch.object(f, "STATE", self.state), patch.object(f, "check_host"), \
             patch.object(f, "check_candidate"), patch.object(f, "operating_snapshot",
                                                              return_value=BEFORE), \
             patch.object(f, "container_ids", return_value=[]), \
             patch.object(f, "state_lock") as lock, \
             contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(f.main(["--candidate-sha", self.CANDIDATE]), 1)
            self.assertIn("PRIOR_FAILURE_EVIDENCE_REQUIRES_REVIEW", out.getvalue())
            lock.assert_not_called()
        self.assertFalse(any(self.state.glob("approval-registry/**/*")))

    def test_timer_margin_constant_unchanged(self):
        self.assertEqual(f.MIN_TIMER_MARGIN_SECONDS, 600)
        with self.assertRaisesRegex(f.Hold, "OPERATING_TIMER_IMMINENT"):
            f.require_timer_margin("foliosentry-backup.timer", 1000, 401)

    def test_new_failure_preserves_prior_evidence(self):
        self._issue()
        prior = (self.journal / "postgres-planned.json").read_bytes()
        prior_digest = self.digest
        fake = Mock()
        fake.journal.phase.side_effect = lambda *args, **kwargs: contextlib.nullcontext()
        fake.journal.broken = False
        fake.exercise.side_effect = f.Hold("EXERCISE_FAILED")
        with patch.object(f, "STATE", self.state), patch.object(f, "preflight", return_value=BEFORE), \
             patch.object(f, "container_ids", return_value=[]), \
             patch.object(f, "operating_snapshot", return_value=BEFORE), \
             patch.object(f, "quiet"), patch.object(f, "Fixtures", return_value=fake), \
             contextlib.redirect_stdout(io.StringIO()) as out:
            fd = os.open(self.state, os.O_RDONLY | os.O_DIRECTORY)
            with patch.object(f, "state_lock", return_value=fd):
                with self.assertRaisesRegex(f.Hold, "EXERCISE_FAILED"):
                    f.execute(self.state, self.CANDIDATE, approval_id=self.APPROVAL_ID)
            fake.cleanup.assert_called_once()
            self.assertIn("PRIOR_EVIDENCE_INTEGRITY=PASS", out.getvalue())
            self.assertIn("PRIVATE_FAILURE_EVIDENCE_RETAINED", out.getvalue())
        self.assertEqual((self.journal / "postgres-planned.json").read_bytes(), prior)
        # New run dir retained; reviewed digest verification used snapshotted entries.
        approval.verify_reviewed_entries(self.state, self.entries, prior_digest)
        self.assertTrue(approval.consumed_path(self.state, self.APPROVAL_ID).is_file())
        new_runs = [p for p in self.state.iterdir()
                    if p.name.startswith("f5b-") and p.name != self.journal.name]
        self.assertEqual(len(new_runs), 1)

    def test_symlink_or_unknown_registry_entry_holds(self):
        weird = self.state / "unexpected-link"
        weird.symlink_to(self.journal)
        with self.assertRaisesRegex(approval.ApprovalHold, "EVIDENCE_SYMLINK_FORBIDDEN"):
            approval.inspect_state_layout(self.state)
        weird.unlink()
        approval.ensure_registry_dirs(self.state)
        stranger = approval.registry_root(self.state) / "other"
        stranger.mkdir(mode=0o700)
        with self.assertRaisesRegex(approval.ApprovalHold, "APPROVAL_REGISTRY_UNKNOWN_ENTRY"):
            approval.inspect_state_layout(self.state)


    def test_d01_whole_history_missing_even_with_registry(self):
        self._issue()
        (self.journal / "postgres-planned.json").unlink()
        self.journal.rmdir()
        with patch.object(f, "STATE", self.state), patch.object(f, "Fixtures") as fixtures, \
             patch.object(f, "preflight", return_value=BEFORE), \
             patch.object(f, "operating_snapshot", return_value=BEFORE), \
             patch.object(f, "container_ids", return_value=[]), patch.object(f, "quiet"):
            for aid, code in ((None, "APPROVAL_REQUIRED"),
                              (self.APPROVAL_ID, "EVIDENCE_REVIEW_MISSING")):
                with self.assertRaisesRegex(f.Hold, code):
                    f.execute(self.state, self.CANDIDATE, aid)
            fixtures.assert_not_called()

    def test_d01_rebased_digest_cannot_replace_original(self):
        (self.journal / "postgres-planned.json").write_bytes(b"changed")
        self._issue(reviewed_evidence_digest=approval.inspect_state_layout(self.state)[1])
        with patch.object(f, "STATE", self.state), patch.object(f, "container_ids", return_value=[]):
            with self.assertRaisesRegex(f.Hold, "EVIDENCE_REVIEW_TAMPERED"):
                f.consume_prior_evidence_approval(self.CANDIDATE, self.APPROVAL_ID)
        self.assertFalse(approval.consumed_path(self.state, self.APPROVAL_ID).exists())

    def _drift(self, where):
        self._issue()
        def change():
            (self.state / "unknown").write_bytes(b"unreviewed")

        def preflight(*args, **kwargs):
            if where == "preflight" and approval.consumed_path(self.state, self.APPROVAL_ID).exists():
                change()
            return BEFORE

        with patch.object(f, "STATE", self.state), patch.object(f, "preflight", side_effect=preflight), \
             patch.object(f, "operating_snapshot", return_value=BEFORE), \
             patch.object(f, "container_ids", return_value=[]), patch.object(f, "docker") as docker, \
             patch.object(f, "quiet", side_effect=change if where == "create" else None), \
             contextlib.redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(f.Hold, "EVIDENCE_REVIEW_TAMPERED"):
                f.execute(self.state, self.CANDIDATE, self.APPROVAL_ID)
            docker.assert_not_called()
        self.assertTrue(approval.consumed_path(self.state, self.APPROVAL_ID).exists())
        self.assertEqual(len(new_runs(self.state)), int(where == "create"))

    def test_d02_drift_during_second_preflight(self):
        self._drift("preflight")

    def test_d02_drift_during_last_quiet_check(self):
        self._drift("create")

    def _consume(self):
        return approval.consume_approval(state=self.state, approval_id=self.APPROVAL_ID,
                                         candidate_sha=self.CANDIDATE)

    def test_d03_unrelated_corrupt_consumption_blocks(self):
        self._issue()
        self._issue(approval_id="2"*32)
        approval.consume_approval(state=self.state, approval_id="2"*32,
                                  candidate_sha=self.CANDIDATE)
        bad = approval.consumed_path(self.state, "2"*32)
        for data in ("malformed", "{}", '{"schema":1,"schema":2}'):
            bad.write_text(data)
            with self.assertRaises(approval.ApprovalHold):
                self._consume()
        self.assertFalse(approval.consumed_path(self.state, self.APPROVAL_ID).exists())

    def test_d03_orphan_record_blocks(self):
        self._issue()
        path = approval.consumed_path(self.state, "2"*32)
        path.write_text("{}")
        path.chmod(0o600)
        with self.assertRaisesRegex(approval.ApprovalHold, "APPROVAL_LEDGER_MISMATCH"):
            self._consume()

    def test_d04_missing_consumed_directory_and_empty_replacement(self):
        self._issue()
        self._consume()
        path = approval.consumed_path(self.state, self.APPROVAL_ID)
        path.unlink()
        path.parent.rmdir()
        with self.assertRaises(approval.ApprovalHold):
            self._consume()
        with self.assertRaises(approval.ApprovalHold):
            approval.ensure_registry_dirs(self.state)
        self.assertFalse(path.parent.exists())
        path.parent.mkdir(mode=0o700)
        with self.assertRaises(approval.ApprovalHold):
            self._consume()
        self.assertFalse(path.exists())

    def test_d04_partial_commit_cannot_retry(self):
        self._issue()
        persist = approval._persist_once
        def interrupt(path, record):
            if path.parent.name == approval.CONSUMED_NAME:
                raise InterruptedError
            persist(path, record)
        with patch.object(approval, "_persist_once", side_effect=interrupt):
            with self.assertRaises(InterruptedError):
                self._consume()
        with self.assertRaises(approval.ApprovalHold):
            self._consume()

    def test_d05_digest_rejects_host_and_candidate_before_read(self):
        for host_error, sha in ((f.Hold("MINIPC_IDENTITY_REQUIRED"), self.CANDIDATE),
                                (None, "invalid")):
            with patch.object(f, "check_host", side_effect=host_error), \
                 patch.object(f, "print_evidence_digest") as read, \
                 patch.object(f, "docker") as docker, contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(f.main(["--candidate-sha", sha, "--print-evidence-digest"]), 1)
                read.assert_not_called()
                docker.assert_not_called()

    def test_d05_digest_missing_state_never_created(self):
        missing = self.state / "missing"
        with patch.object(f, "STATE", missing), patch.object(f, "check_host"), \
             patch.object(f, "check_candidate"), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(f.main(["--candidate-sha", self.CANDIDATE, "--print-evidence-digest"]), 1)
        self.assertFalse(missing.exists())


if __name__ == "__main__":
    unittest.main(verbosity=2)
