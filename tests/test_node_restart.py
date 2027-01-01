"""Cross-boot recovery against a temporary dataset, a real journal and simulated Docker."""
from contextlib import ExitStack
import copy
from datetime import datetime, timezone
import json
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "docker/scripts/tools"))
import node_restart as restart
import node_resource_lifecycle as lifecycle
import usdb_node as node
from common.runtime_resources import RuntimeResources

OLD = "09000000-1111-2222-3333-000000000000"
NEW = "09000000-1111-2222-3333-000000000001"
SINCE = 1800000000


def stamp(delta):
    return datetime.fromtimestamp(SINCE + delta, timezone.utc).isoformat()


class RestartInventoryTests(unittest.TestCase):
    def test_only_anonymous_exited_non_project_rows_are_skipped_on_restart(self):
        ids = [f"{i:064x}" for i in range(6)]
        descriptions = ['exited "" "" ""', 'running "" "" ""', 'exited "" "node" ""',
                        'exited "helper" "" ""', 'exited "" "" "chain"', 'restarting "" "" ""']
        listing = "\n".join(f"{i} {s}" for i, s in zip(ids, descriptions))
        with mock.patch.object(restart.node_rebuild, "command", return_value=listing):
            self.assertEqual(restart.node_rebuild._restart_inventory(lambda: 8), ids[1:])
        for invalid in ("unknown", listing + "\n" + listing):
            with mock.patch.object(restart.node_rebuild, "command", return_value=invalid):
                with self.assertRaises(ValueError):
                    restart.node_rebuild.containers(restart_check=True)
        with mock.patch.object(restart.node_rebuild, "command", side_effect=[ids[0], ValueError("inspect")]):
            with self.assertRaisesRegex(ValueError, "inspect"):
                restart.node_rebuild.containers()


class RestartTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        f = self.fixture = RuntimeResources(self.root, phase="steady", runtime_budget="runtime-ready")
        self.layout = f.layout
        self.layout.bundle_dir, self.layout.images = self.root, {}
        self.marker = self.root / "node.restart.json"
        dirs = {key: str(self.root / value) for key, value in node.PERSISTENT_DATA_SERVICES.items()}
        for path in dirs.values():
            Path(path).mkdir()
        self.chain = Path(dirs["USDB_CHAIN_DATA_HOST_DIR"])
        (self.chain / node.DATASET_IDENTITY_FILE).write_text("fixture dataset")
        (self.chain / "geth/chaindata").mkdir(parents=True)
        (self.chain / "geth/chaindata/CURRENT").write_text("MANIFEST-1")
        (self.chain / "geth/nodekey").write_text("fixture data")
        self.update(**dirs, BTC_RPC_PASSWORD="secret-fixture")
        f.containers["btc-snapshot-bootstrap"] = dict(state="exited", exit_code=0)
        for i, row in enumerate(f.containers.values()):
            row.update(container_id=f"{i:064x}"[::-1], started_at=stamp(-3600),
                       container_error="", health="healthy", oom_killed=False)
        self.running = copy.deepcopy(f.containers)
        self.boot = stack.enter_context(mock.patch.object(restart, "boot", return_value=(OLD, SINCE - 7200)))
        stack.enter_context(f.patches())
        self.inventory = stack.enter_context(mock.patch.object(restart.node_rebuild, "containers", side_effect=self.docker))
        for target, value in (("node_controller_status.inspect_controller", {}), ("node_identity.require_ready", {}),
                              ("usdb_node._script_registry_doctor_status", {}), ("usdb_node._validate_node_config", None),
                              ("usdb_node._mining_status", None)):
            stack.enter_context(mock.patch(target, return_value=value))
        self.collect_services = node._collect_compose_services
        stack.enter_context(mock.patch.object(node, "_collect_compose_services", side_effect=lambda *a, **k: f.observed(None)))

    def update(self, **values):
        path = self.layout.node_env
        path.write_text(node.upsert_env(path.read_text(), values))

    def docker(self, **kwargs):
        env = node.read_env(self.layout.node_env)
        return [dict(labels={"com.docker.compose.project": self.layout.bundle_id + ("-bitcoin" if name.startswith("btc-") else ""),
                             "com.docker.compose.service": name},
                     mounts=[dict(Source=env[restart.DATA_KEYS[name]], RW=True)] if name in restart.DATA_KEYS else [],
                     state=row["state"], id=row["container_id"])
                for name, row in self.fixture.containers.items()]

    def stopped(self, code=255, *, arm=True):
        if arm:
            self.assertTrue(restart.remember(self.layout, node, self.fixture.containers))
        for name, item in self.fixture.containers.items():
            if name not in lifecycle.JOBS:
                item.update(state="exited", exit_code=code, health="", finished_at=stamp(20 if code else -15))
        self.boot.return_value = NEW, SINCE

    def status(self):
        return node.collect_node_status(self.layout)

    def up(self, dry_run=False):
        return node.up_node(self.layout, dry_run=dry_run, allow_activation=False, pull=False,
                            sync_timeout_secs=30, json_output=True)

    def test_clean_shutdown_legacy_and_read_only_dry_run(self):
        self.stopped(0, arm=False)
        before = self.layout.node_env.read_bytes()
        report = self.status()
        self.assertEqual(report["overall_state"], "READY_TO_START", report)
        self.assertEqual(report["checks"]["runtime"]["restart"]["kind"], "clean_shutdown")
        self.assertEqual(self.up(True)[0]["planned_actions"], ["up"])
        self.assertFalse(self.marker.exists())
        self.assertEqual(before, self.layout.node_env.read_bytes())
        self.assertEqual(self.fixture.events, [])

    def test_compose_and_inspect_must_describe_the_same_process(self):
        self.stopped()
        rows = sorted(self.fixture.containers.items(), key=lambda pair: not pair[0].startswith("btc-"))
        def ps(layout, helper, args, **kwargs):
            items = [dict(ID=r["container_id"][:12], Service=name, State="exited", ExitCode=r["exit_code"])
                     for name, r in rows if name.startswith("btc-") == ("bitcoin" in helper)]
            return SimpleNamespace(returncode=0, stdout=json.dumps(items))
        states = [dict(Status="exited", Error="", ExitCode=r["exit_code"], OOMKilled=False,
                       StartedAt=r["started_at"], FinishedAt=r.get("finished_at", stamp(-1234))) for _, r in rows]
        timings = [dict(started_at=s["StartedAt"], finished_at=s["FinishedAt"], oom_killed=False,
                        restart_count=0, memory_limit_bytes=1000) for s in states]
        def observe():
            responses = [SimpleNamespace(stdout="\n".join(map(json.dumps, group))) for group in (states, timings)]
            with mock.patch.object(node, "run_helper", side_effect=ps), \
                    mock.patch("subprocess.run", side_effect=responses):
                return self.collect_services(self.layout, include_started_at=True)
        self.assertEqual(restart.inspect(self.layout, node, observe())[0]["kind"], "interrupted_host")
        timings[0]["oom_killed"] = True
        with self.assertRaisesRegex(ValueError, "unsafe"):
            restart.inspect(self.layout, node, observe())

    def test_clean_controller_resume_with_vm_memory_one_page_smaller(self):
        f = self.fixture
        f.memory = 42054795264
        settings = dict(node.read_env(self.layout.node_env), USDB_STORAGE_PROFILE="balanced",
                        USDB_RESOURCE_MEMORY_PERCENT="85", USDB_ORD_RESOURCE_POLICY="adaptive-v2",
                        USDB_RESOURCE_RUNTIME_BUDGET="bootstrap", USDB_BTC_STEADY_MEMORY_CAP="16g",
                        USDB_ORD_MEMORY_CAP="32g")
        settings.update(node.build_resource_plan(42054799360, "catchup", settings).environment())
        self.update(**settings)
        for name in node.CORE_RUNTIME_SERVICES:
            f.containers[name].update(f.container(name), started_at=stamp(-3600))
        self.stopped(0)
        self.assertEqual(self.status()["overall_state"], "READY_TO_START")
        self.resume(0, controller=True)

    def test_abrupt_host_restart_preserves_evidence_before_start_and_rearms(self):
        self.stopped()
        before = self.marker.read_bytes()
        result, code = self.up(True)
        self.assertEqual((code, result["initial_state"]), (0, "READY_TO_START"))
        self.assertEqual(self.marker.read_bytes(), before)
        self.resume(255)

    def resume(self, exit_code, *, controller=False):
        # Run the actual native state machine and resume rebudget. Fake only
        # the system boundaries (Compose, upstream RPCs, preflight, monitor).
        observed = node._runtime_lifecycle_status
        def observe(layout, **kw):
            if self.fixture.containers["usdb-chain"]["state"] != "running":
                return observed(layout, **kw)
            self.assertEqual(json.loads(self.marker.read_text())["state"], "attempted")
            for i, row in enumerate(self.fixture.containers.values()):
                row.update(container_id=f"{i:064x}"[::-1], started_at=stamp(61),
                           container_error="", health="healthy", oom_killed=False)
            return dict(state="ready", services=self.fixture.containers)

        with mock.patch.object(node, "doctor"), mock.patch("control_plane_monitor.prepare"), \
                mock.patch("node_image_progress.clear_failed_preparation"), \
                mock.patch("assumeutxo_node.time.sleep", side_effect=self.fixture.sleep), \
                mock.patch.object(node, "_runtime_lifecycle_status", side_effect=observe):
            if controller:
                with mock.patch.object(lifecycle, "run", return_value=0) as manage, \
                        mock.patch.object(node, "print_up_result"):
                    self.assertEqual(node.run_bootstrap_controller(self.layout, sync_timeout_secs=30, pull=False), 0)
                    manage.assert_called_once()
            else:
                result, code = self.up()
                self.assertEqual((code, result["outcome"]), (0, "ready"), result)
        actions = [event[0] for event in self.fixture.events]
        self.assertLess(actions.index("start"), actions.index("native-start-data"))
        self.assertLess(actions.index("native-start-data"), actions.index("up-chain"))
        self.assertEqual(actions.count("up-chain"), 1)
        record = json.loads(self.marker.read_text())
        self.assertEqual((record["boot_id"], record["state"]), (NEW, "armed"))
        self.assertEqual(record["last_attempt"]["exits"]["usdb-chain"]["exit_code"], exit_code)
        self.assertNotIn("secret-fixture", self.marker.read_text())
        self.assertEqual(stat.S_IMODE(self.marker.stat().st_mode), 0o600)

    def test_failure_does_not_replay_the_same_attempt(self):
        self.stopped()
        with mock.patch.object(node, "start_node", side_effect=ValueError("preflight failed")) as start:
            with self.assertRaisesRegex(ValueError, "preflight failed"):
                self.up()
            result, code = self.up()
            self.assertEqual((code, result["outcome"]), (1, "manual_action_required"))
            start.assert_called_once()
        self.assertIn("already attempted", self.status()["checks"]["runtime"]["summary"])

    def test_missing_stale_and_same_boot_evidence_do_not_authorize_255(self):
        self.stopped(arm=False)
        self.assertEqual(self.status()["overall_state"], "BLOCKED")
        self.assertFalse(restart.remember(self.layout, node, self.running))
        self.assertFalse(self.marker.exists())
        self.boot.return_value = NEW, SINCE - 7200
        self.assertTrue(restart.remember(self.layout, node, self.running))
        self.boot.return_value = NEW, SINCE
        self.assertEqual(self.status()["overall_state"], "BLOCKED")
        self.boot.return_value = OLD, SINCE
        self.assertEqual(self.status()["overall_state"], "READY_TO_START")
        (self.chain / "geth/nodekey").write_text("different")
        self.assertEqual(self.status()["overall_state"], "BLOCKED")
        self.marker.write_text("{")
        self.assertEqual(self.status()["overall_state"], "BLOCKED")

    def test_mixed_failure_oom_job_clock_and_partial_stops(self):
        self.stopped()
        baseline = copy.deepcopy(self.fixture.containers)
        for name, changes in (
            ("usdb-chain", dict(exit_code=0)), ("btc-node", dict(exit_code=137)),
            ("btc-node", dict(oom_killed=True)), ("balance-history", dict(oom_killed=None)),
            ("balance-history", dict(container_error="OCI failed")), ("usdb-indexer", dict(finished_at=stamp(90))),
            ("usdb-indexer", dict(container_id="f"*64)), ("usdb-chain", dict(started_at=stamp(2))),
            ("usdb-chain", dict(started_at=stamp(-3000))), ("usdb-chain", dict(state="running")),
            ("btc-snapshot-bootstrap", dict(exit_code=1)), ("btc-snapshot-bootstrap", dict(state="running")),
        ):
            with self.subTest(service=name, changes=changes):
                self.fixture.containers = copy.deepcopy(baseline)
                self.fixture.containers[name].update(changes)
                self.assertIsNone(node._up_action(self.status(), False))
        self.fixture.containers = baseline
        self.boot.return_value = NEW, SINCE - 1200
        self.assertEqual(self.status()["overall_state"], "BLOCKED")

    def test_partial_down_and_deep_reorg_require_review(self):
        self.stopped(0)
        restart.stopping(self.layout, node)
        self.assertIn("manual shutdown", self.status()["checks"]["runtime"]["summary"])
        before = self.layout.node_env.read_bytes()
        self.assertEqual(self.up()[1], 1)
        self.assertEqual(self.layout.node_env.read_bytes(), before)
        self.assertEqual(self.fixture.events, [])
        self.marker.unlink()
        halted = self.chain / "recovery/deep-btc-reorg/halted.json"
        halted.parent.mkdir(parents=True)
        halted.write_text("{}")
        self.assertEqual(self.status()["overall_state"], "BLOCKED")
        self.assertTrue(halted.exists())

    def test_exclusive_mount_preview_and_unavailable_inventory(self):
        self.stopped()
        rows = self.docker()
        rows[0]["mounts"] = []
        with mock.patch.object(restart.node_rebuild, "containers", return_value=rows):
            self.assertIsNone(node._up_action(self.status(), False))
        with mock.patch.object(restart.node_rebuild, "containers", side_effect=subprocess.TimeoutExpired("docker", 8)):
            self.assertIsNone(node._up_action(self.status(), False))

    def test_new_processes_rearmed_by_controller_without_repeated_writes(self):
        before = self.fixture.observed(None)
        self.assertTrue(restart.remember(self.layout, node, before))
        old = self.marker.read_bytes()
        self.fixture.containers["usdb-chain"].update(started_at=stamp(-900))
        count = 0
        def sleep(_seconds):
            nonlocal count
            count += 1
            if count >= 2:
                self.fixture.containers.clear()
        with mock.patch.object(restart, "_write", wraps=restart._write) as write:
            self.assertEqual(lifecycle.run(self.layout, node, sleep=sleep), 0)
            write.assert_called_once()
        self.assertNotEqual(self.marker.read_bytes(), old)

    def test_optional_ord_is_part_of_the_group(self):
        self.update(USDB_MINTING_ENABLED="1", ORD_DATA_HOST_DIR=str(self.root))
        self.fixture.containers["ord-server"] = dict(self.running["usdb-chain"], container_id="d"*64, health="")
        self.stopped()
        rows = self.fixture.containers
        self.assertEqual(restart.inspect(self.layout, node, rows)[0]["kind"], "interrupted_host")
        rows["ord-server"]["oom_killed"] = True
        with self.assertRaisesRegex(ValueError, "unsafe"):
            restart.inspect(self.layout, node, rows)

    def test_unverified_identity_incidents_storage_or_pending_transition_block(self):
        self.stopped()
        with mock.patch("node_observation.observe_incidents", return_value=dict(status="unavailable", events=[])):
            self.assertEqual(self.status()["overall_state"], "BLOCKED")
        with mock.patch("node_identity.require_ready", side_effect=ValueError("invalid identity")):
            self.assertEqual(self.status()["overall_state"], "BLOCKED")
        with mock.patch.object(restart.os, "statvfs", return_value=SimpleNamespace(f_flag=restart.os.ST_RDONLY)):
            self.assertEqual(self.status()["overall_state"], "BLOCKED")
        with mock.patch.object(node, "_read_resource_state", return_value={"pending": True}):
            self.assertEqual(self.status()["overall_state"], "BLOCKED")
        self.update(USDB_NODE_ROLE="miner")
        self.assertIn("MINING_AUTHORIZATION_REQUIRED", self.status()["checks"]["runtime"]["summary"])

    def test_shared_writer_or_changed_generation_prevents_mutation(self):
        self.stopped()
        runtime = self.status()["checks"]["runtime"]
        writer = dict(labels={}, state="running", mounts=[dict(Source=str(self.root), RW=True)])
        baseline = self.marker.read_bytes()
        with mock.patch.object(restart.node_rebuild, "containers", return_value=[*self.docker(), writer]):
            with self.assertRaisesRegex(ValueError, "writer"):
                restart.begin(self.layout, node, runtime)
        self.fixture.containers["usdb-chain"]["container_id"] = "f"*64
        with self.assertRaisesRegex(ValueError, "project changed"):
            restart.begin(self.layout, node, runtime)
        self.assertEqual(self.marker.read_bytes(), baseline)

    def test_disable_migrates_only_old_node_containers_without_restart(self):
        unit = self.root / node.controller_unit_name(self.layout)
        unit.touch()
        for name, row in self.fixture.containers.items():
            row.update(restart_policy="unless-stopped",
                       compose_project=self.layout.bundle_id + ("-bitcoin" if name == "btc-node" else ""))
        self.fixture.containers["btc-node"]["restart_policy"] = "no"
        with mock.patch.object(node, "controller_unit_path", return_value=unit), \
                mock.patch.object(node, "_privileged_command"), \
                mock.patch("node_monitor.installed_unit_paths", return_value=[]), \
                mock.patch("subprocess.run") as run:
            node.disable_controller_unit(self.layout)
            run.assert_called_once()
            command = run.call_args.args[0]
            self.assertEqual(command[:3], ["docker", "update", "--restart=no"])
            self.assertEqual(set(command[3:]), {self.fixture.containers[s]["container_id"]
                                                for s in node.CORE_RUNTIME_SERVICES if s != "btc-node"})
            self.fixture.containers["usdb-chain"]["compose_project"] = "unrelated"
            with self.assertRaisesRegex(ValueError, "could not be confirmed"):
                node.disable_controller_unit(self.layout)
            run.assert_called_once()

    def test_independent_disabled_controller_owns_docker_policy(self):
        with mock.patch.object(node, "controller_unit_path", return_value=self.root / "test.service") as unit:
            self.assertEqual(node._helper_environment(self.layout)["USDB_CONTROLLER_MANAGED"], "0")
            unit.return_value.touch()
            with mock.patch("subprocess.run") as run:
                self.assertEqual(node._helper_environment(self.layout)["USDB_CONTROLLER_MANAGED"], "1")
                run.assert_not_called()
            self.update(USDB_RESOURCE_MODE="manual")
            self.assertEqual(node._helper_environment(self.layout)["USDB_CONTROLLER_MANAGED"], "0")


if __name__ == "__main__":
    unittest.main()
