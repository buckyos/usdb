"""Exercise Docker timing observations, stale RPCs and the terminal dashboard."""

import copy
import json
import io
from contextlib import redirect_stdout
from types import SimpleNamespace
from pathlib import Path
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "docker/scripts/tools"))
import usdb_node as NODE
from node_progress_render import render_node_progress
from common.node_progress import native_bootstrap_progress, progress_fixture, ready_miner_progress


class ProgressDisplayTests(unittest.TestCase):
    def test_startup_display_waits_for_a_normal_probe_before_warning(self):
        output = io.StringIO()
        with mock.patch.object(NODE, "_terminal_refresh_supported", return_value=True), \
                mock.patch.object(NODE.threading, "Thread") as worker:
            worker.return_value.is_alive.return_value = False
            with NODE.NodeProgressMonitor(mock.Mock(), enabled=True, output=output):
                pass
        worker.return_value.join.assert_called_once_with(timeout=25)
        self.assertNotIn("did not stop", output.getvalue())

    def test_invalid_resource_memory_is_reported_without_crashing_progress(self):
        for recorded_memory in (None, "not-a-number"):
            with self.subTest(recorded_memory=recorded_memory), progress_fixture({}) as layout:
                env = NODE.read_env(layout.node_env)
                if recorded_memory is None:
                    del env["USDB_RESOURCE_HOST_MEMORY_BYTES"]
                else:
                    env["USDB_RESOURCE_HOST_MEMORY_BYTES"] = recorded_memory
                layout.node_env.write_text(NODE.upsert_env("", env))
                report = NODE.collect_node_progress(layout)
                self.assertEqual(report["overall_state"], "BLOCKED")
                self.assertIn("USDB_RESOURCE_HOST_MEMORY_BYTES", report["resources"]["error"])
                self.assertNotIn("memory_limits", report["resources"])
                self.assertIn("Resources BLOCKED", " ".join(render_node_progress(report).split()))

    def test_resource_allocation_shows_budget_and_ceiling_separately_from_usage(self):
        report = native_bootstrap_progress()
        report["resources"] = dict(phase="catchup", runtime_budget="core-catchup",
            storage_profile="slow-disk", memory_percent="90", memory_limits={
                "BTC_MEMORY_LIMIT": 8 * 1024**3, "BH_MEMORY_LIMIT": 5 * 1024**3},
            system_reserve_bytes=2 * 1024**3, unallocated_bytes=300 * 1024**2)
        for width in (40, 120):
            rendered = render_node_progress(report, width=width)
            self.assertTrue(all(len(line) <= width for line in rendered.splitlines()))
            text = " ".join(rendered.split())
            self.assertIn("Resource allocation: core-catchup", text)
            self.assertIn("Container memory ceilings: Bitcoin 8.0GiB | BH 5.0GiB", text)
            self.assertIn("System reserve: 2.0GiB | Unallocated budget: 300.0MiB", text)

    def test_unfinished_progress_never_rounds_up_to_one_hundred_percent(self):
        for component_id, current, total in (("bitcoin", 967960, 967961),
                                             ("balance_history", 967950, 967951),
                                             ("usdb_indexer", 967950, 967951),
                                             ("snapshot", 99999999, 100000000)):
            component = NODE._component_progress(component_id, "SYNCING", "catching up", current=current, total=total)
            report = dict(components=[component], overall_state="SYNCING")
            original = copy.deepcopy(report)
            for details in (False, True):
                for width in (40, 120):
                    with self.subTest(component=component_id, details=details, width=width):
                        rendered = render_node_progress(report, details=details, width=width)
                        self.assertIn("99.99%", rendered)
                        self.assertNotIn("100.00%", rendered)
            self.assertEqual(report, original)
        # Completed counters may still await a separate verification/readiness check.
        component = NODE._component_progress("snapshot", "VERIFYING", "finishing checks", current=100, total=100)
        self.assertIn("100.00%", render_node_progress(dict(components=[component])))

    def test_ready_miner_with_optional_indexing_has_separate_action_and_work_groups(self):
        report = ready_miner_progress()
        original = copy.deepcopy(report)
        rendered = render_node_progress(report, unicode=True)
        self.assertIn("Node READY | Mining ACTIVE | Resources steady", rendered)
        attention, work, services, preparation = (rendered.index("◆ " + title) for title in
                                                  ("Attention", "Work in progress", "Node services", "Preparation"))
        self.assertTrue(attention < work < services < preparation)
        self.assertIn("Action: usdb-node controller install", rendered[attention:work])
        self.assertIn("Bitcoin txindex", rendered[work:services])
        self.assertIn("19.05%", rendered[work:services])
        self.assertIn("184,401 / 967,943", rendered[work:services])
        self.assertIn("WAITING_TXINDEX", rendered[work:services])
        self.assertNotIn("100.00%", rendered[services:])
        self.assertIn("uptime 00:03:04", rendered[services:preparation])
        self.assertIn("FIRST_NODE: acknowledged first node", rendered[services:preparation])
        self.assertIn("File: download complete", rendered[preparation:])
        self.assertIn("SHA-256: verified", rendered[preparation:])
        self.assertIn("Bitcoin background", rendered[preparation:])
        self.assertIn("Wallet transactions: unavailable", rendered)
        self.assertNotIn("Script registry", rendered)
        self.assertNotIn("Genesis:", rendered)
        self.assertNotIn("Latest block", rendered)
        expanded = render_node_progress(report, details=True)
        self.assertIn("Script registry", expanded)
        self.assertIn("Genesis: " + report["network"]["genesis_hash"], expanded)
        self.assertIn(report["components"][-1]["head"]["hash"], expanded)
        self.assertIn("Existing snapshot baseline reused; no file rescan needed", expanded)
        self.assertEqual(report, original)

    def test_native_foreground_readiness_is_distinct_from_background_and_balance_history(self):
        report = native_bootstrap_progress()
        original = copy.deepcopy(report)
        for details in (False, True):
            for width in (40, 80, 120):
                for unicode in (False, True):
                    with self.subTest(details=details, width=width, unicode=unicode):
                        rendered = render_node_progress(report, details=details, width=width, unicode=unicode)
                        self.assertTrue(all(len(line) <= width for line in rendered.splitlines()))
                        compact = " ".join(rendered.split())
                        self.assertIn("Bitcoin foreground READY", compact)
                        self.assertIn("Bitcoin background SYNCING", compact)
                        self.assertIn("Balance history SYNCING", compact)
                        self.assertIn("Bitcoin Core background validation is not complete", compact)
                        self.assertNotIn("Bitcoin history", compact)
        self.assertEqual(report, original)

    def test_pre_snapshot_ibd_and_legacy_bitcoin_keep_their_existing_labels(self):
        for label, phase, background in (("Bitcoin (IBD)", "pre_snapshot_ibd", {}), ("Bitcoin", "", None)):
            component = NODE._component_progress("bitcoin", "SYNCING", "ordinary block sync", current=100, total=200)
            component.update(label=label, progress_phase=phase)
            if background is not None:
                component["background_validation"] = dict(available=True, validated=False, height=None, target=935000)
            rendered = render_node_progress(dict(components=[component]))
            self.assertIn(label + " SYNCING", " ".join(rendered.split()))
            self.assertNotIn("Bitcoin foreground", rendered)
            self.assertNotIn("Foreground tip ready", rendered)

    def test_chain_wait_explains_active_bootstrap_but_keeps_raw_diagnostics(self):
        for phase, state, wording in (("importing", "IMPORTING", "importing the UTXO snapshot"),
                                      ("replaying", "SYNCING", "replaying blocks"),
                                      ("waiting_for_blocks", "SYNCING", "waiting for Bitcoin blocks or undo data"),
                                      ("verifying", "VERIFYING", "verifying the baseline")):
            with self.subTest(phase=phase):
                report = native_bootstrap_progress()
                bh = next(item for item in report["components"] if item["id"] == "balance_history")
                bh.update(state=state, progress_phase=phase)
                report["native_bootstrap"]["balance_history"]["phase"] = phase
                chain = report["components"][-1]
                chain.update(state="STARTING", detail="waiting for managed service startup; " + chain["detail"])
                original = copy.deepcopy(report)
                compact = " ".join(render_node_progress(report).split())
                self.assertIn("waiting for managed service startup; Waiting for balance-history baseline 963,800: " + wording, compact)
                self.assertIn("RPC starts after baseline verification and publication", compact)
                self.assertNotIn("Connection reset by peer", compact)
                expanded = " ".join(render_node_progress(report, details=True).split())
                self.assertIn("Readiness probe:", expanded)
                self.assertIn("Connection reset by peer", expanded)
                self.assertEqual(report, original)

    def test_chain_lists_core_observation_and_both_data_gates(self):
        import assumeutxo_node
        report = native_bootstrap_progress()
        chain = report["components"][-1]
        core = dict(error="Bitcoin RPC getblockchaininfo failed (timeout)", rpc_available=False)
        loader = dict(state="exited", exit_code=0)
        readiness = {"balance-history": (None, "Connection reset by peer"),
                     "usdb-indexer": (dict(consensus_ready=False, blockers=["UpstreamReadinessUnknown"]), None)}
        waits = assumeutxo_node._chain_wait_details(core, loader, readiness)
        self.assertEqual(len(waits), 3)
        chain.update(detail=waits[0], startup_wait_details=waits)
        original = copy.deepcopy(report)
        for details in (False, True):
            rendered = " ".join(render_node_progress(report, details=details).split())
            self.assertIn("Bitcoin Core readiness unknown: Bitcoin RPC getblockchaininfo failed (timeout)", rendered)
            self.assertIn("Waiting for balance-history baseline 963,800", rendered)
            self.assertIn("Waiting for usdb-indexer readiness: UpstreamReadinessUnknown", rendered)
            self.assertEqual("Connection reset by peer" in rendered, details)
        self.assertEqual(report, original)
        # A real chain failure must not be replaced by old startup explanations.
        chain.update(state="FAILED", detail="chain initialization failed")
        rendered = " ".join(render_node_progress(report).split())
        self.assertIn("chain initialization failed", rendered)
        self.assertNotIn("Startup requires", rendered)

    def test_indexer_wait_shows_upstream_baseline_and_remaining_blocks(self):
        report = native_bootstrap_progress()
        bootstrap = report["native_bootstrap"]["balance_history"]
        bootstrap["height"] = 936340
        original = copy.deepcopy(report)
        for width in (40, 80, 120):
            rendered = render_node_progress(report, width=width)
            self.assertTrue(all(len(line) <= width for line in rendered.splitlines()))
            compact = " ".join(rendered.split())
            self.assertIn("queryable baseline 963,800; indexing has not started", compact)
            self.assertIn("BH replay: 936,340 / 963,800; 27,460 blocks remaining", compact)
        self.assertEqual(report, original)
        bh = next(item for item in report["components"] if item["id"] == "balance_history")
        bootstrap.update(phase="verifying", height=963800)
        bh.update(state="VERIFYING", progress_phase="verifying")
        rendered = " ".join(render_node_progress(report).split())
        self.assertIn("0 blocks remaining", rendered)
        self.assertIn("BH baseline verification and publication are still required", rendered)
        self.assertIn("USDB indexer WAITING", rendered)

    def test_indexer_wait_does_not_reuse_stale_failed_or_prior_process_bh_heights(self):
        for change in ("failed", "stale", "expired", "old_process", "no_timestamp", "importing", "sealed"):
            with self.subTest(change=change):
                report = native_bootstrap_progress()
                bootstrap = report["native_bootstrap"]["balance_history"]
                bh = next(item for item in report["components"] if item["id"] == "balance_history")
                if change == "failed":
                    bh["state"] = "FAILED"
                elif change == "stale":
                    bh["last_observed_at"] = report["observed_at"]
                    bh.update(stale_age_secs=18, last_observed_state="SYNCING", latest_probe_detail="timeout")
                elif change == "expired":
                    bootstrap["observed_file_mtime"] -= 121
                elif change == "old_process":
                    bh["service_started_at"] = report["observed_at"]
                elif change == "no_timestamp":
                    bootstrap.pop("observed_file_mtime")
                elif change == "importing":
                    bh.update(state="IMPORTING", progress_phase="importing")
                    bootstrap["phase"] = "importing"
                else:
                    bootstrap["phase"] = "sealed"
                rendered = " ".join(render_node_progress(report).split())
                self.assertIn("queryable baseline 963,800", rendered)
                self.assertNotIn("BH replay:", rendered)
                if change == "importing":
                    self.assertIn("BH is importing the UTXO snapshot", rendered)

    def test_bootstrap_hint_never_masks_failed_stale_completed_or_unknown_observations(self):
        for change in ("failed", "unavailable", "old_process", "missing_timestamp", "sealed", "other_error", "other_gate", "chain_failed"):
            with self.subTest(change=change):
                report = native_bootstrap_progress()
                bh = next(item for item in report["components"] if item["id"] == "balance_history")
                chain = report["components"][-1]
                bootstrap = report["native_bootstrap"]["balance_history"]
                if change == "failed":
                    bh["state"] = "FAILED"
                elif change == "unavailable":
                    bh["observation_unavailable"] = True
                elif change == "old_process":
                    bootstrap["observed_file_mtime"] = 1
                elif change == "missing_timestamp":
                    bh.pop("service_started_at")
                elif change == "sealed":
                    bh["progress_phase"] = bootstrap["phase"] = "sealed"
                elif change == "other_error":
                    chain["detail"] = "Waiting for balance-history readiness: readiness RPC returned the wrong service identity"
                elif change == "other_gate":
                    chain["detail"] = "Waiting for Bitcoin readiness: Connection reset by peer"
                else:
                    chain["state"] = "FAILED"
                rendered = " ".join(render_node_progress(report).split())
                self.assertIn(chain["detail"], rendered)
                self.assertNotIn("RPC starts after baseline", rendered)

    def test_rendering_imports_without_node_runtime_and_performs_no_io(self):
        result = subprocess.run([sys.executable, "-c",
            "import sys; from node_progress_render import render_node_progress; "
            "assert 'usdb_node' not in sys.modules; "
            "sys.addaudithook(lambda event, args: (_ for _ in ()).throw(AssertionError(event)) "
            "if event.startswith(('open', 'socket.', 'subprocess.')) else None); "
            "print(render_node_progress(dict(components=[], overall_state='READY')))"],
            cwd=Path(NODE.__file__).parent, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Node READY", result.stdout)

    def test_narrow_display_keeps_actions_and_never_claims_index_readiness_from_height(self):
        report = ready_miner_progress()
        report["minting"].update(txindex_height=967943, txindex_synced=False)
        action = "usdb-node controller install --sync-timeout-secs 604800 --skip-pull"
        report["controller"]["actions"] = [action]
        for width in (40, 80, 120):
            for unicode in (False, True):
                with self.subTest(width=width, unicode=unicode):
                    rendered = render_node_progress(report, width=width, unicode=unicode)
                    self.assertTrue(all(len(line) <= width for line in rendered.splitlines()))
                    compact = " ".join(rendered.split())
                    self.assertIn(action, compact)
                    self.assertIn("Bitcoin txindex INDEXING", compact)
                    self.assertIn("Waiting for Core to report txindex synced=true", compact)
                    self.assertIn("ETA=-- (unavailable)", compact)
                    if not unicode:
                        self.assertTrue(rendered.isascii())
                        self.assertNotIn("\x1b", rendered)
        report["minting"].update(state="UNAVAILABLE", txindex_height=None, core_height=None)
        rendered = render_node_progress(report)
        self.assertNotIn("100.00%", rendered)
        self.assertIn("[!] Bitcoin txindex", " ".join(rendered.split()))

    def test_optional_failure_and_resource_errors_are_visible_without_changing_core_state(self):
        report = ready_miner_progress()
        report["resources"]["error"] = "Runtime memory exceeds the configured budget"
        report["minting"].update(state="BLOCKED_DISK", disk_free_bytes=10 * 1024**3,
                                disk_required_bytes=50 * 1024**3, guidance="Add capacity; retain existing indexes")
        rendered = render_node_progress(report)
        attention = rendered.split("== Attention")[1].split("== Work in progress")[0]
        self.assertIn("Runtime memory exceeds the configured budget", attention)
        self.assertIn("Add capacity; retain existing indexes", attention)
        self.assertIn("free 10.0GiB | reserve 50.0GiB", attention)
        self.assertIn("Node READY", rendered)
        self.assertEqual(report["overall_state"], "READY")

    def test_image_waits_require_proven_unstarted_containers_independently(self):
        created = dict(state="created", details_available=True, exit_code=0, container_error="",
                       oom_killed=False, restart_count=0, started_at=None)
        cases = [({}, True, True, True),
                 ({name: created for name in ("btc-node", "ord-server")}, True, True, True),
                 ({"btc-node": dict(state="running")}, True, False, True),
                 ({"ord-server": dict(state="running")}, True, True, False),
                 ({}, False, False, False)]
        for changes in (dict(state="running"), dict(state="exited", exit_code=0),
                        dict(state="exited", exit_code=1), dict(state="dead"),
                        dict(state="restarting"), dict(container_error="OCI startup failed"),
                        dict(oom_killed=True), dict(restart_count=1), dict(details_available=False),
                        dict(started_at="2026-10-09T00:00:00Z")):
            cases.append(({name: {**created, **changes} for name in ("btc-node", "ord-server")},
                          True, False, False))
        for services, available, core_wait, ord_wait in cases:
            with self.subTest(services=services, available=available):
                report = dict(overall_state="INSTALLING", components=[],
                    image_preparation=dict(phase="pulling"),
                    minting_startup=NODE._minting_startup_progress(services, observation_available=available),
                    minting=dict(enabled=True, state="UNAVAILABLE", backend_ready=False, transactions_enabled=False,
                                 guidance="Cannot establish current readiness"))
                original = copy.deepcopy(report)
                for details in (False, True):
                    rendered = " ".join(render_node_progress(report, details=details).split())
                    self.assertIn("Bitcoin txindex " + ("WAITING" if core_wait else "UNAVAILABLE"), rendered)
                    self.assertIn("Ord (optional) " + ("WAITING" if ord_wait else "UNAVAILABLE"), rendered)
                    self.assertEqual("== Attention" in rendered, not (core_wait and ord_wait))
                    if core_wait:
                        self.assertIn("Waiting for container images before Bitcoin Core startup", rendered)
                    if ord_wait:
                        self.assertIn("Waiting for container images before Ord supervisor startup", rendered)
                self.assertEqual(report, original)

    def test_image_waits_never_replace_fresh_observations_or_explicit_failures(self):
        for state in ("FAILED", "STOPPED", "BLOCKED_CONFIG", "BLOCKED_DISK", "UNAVAILABLE", "READY"):
            with self.subTest(state=state):
                report = dict(overall_state="INSTALLING", components=[], image_preparation=dict(phase="pulling"),
                    minting_startup=NODE._minting_startup_progress({}),
                    minting=dict(enabled=True, state=state, observed_at_ms=1000, guidance="Original diagnostic"))
                rendered = " ".join(render_node_progress(report, details=True).split())
                self.assertIn("Ord (optional) " + state, rendered)
                self.assertIn("Original diagnostic", rendered)
                self.assertNotIn("Waiting for container images", rendered)
        report["minting"] = dict(enabled=False, state="DISABLED")
        rendered = render_node_progress(report)
        self.assertNotIn("Ord (optional)", rendered)
        self.assertNotIn("Bitcoin txindex", rendered)

    def test_terminal_symbols_require_both_tty_and_unicode_encoding(self):
        with mock.patch.dict(NODE.os.environ, {"TERM": "xterm"}):
            for tty, encoding, supported in ((True, "utf-8", True), (True, "ascii", False),
                                              (False, "utf-8", False), (True, None, False)):
                stream = mock.Mock(encoding=encoding, isatty=mock.Mock(return_value=tty))
                self.assertEqual(NODE._progress_unicode_supported(stream), supported)

    def test_details_cli_and_json_keep_observations_unchanged(self):
        report = ready_miner_progress()
        for flags in (("--details",), ("--watch", "--details")):
            args = NODE.build_parser().parse_args(["status", *flags])
            with mock.patch.object(NODE, "print_progress_status", return_value=0) as progress:
                NODE._execute_command(object(), args)
            self.assertTrue(progress.call_args.kwargs["details"])
        for flag in ("--json", "--progress-json"):
            args = NODE.build_parser().parse_args(["status", flag, "--details"])
            with self.assertRaisesRegex(ValueError, "text display option"):
                NODE._execute_command(object(), args)
        output = io.StringIO()
        with mock.patch.object(NODE, "collect_node_progress", return_value=report), redirect_stdout(output):
            self.assertEqual(NODE.print_progress_status(object(), json_output=True, watch=False, refresh_secs=5), 0)
        self.assertEqual(json.loads(output.getvalue()), report)
        self.assertNotIn("\x1b", output.getvalue())

    def test_watch_closes_terminal_on_unexpected_observation_failure(self):
        with mock.patch.object(NODE, "collect_node_progress", side_effect=ValueError("test failure")), \
             mock.patch.object(NODE, "TerminalProgressDisplay") as display:
            with self.assertRaisesRegex(ValueError, "test failure"):
                NODE.print_progress_status(object(), json_output=False, watch=True, refresh_secs=5)
        display.return_value.close.assert_called_once()

    def test_network_identity_is_visible_without_chain_rpc(self):
        layout = SimpleNamespace(bundle_id="usdb-testnet-v0", network_identity={
            "chain_id": 202608250, "network_id": 202608250,
            "genesis_block_hash": "0x" + "ab" * 32, "btc_network_id": "btc-mainnet"})
        identity = NODE._status_network_identity(layout)
        report = dict(release_id="test", observed_at="now", overall_state="STARTING", components=[],
                      network=identity, node_role="full", checks={}, next_actions=[], operator_guidance=[],
                      up={"mode": "observe", "summary": "waiting"})
        output = io.StringIO()
        with redirect_stdout(output):
            NODE._print_node_status_report(report)
        for rendered in (output.getvalue(), NODE.render_node_progress(report, width=80, details=True)):
            self.assertIn("Network: usdb-testnet-v0 | Chain ID: 202608250 | Role: full", rendered)
            self.assertIn("Genesis: 0x" + "ab" * 32, rendered)
            self.assertIn("P2P network ID: 202608250 | Bitcoin source: btc-mainnet", rendered)
        self.assertEqual(identity["source"], "release_bundle")

    def test_up_watch_continues_through_ready_and_failure_until_detached(self):
        observations = [dict(release_id="test", observed_at="now", components=[], overall_state=state)
                        for state in ("SYNCING", "READY", "READY", "FAILED")]
        with mock.patch.object(NODE, "collect_node_progress", side_effect=[*observations, KeyboardInterrupt]), \
             mock.patch.object(NODE, "collect_node_status", return_value={"overall_state": "DEGRADED"}), \
             mock.patch.object(NODE, "TerminalProgressDisplay") as display, \
             mock.patch.object(NODE.time, "sleep"), \
             mock.patch.object(NODE, "stop_controller_unit") as stop, \
             mock.patch.object(NODE, "start_controller_unit") as start:
            result, code = NODE.follow_submitted_controller(object(), {})
        self.assertEqual(code, 0)
        self.assertEqual(result["outcome"], "controller_detached")
        self.assertEqual(display.return_value.render.call_count, 4)
        display.return_value.close.assert_called_once()
        start.assert_not_called()
        stop.assert_not_called()

    def test_genesis_milestone_renders_without_optional_range_metadata(self):
        component = NODE._component_progress("balance_history", "STARTING", "RPC unavailable")
        component["genesis_milestone"] = dict(height=963800, state="last observed available; RPC unavailable")
        report = dict(release_id="test", observed_at="now", overall_state="STARTING", components=[component])
        for fields in ({}, {"sync_start_height": 935000}, {"stable_lag_blocks": 10}):
            with self.subTest(fields=fields):
                rendered = NODE.render_node_progress({**report, "components": [{**component, **fields}]}, width=80)
                self.assertIn("Genesis 963800: last observed available; RPC unavailable", " ".join(rendered.split()))
                self.assertEqual("Blocks from" in rendered, "sync_start_height" in fields)
                self.assertEqual("confirmation blocks" in rendered, "stable_lag_blocks" in fields)

    def test_unknown_service_phase_keeps_indeterminate_progress_renderable(self):
        component = NODE._component_progress("balance_history", "IMPORTING", "waiting for progress")
        component["progress_phase"] = None
        report = dict(release_id="test", observed_at="now", overall_state="IMPORTING", components=[component])
        rendered = NODE.render_node_progress(report, width=80)
        self.assertIn("[RUN] Balance history IMPORTING", " ".join(rendered.split()))
        self.assertNotIn("[---", rendered)
        self.assertNotIn("0.00%", rendered)
        self.assertNotIn("Stage elapsed=", rendered)

    def test_optional_start_time_probe_is_bounded_and_cannot_block_readiness(self):
        container = {"ID": "a" * 64, "Service": "btc-node", "State": "running", "Health": "healthy"}
        outputs = [subprocess.CompletedProcess([], 0, json.dumps(container)),
                   subprocess.CompletedProcess([], 0, "")]
        with (
            mock.patch.object(NODE, "run_helper", side_effect=outputs),
            mock.patch.object(NODE.subprocess, "run", return_value=subprocess.CompletedProcess(
                [], 0, json.dumps({"started_at": "2026-09-08T04:00:00.000000000Z",
                                   "finished_at": "0001-01-01T00:00:00Z", "restart_count": 3,
                                   "oom_killed": True}) + '\n')) as inspect,
        ):
            services = NODE._collect_compose_services(mock.Mock(), include_started_at=True, command_timeout_secs=3)
        self.assertEqual(services["btc-node"]["started_at"], "2026-09-08T04:00:00.000000000Z")
        self.assertEqual(inspect.call_args.kwargs["timeout"], 3)
        self.assertIn("{{json .State.StartedAt}}", inspect.call_args.args[0][3])
        self.assertEqual(services["btc-node"]["state"], "running")
        self.assertEqual(services["btc-node"]["restart_count"], 3)
        self.assertTrue(services["btc-node"]["oom_killed"])
        self.assertTrue(services["btc-node"]["details_available"])
        for failure in (subprocess.TimeoutExpired("docker", 3), OSError("unavailable"),
                        subprocess.CalledProcessError(1, "docker")):
            with (
                self.subTest(failure=failure),
                mock.patch.object(NODE, "run_helper", side_effect=outputs),
                mock.patch.object(NODE.subprocess, "run", side_effect=failure),
            ):
                services = NODE._collect_compose_services(mock.Mock(), include_started_at=True)
                self.assertEqual(services["btc-node"]["state"], "running")
                self.assertNotIn("started_at", services["btc-node"])
                self.assertFalse(services["btc-node"]["details_available"])
                self.assertNotIn("oom_killed", services["btc-node"])

    def test_rolling_eta_is_visible_on_narrow_terminal_and_stale_rpc_hides_it(self):
        history = NODE.NodeProgressHistory()
        for seconds, current in [(0, 70), (15, 71), (30, 72)]:
            component = NODE._component_progress("bitcoin", "SYNCING", "long detail " * 40,
                                                 current=current, total=100)
            component.update(service_started_at="2026-09-08T04:00:00Z", service_elapsed_secs=7200 + seconds)
            report = {"release_id": "test", "observed_at": "now", "overall_state": "SYNCING", "components": [component]}
            result = history.apply(report, observed_monotonic=seconds)
        rendered = NODE.render_node_progress(result, width=80)
        timing_line = next(line for line in rendered.splitlines() if "Process elapsed=" in line)
        self.assertIn("02:00:30", timing_line)
        self.assertIn("ETA=~00:07:00", timing_line)
        self.assertLessEqual(len(timing_line), 80)
        self.assertEqual(result["overall_state"], report["overall_state"])
        self.assertNotIn("timing", report["components"][0])
        stale = NODE._component_progress("bitcoin", "STARTING", "RPC timeout")
        result = history.apply({**report, "components": [stale]}, observed_monotonic=35)
        self.assertIn("STALE", result["components"][0]["detail"])
        self.assertIsNone(result["components"][0]["timing"]["eta_secs"])
        self.assertIn("ETA=-- (unavailable)", NODE.render_node_progress(result))


if __name__ == "__main__":
    unittest.main()
