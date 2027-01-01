"""Fresh resource previews, release compatibility and Compose admission without a live node."""

from dataclasses import replace
from itertools import product
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "docker/scripts/tools"))
import assumeutxo_node as native
import node_bootstrap_schedule as schedule
import node_resource_guard as guard
import resource_policy as policy
import usdb_node as node
from common.native_docker import install_docker_recorder, mock_guard_memory
from common.native_node import native_kit
from common.runtime_resources import RuntimeResources


GB = 1_000_000_000
NATIVE = dict(USDB_RESOURCE_MODE="auto", SNAPSHOT_MODE="assumeutxo",
              USDB_STORAGE_PROFILE="balanced", USDB_RESOURCE_MEMORY_PERCENT="85")


class BootstrapTests(unittest.TestCase):
    def test_staged_matrix_reserves_and_service_caps(self):
        for capacity, profile, percent in product((24, 25, 28, 32, 64), policy.STORAGE_PROFILES, range(80, 91)):
            env = dict(NATIVE, USDB_STORAGE_PROFILE=profile, USDB_RESOURCE_MEMORY_PERCENT=str(percent),
                       USDB_EXTERNAL_MEMORY_BUDGET="1g", USDB_RESOURCE_PHASE="steady",
                       USDB_RESOURCE_RUNTIME_BUDGET="compact")
            host = capacity * GB + policy.GIB
            plans = schedule.preview(host, schedule.STAGED, env)
            self.assertEqual(tuple(plan.phase for plan in plans), policy.RUNTIME_PHASES)
            early, overlap, catchup, steady = plans
            for plan in plans:
                self.assertLessEqual(plan.total_bytes, host)
                self.assertEqual(plan.external_services_bytes, policy.GIB)
                self.assertLessEqual(sum(plan.limits[k] for k in plan.budgeted_keys), capacity * GB * percent // 100)
                self.assertLessEqual(plan.dbcache_mib * policy.MIB, plan.limits["BTC_MEMORY_LIMIT"] // 2)
                self.assertEqual(plan.storage_profile, profile)
                self.assertEqual(plan.memory_percent, percent)
                with self.assertRaisesRegex(ValueError, "unsupported"):
                    policy.validate_resource_environment(plan.environment(), host)
            self.assertGreaterEqual(early.reserve_bytes, 4 * policy.GIB)
            self.assertEqual(early.allowed_services, {"btc-node", "btc-snapshot-bootstrap", "usdb-control-plane"})
            self.assertEqual(overlap.allowed_services, early.allowed_services | {"balance-history", "usdb-indexer"})
            self.assertEqual([sum(p.limits[k] for k in p.budgeted_keys) // policy.MIB for p in plans[:2]],
                             [17 * 1024, 18176])
            self.assertEqual((early.dbcache_mib, overlap.dbcache_mib), (4096, 1536))
            self.assertEqual(early.limits["BTC_MEMORY_LIMIT"], 16 * policy.GIB)
            self.assertEqual(overlap.balance_cache_bytes + overlap.utxo_cache_bytes, 3 * policy.GIB)
            self.assertEqual(catchup.runtime_budget, "core-catchup")
            self.assertTrue(steady.compact_runtime)
            self.assertIn("usdb-chain", catchup.allowed_services)
            self.assertNotIn("paired-checkpoint-recovery", catchup.allowed_services)

    def test_boundary_and_ineligible_profiles_never_relax_deployment(self):
        for option in schedule.SCHEDULES.values():
            net = option.minimum_bytes
            for reserve in (0, policy.GIB):
                env = dict(NATIVE, USDB_EXTERNAL_MEMORY_BUDGET=str(reserve))
                with self.assertRaises(ValueError):
                    schedule.preview(net + reserve - 1, option, env)
                schedule.preview(net + reserve, option, env)
        capped = schedule.preview(24 * GB, schedule.STAGED, dict(NATIVE, USDB_BTC_IBD_MEMORY_CAP="8g"))
        self.assertEqual(capped[0].limits["BTC_MEMORY_LIMIT"], 8 * policy.GIB)
        for change in (dict(USDB_RESOURCE_MODE="manual"), dict(SNAPSHOT_MODE="none"),
                       dict(USDB_MINTING_ENABLED="1"), dict(BTC_TXINDEX="1"), dict(USDB_CHAIN_GCMODE="archive"),
                       dict(USDB_CHAIN_EXTRA_ARGS="--gcmode archive"), dict(USDB_CHAIN_TRACING="1"),
                       dict(USDB_BH_MEMORY_CAP="7g"), dict(USDB_BTC_IBD_MEMORY_CAP="7g"),
                       dict(USDB_BTC_OVERLAP_MEMORY_CAP="7g"), dict(USDB_BTC_STEADY_MEMORY_CAP="1g"),
                       dict(USDB_RESOURCE_MEMORY_PERCENT="91"), dict(USDB_STORAGE_PROFILE="unknown")):
            with self.subTest(change=change), self.assertRaises(ValueError):
                schedule.preview(24 * GB, schedule.STAGED, {**NATIVE, **change})
        for phase in ("bitcoin", "overlap"):
            with self.assertRaisesRegex(ValueError, "32 GB"):
                policy.build_resource_plan(24 * GB, phase, NATIVE)
        with self.assertRaisesRegex(ValueError, "automatic resource policy v2"):
            policy.validate_resource_environment(dict(NATIVE, USDB_BOOTSTRAP_SCHEDULE="staged"))

    def test_staged_deployment_matches_preview_and_rejects_incompatible_options(self):
        args = node.build_parser().parse_args(["configure", "--bootstrap-schedule", "staged",
                                              "--storage-profile", "balanced", "--memory-percent", "85"])
        caps = node._resource_caps_from_args(args)
        with mock.patch.object(node, "effective_memory_bytes", return_value=24 * GB):
            env = node._resource_policy_updates("auto", {**NATIVE, **caps})
            for expected in schedule.preview(24 * GB, schedule.STAGED, NATIVE):
                actual = policy.build_resource_plan(24 * GB, expected.phase, env)
                self.assertEqual(actual, replace(expected, policy_version="2"))
                policy.validate_resource_environment({**env, **actual.environment()}, 24 * GB)
            for option in (dict(USDB_RESOURCE_MODE="manual"), dict(USDB_BOOTSTRAP_SCHEDULE="invalid"),
                           dict(USDB_CHAIN_GCMODE="archive"), dict(USDB_CHAIN_TRACING="1"),
                           dict(USDB_MINTING_ENABLED="1"), dict(BTC_TXINDEX="1"),
                           dict(SNAPSHOT_MODE="none"), dict(BTC_MEMORY_LIMIT=str(8 * policy.GIB))):
                with self.subTest(option=option), self.assertRaises(ValueError):
                    policy.validate_resource_environment({**env, **option}, 24 * GB)
            with self.assertRaisesRegex(ValueError, "24 GB"):
                policy.validate_resource_environment(env, 24 * GB - 1)
            with self.assertRaisesRegex(ValueError, "32 GB"):
                node._resource_policy_updates("auto", NATIVE)

    def test_released_schedule_uses_existing_phase_plans_and_forgets_runtime_markers(self):
        for memory, profile, percent, minting in product((32 * GB, 42054799360, 64 * policy.GIB, 128 * policy.GIB),
                                                       policy.STORAGE_PROFILES, ("80", "85", "90"), ("0", "1")):
            env = dict(NATIVE, USDB_STORAGE_PROFILE=profile, USDB_RESOURCE_MEMORY_PERCENT=percent,
                       USDB_MINTING_ENABLED=minting, USDB_ORD_RESOURCE_POLICY="adaptive-v2",
                       USDB_RESOURCE_POLICY_VERSION="2")
            preview = schedule.preview(memory, schedule.STANDARD, dict(env, USDB_RESOURCE_PHASE="steady",
                                        USDB_RESOURCE_RUNTIME_BUDGET="compact"))
            for phase, actual in zip(policy.RUNTIME_PHASES, preview, strict=True):
                self.assertEqual(actual, policy.build_resource_plan(memory, phase, env))

    def test_only_continuous_fresh_tip_evidence_opens_staged_handoff(self):
        ready = dict(bootstrap_ready=True, tip_ready=True, rpc_available=True, history_validated=False)
        direct = schedule.DataHandoff(schedule.STANDARD)
        self.assertTrue(direct.observe(dict(bootstrap_ready=True), prepared=True, started_at=None, now=0))
        self.assertFalse(direct.observe(ready, prepared=False, started_at=None, now=1))
        for reason in ("tip_ready", "rpc_available", "bootstrap_ready", "prepared", "restart", "missing", "gap"):
            gate = schedule.DataHandoff(schedule.STAGED)
            for t in range(0, 60, 10):
                self.assertFalse(gate.observe(ready, prepared=True, started_at="a", now=t))
            core = dict(ready, **{reason: False})
            at = 80 if reason == "gap" else 60
            identity = "b" if reason == "restart" else "a"
            self.assertFalse(gate.observe(core, prepared=reason != "prepared",
                                         started_at=None if reason == "missing" else identity, now=at))
            since = at if reason in {"gap", "restart"} else at + 10
            for t in range(at + 10, since + 61, 10):
                self.assertEqual(gate.observe(ready, prepared=True, started_at=identity, now=t), t == since + 60)

    def test_shared_slots_cannot_be_reused_before_exit_even_with_spare_ram(self):
        plan = policy.build_resource_plan(128 * policy.GIB, "steady", {})
        for first, second in (("usdb-chain", "usdb-chain-init"), ("snapshot-loader", "balance-history")):
            for state in policy.ACTIVE_CONTAINER_STATES:
                observed = {first: dict(state=state, memory=policy.MIB)}
                with self.assertRaisesRegex(ValueError, "cannot share"):
                    policy.check_concurrent_services(plan, observed, (second,))
                with self.assertRaisesRegex(ValueError, "cannot share"):
                    policy.check_concurrent_services(plan, {**observed, second: observed[first]})
                self.assertEqual(policy.check_concurrent_services(plan, observed, (first,)),
                                 plan.reserve_bytes + plan.limits[policy.SERVICE_MEMORY_KEYS[first]])
            for state in policy.INACTIVE_CONTAINER_STATES:
                policy.check_concurrent_services(plan, {first: dict(state=state)}, (second,))
        with self.assertRaisesRegex(ValueError, "exceed host"):
            policy.check_concurrent_services(replace(plan, host_memory_bytes=plan.reserve_bytes), {}, ("btc-node",))

    def test_unknown_stale_and_forbidden_starts_fail_closed(self):
        plan, overlap, *_ = schedule.preview(24 * GB, schedule.STAGED, NATIVE)
        for candidate, service in ((plan, "balance-history"), (overlap, "usdb-chain-init"),
                                   (overlap, "usdb-chain"), (overlap, "snapshot-loader"),
                                   (overlap, "script-registry-installer"), (overlap, "other")):
            with self.assertRaisesRegex(ValueError, "not permitted"):
                policy.check_concurrent_services(candidate, {}, (service,))
        for item in (None, {}, dict(state="removing"), dict(state="running", memory=True),
                     dict(state="paused", memory=0), dict(state="restarting", memory=17 * policy.GIB)):
            with self.assertRaises(ValueError):
                policy.check_concurrent_services(plan, {"btc-node": item}, ("btc-node",))


class StagedRuntimeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        r = self.runtime = RuntimeResources(Path(temporary.name))
        r.memory = 24 * GB
        r.core["history_validated"] = False
        r.containers.clear()
        stack = self.enterContext(r.patches())
        stack.enter_context(mock.patch.object(native.time, "monotonic", side_effect=lambda: r.tick))
        stack.enter_context(mock.patch.object(native.time, "sleep", side_effect=r.sleep))
        stack.enter_context(mock.patch.object(node, "_runtime_lifecycle_status", return_value=dict(state="ready")))
        stack.enter_context(mock.patch.object(node, "_print_startup_phase"))
        env = node._resource_policy_updates("auto", dict(NATIVE, USDB_BOOTSTRAP_SCHEDULE="staged",
            USDB_BITCOIN_IMAGE="bitcoin@sha256:1", USDB_SERVICES_IMAGE="services@sha256:2"))
        r.layout.node_env.write_text(node.upsert_env("", env))
        self.writes = []
        def helper(layout, script, args, **kwargs):
            if args[0] in {"native-start-data", "up-chain"}:
                self.assertTrue(r.core["tip_ready"])
                self.assertEqual(kwargs["staged_core"], r.containers["btc-node"]["started_at"])
                self.writes.append((args[0], r.tick))
            return r.helper(layout, script, args, **kwargs)
        node.run_helper.side_effect = helper

    def start(self, timeout=500):
        native.start_native_node(self.runtime.layout, sync_timeout_secs=timeout,
                                 output_to_stderr=False, progress_monitor=mock.Mock())

    def test_fresh_staged_rechecks_after_each_restart_and_never_waits_for_background(self):
        r = self.runtime
        r.core["tip_ready"] = False
        r.advance = lambda: r.core.update(tip_ready=r.tick >= 30, rpc_available=r.tick != 60)
        self.start()
        self.assertEqual(self.writes, [("native-start-data", 190), ("native-start-data", 260), ("up-chain", 260)])
        self.assertEqual([phase for action, phase in r.events if action == "start"], ["bitcoin", "overlap", "catchup"])
        self.assertEqual(node.read_env(r.layout.node_env)["USDB_RESOURCE_RUNTIME_BUDGET"], "core-catchup")
        self.assertFalse(r.core["history_validated"])
        self.assertFalse(node._read_resource_state(r.layout)["recover_services"])

    def test_budget_release_after_rpc_gaps_still_rechecks_new_core_before_writes(self):
        r = self.runtime
        r.ready = False
        def advance():
            r.core["rpc_available"] = r.tick not in {135, 145, 160}
            r.ready = r.tick >= 145
        r.advance = advance
        self.start()
        # An unavailable sample at 145 cannot release the budget. At 150 all
        # existing writers and Core are ready. The new Core then has its own gap.
        self.assertEqual(self.writes, [("native-start-data", 130), ("native-start-data", 225), ("up-chain", 225)])

    def test_budget_release_checks_process_identity_after_reading_consensus(self):
        r = self.runtime
        r.ready = False
        def advance():
            r.ready = r.tick >= 140
            r.core["rpc_available"] = r.tick != 135
        r.advance = advance
        def readiness(layout, helper, args, service):
            if r.tick == 140 and service == "usdb-indexer":
                r.containers["btc-node"]["started_at"] = "2026-10-16T00:00:00+00:00"
            return r.readiness(layout, helper, args, service)
        node._read_service_readiness.side_effect = readiness
        with self.assertRaisesRegex(ValueError, "timed out"):
            self.start(145)
        self.assertEqual(node.read_env(r.layout.node_env)["USDB_RESOURCE_PHASE"], "overlap")
        self.assertEqual(self.writes, [("native-start-data", 130)])

    def test_deferred_consensus_probe_is_not_reported_as_a_negative_result(self):
        self.runtime.core["tip_ready"] = False
        with self.assertRaisesRegex(ValueError, "timed out"):
            self.start(75)
        heartbeats = [call.args[1] for call in node._print_startup_phase.call_args_list
                      if call.args[0].startswith("native-")]
        self.assertTrue(heartbeats)
        for message in heartbeats:
            self.assertIn("services consensus ready=not sampled", message)
            self.assertNotIn("services consensus ready=False", message)

    def test_restart_after_core_stop_never_reuses_pre_restart_readiness(self):
        r = self.runtime
        r.crash = "down"
        with self.assertRaisesRegex(RuntimeError, "after down"):
            self.start()
        self.assertTrue(node._read_resource_state(r.layout)["pending"])
        r.core["tip_ready"] = False
        with self.assertRaisesRegex(ValueError, "timed out"):
            self.start(120)
        self.assertFalse(self.writes)
        r.core["tip_ready"] = True
        self.start()
        self.assertEqual(self.writes[0][1], 245)
        self.assertFalse(node._read_resource_state(r.layout)["pending"])

    def test_final_probe_can_defer_but_compose_errors_remain_fatal(self):
        attempts = []
        previous = node.run_helper.side_effect
        def race(layout, script, args, **kwargs):
            if args[0] == "native-start-data":
                attempts.append(self.runtime.tick)
                raise subprocess.CalledProcessError(75 if len(attempts) == 1 else 1, script)
            return previous(layout, script, args, **kwargs)
        node.run_helper.side_effect = race
        with self.assertRaises(subprocess.CalledProcessError):
            self.start()
        self.assertEqual(attempts, [130, 190])
        self.assertFalse(self.writes)

    def test_chain_tip_race_defers_for_a_full_new_window(self):
        attempts = []
        previous = node.run_helper.side_effect

        def race(layout, script, args, **kwargs):
            if args[0] == "up-chain":
                attempts.append(self.runtime.tick)
                if len(attempts) == 1:
                    raise subprocess.CalledProcessError(75, script)
            return previous(layout, script, args, **kwargs)

        node.run_helper.side_effect = race
        self.start()
        self.assertEqual(attempts[1] - attempts[0], 60)
        self.assertFalse(node._read_resource_state(self.runtime.layout)["recover_services"])

    def test_guard_rejects_missing_or_stale_process_identity(self):
        r = self.runtime
        env = node.read_env(r.layout.node_env)
        env.update(policy.build_resource_plan(r.memory, "overlap", env).environment())
        r.layout.node_env.write_text(node.upsert_env("", env))
        core = r.container("btc-node")
        with mock.patch.object(guard, "effective_memory_bytes", return_value=r.memory), \
                mock.patch.object(guard.subprocess, "run", return_value=mock.Mock(stdout="a"*64)), \
                mock.patch.object(node, "_inspect_resource_containers", return_value={"btc-node": core}):
            for identity in ("", "earlier", core["started_at"]):
                with mock.patch.dict(os.environ, USDB_STAGED_CORE_STARTED_AT=identity):
                    if identity == core["started_at"]:
                        guard.check_start(r.layout.node_env, ("balance-history", "usdb-indexer"))
                    else:
                        with self.assertRaisesRegex(ValueError, "fresh evidence"):
                            guard.check_start(r.layout.node_env, ("balance-history", "usdb-indexer"))


class KitTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.layout = native_kit(self.root)
        self.tools = self.layout.kit_root / "docker/scripts/tools"

    def cli(self, *options):
        return subprocess.run([sys.executable, "-B", str(self.tools / "usdb_node.py"), "--node-env",
                               str(self.layout.node_env), "resources", *options], capture_output=True,
                              text=True, timeout=10, cwd=self.root)

    def test_packaged_preview_never_mutates_configuration_or_connects_to_docker(self):
        args = ("--bootstrap-schedule", "staged", "--host-memory-gb", "24")
        result = self.cli(*args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Experimental budget only", result.stdout)
        self.assertFalse(self.layout.node_env.exists())
        self.layout.node_env.write_text(node.upsert_env("", dict(NATIVE, BTC_RPC_PASSWORD="private-fixture",
            USDB_RESOURCE_HOST_MEMORY_BYTES=str(40 * GB), USDB_RESOURCE_PHASE="steady",
            USDB_RESOURCE_POLICY_VERSION="2", USDB_RESOURCE_RUNTIME_BUDGET="compact")))
        original = self.layout.node_env.read_bytes()
        result = self.cli(*args, "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertTrue(report["preview_only"])
        self.assertEqual(report["tip_stable_seconds"], 60)
        self.assertEqual(report["preview_host_memory_bytes"], 24 * GB)
        self.assertEqual(report["phases"][0]["dbcache_mib"], 4096)
        self.assertNotIn("BH_MEMORY_LIMIT", report["phases"][0]["limits"])
        self.assertNotIn("private-fixture", result.stdout + result.stderr)
        for invalid in (("--host-memory-gb", "24"), (*args[:-1], "23"), (*args[:-1], "0"),
                        ("--bootstrap-schedule", "auto", "--host-memory-gb", "24")):
            failed = self.cli(*invalid, "--json")
            self.assertEqual(failed.returncode, 1)
            self.assertEqual(json.loads(failed.stdout)["outcome"], "error")
        self.assertEqual(self.layout.node_env.read_bytes(), original)
        self.assertFalse(node._resource_state_path(self.layout).exists())
        self.assertFalse((self.root / ".usdb-node-operation.lock").exists())

    def test_shell_rechecks_both_projects_before_start_and_rejects_unsafe_inputs(self):
        binary = install_docker_recorder(self.root / "bin")
        mock_guard_memory(binary, 32 * GB)
        calls = self.root / "docker-calls.jsonl"
        env = {**os.environ, "PATH": str(binary) + os.pathsep + os.environ["PATH"],
               "PYTHONDONTWRITEBYTECODE": "1", "NATIVE_DOCKER_CALLS": str(calls),
               "USDB_TESTNET_NODE_ENV": str(self.layout.node_env),
               "USDB_TESTNET_BUNDLE_DIR": str(self.layout.bundle_dir),
               "USDB_TESTNET_PROJECT_NAME": "isolated", "USDB_TESTNET_BITCOIN_PROJECT_NAME": "isolated-bitcoin"}
        for capacity, overrides, expected in (
                (32, {}, ""),
                (32, dict(NATIVE_INVENTORY_ERROR="1"), "Resource admission failed"),
                (32, dict(NATIVE_INVENTORY="[]"), "incomplete Docker"),
                (32, dict(BTC_DBCACHE_MB="99999"), "conflicting BTC_DBCACHE_MB"),
                (32, dict(NATIVE_INVENTORY=json.dumps([dict(State=dict(Status="restarting", ExitCode=0),
                     Config=dict(Image="btc", Labels={"com.docker.compose.service": "btc-node"}),
                     HostConfig=dict(Memory=0))])), "unbounded"),
                (64, {}, "effective host memory decreased")):
            plan = policy.build_resource_plan(capacity * GB, "bitcoin", NATIVE)
            self.layout.node_env.write_text(node.upsert_env("", {**NATIVE, **plan.environment()}))
            calls.write_text("")
            result = subprocess.run(["bash", str(self.tools / "run_testnet_runtime.sh"), "up-console"],
                                    capture_output=True, text=True, env={**env, **overrides}, timeout=10)
            commands = [json.loads(line) for line in calls.read_text().splitlines()]
            starts = [args for args in commands if "up" in args]
            if expected:
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(expected, result.stderr)
                self.assertFalse(starts)
            else:
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(len(starts), 1)
                self.assertEqual([cmd[-1] for cmd in commands[:commands.index(starts[0])] if cmd[0] == "ps"],
                                 ["label=com.docker.compose.project=isolated",
                                  "label=com.docker.compose.project=isolated-bitcoin"])

    def test_manual_skips_inventory_and_guard_rejects_missing_services(self):
        self.layout.node_env.write_text("USDB_RESOURCE_MODE=manual\n")
        with mock.patch.object(guard.subprocess, "run") as run:
            guard.check_start(self.layout.node_env, ("btc-node",))
            run.assert_not_called()
        self.layout.node_env.write_text("USDB_RESOURCE_MODE=auto\n")
        for services in ((), ("btc-node", "btc-node"), ("unknown",)):
            with self.assertRaisesRegex(ValueError, "invalid managed"):
                guard.check_start(self.layout.node_env, services)


if __name__ == "__main__":
    unittest.main()
