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
        with patch.object(f, "run", return_value=Mock(stdout="")), \
             patch.object(f, "systemd_property", side_effect=["loaded", "active"]):
            with self.assertRaisesRegex(f.Hold, "OPERATING_SERVICE_BUSY"):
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


if __name__ == "__main__":
    unittest.main(verbosity=2)
