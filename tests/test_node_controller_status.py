"""Check actionable controller status independently of node runtime readiness."""

from contextlib import redirect_stdout
import fcntl
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "docker/scripts/tools"))
import usdb_node as NODE
import node_controller_status as CONTROLLER
from common.controller_status import ControllerStatusFixture


class ControllerStatusTests(unittest.TestCase):
    def test_startup_guidance_depends_on_live_controller_and_preserves_recovery(self):
        with ControllerStatusFixture() as f:
            for state in ("STARTING", "READY_TO_START", "SNAPSHOT_INCOMPLETE", "PREPARATION_REQUIRED"):
                for active in ("active", "activating", "reloading"):
                    f.properties.update(ActiveState=active)
                    report = f.report(state)
                    self.assertEqual(report["overall_state"], state)
                    self.assertEqual(report["up"]["mode"], "observe")
                    self.assertEqual(report["next_actions"], ["usdb-node status --watch", "usdb-node controller logs --follow"])
                f.properties.update(ActiveState="inactive")
                self.assertEqual(f.report(state)["next_actions"][0], "usdb-node up")
            for active in ("failed", "deactivating", "unknown"):
                f.properties.update(ActiveState=active)
                self.assertNotIn("usdb-node up", f.report("STARTING")["next_actions"])
            f.properties.update(ActiveState="active")
            self.assertIn("usdb-node doctor", f.report("DEGRADED")["next_actions"])
            self.assertIn("usdb-node up --activate-release", f.report("ACTIVATION_REQUIRED")["next_actions"])
            f.run.side_effect = subprocess.TimeoutExpired("systemctl", 5)
            self.assertEqual(f.report("STARTING")["next_actions"], ["usdb-node controller status"])

    def test_foreground_up_requires_a_live_lock_and_status_never_creates_one(self):
        with ControllerStatusFixture() as f:
            f.unit.unlink()
            lock = f.layout.node_env.parent / ".usdb-node-operation.lock"
            f.report("STARTING")
            self.assertFalse(lock.exists())
            with lock.open("w") as stream:
                stream.write('{"operation":"up"}')
                stream.flush()
                fcntl.flock(stream, fcntl.LOCK_EX)
                self.assertEqual(f.report("STARTING")["next_actions"], ["usdb-node status --watch", "usdb-node logs"])
            self.assertIn("usdb-node up", f.report("STARTING")["next_actions"])

    def test_autostart_notice_uses_read_only_evidence_and_keeps_installed_options(self):
        with ControllerStatusFixture() as fixture:
            fixture.write_unit(sync_timeout_secs=456, pull=False)
            before = fixture.unit.read_bytes(), fixture.layout.node_env.read_bytes()
            for active in ("active", "inactive"):
                fixture.properties.update(ActiveState=active, UnitFileState="disabled")
                notice = CONTROLLER.autostart_notice(CONTROLLER.inspect_controller(fixture.layout, node=NODE))
                self.assertEqual((notice["state"], notice["severity"]), ("DISABLED", "WARN"))
                self.assertIn("controller install --sync-timeout-secs 456 --skip-pull", notice["summary"])
            fixture.properties["DropInPaths"] = "/etc/systemd/system/controller.service.d/custom.conf"
            notice = CONTROLLER.autostart_notice(CONTROLLER.inspect_controller(fixture.layout, node=NODE))
            self.assertEqual(notice["state"], "REVIEW_REQUIRED")
            self.assertNotIn("controller install", notice["summary"])
            self.assertEqual(before, (fixture.unit.read_bytes(), fixture.layout.node_env.read_bytes()))

    def test_monitor_boot_policy_is_independent_and_disabled_is_visible_without_details(self):
        with ControllerStatusFixture() as f:
            f.write_unit(sync_timeout_secs=456, pull=False)
            f.monitor_properties["UnitFileState"] = "disabled"
            before = f.unit.read_bytes(), f.monitor_unit.read_bytes(), f.layout.node_env.read_bytes()
            item = CONTROLLER.inspect_controller(f.layout, node=NODE)
            notice = CONTROLLER.autostart_notice(item, command=("usdb-node", "--node-env", str(f.layout.node_env)))
            self.assertEqual((notice["state"], notice["severity"]), ("INCOMPLETE", "WARN"))
            self.assertIn("Monitor automatic startup after reboot is disabled", notice["summary"])
            self.assertIn("--node-env " + str(f.layout.node_env), notice["summary"])
            self.assertIn("controller install --sync-timeout-secs 456 --skip-pull", notice["summary"])
            base = dict(release_id="test", observed_at="now", overall_state="READY", components=[])
            with mock.patch.object(NODE, "_collect_node_progress", return_value=base):
                progress = NODE.collect_node_progress(f.layout)
            rendered = NODE.render_node_progress(progress)
            self.assertIn("Attention", rendered)
            self.assertIn("Monitor automatic startup after reboot is disabled", " ".join(rendered.split()))
            self.assertEqual(progress["overall_state"], "READY")
            self.assertEqual(before, (f.unit.read_bytes(), f.monitor_unit.read_bytes(), f.layout.node_env.read_bytes()))

    def test_monitor_missing_stale_custom_masked_and_opted_out_have_distinct_guidance(self):
        with ControllerStatusFixture() as f:
            f.monitor_unit.unlink()
            self.assertEqual(CONTROLLER.autostart_notice(CONTROLLER.inspect_controller(f.layout, node=NODE))["state"], "INCOMPLETE")
            f.write_unit()
            f.monitor_unit.write_text(f.monitor_unit.read_text().replace("r26", "r25"))
            self.assertEqual(CONTROLLER.autostart_notice(CONTROLLER.inspect_controller(f.layout, node=NODE))["state"], "UPDATE_REQUIRED")
            f.monitor_unit.write_text(f.monitor_unit.read_text() + "\n[Service]\nMemoryMax=1G\n")
            f.properties["UnitFileState"] = "disabled"
            report = f.report()
            self.assertEqual(report["checks"]["controller"]["startup"]["state"], "REVIEW_REQUIRED")
            self.assertNotIn("controller install", " ".join(report["next_actions"] + report["operator_guidance"]))
            f.properties.update(ActiveState="failed", Result="exit-code", ExecMainCode="1", ExecMainStatus="1")
            failed = f.report()
            self.assertEqual(failed["checks"]["controller"]["display_state"], "failed")
            self.assertIn("usdb-node controller logs --follow", failed["next_actions"])
            f.properties["UnitFileState"] = "enabled"
            f.write_unit()
            f.monitor_properties["UnitFileState"] = "masked"
            self.assertEqual(CONTROLLER.autostart_notice(CONTROLLER.inspect_controller(f.layout, node=NODE))["state"], "REVIEW_REQUIRED")
            f.layout.node_env.write_text(f.layout.node_env.read_text() + "USDB_MONITOR_ENABLED=0\n")
            f.run.reset_mock()
            notice = CONTROLLER.autostart_notice(CONTROLLER.inspect_controller(f.layout, node=NODE))
            self.assertEqual(notice["state"], "ENABLED")
            self.assertIn("intentionally disabled", notice["summary"])
            f.run.assert_called_once()

    def test_custom_controller_never_recommends_install_over_a_missing_monitor(self):
        with ControllerStatusFixture() as f:
            f.properties["DropInPaths"] = "/etc/systemd/system/custom.conf"
            f.monitor_unit.unlink()
            notice = CONTROLLER.autostart_notice(CONTROLLER.inspect_controller(f.layout, node=NODE))
            self.assertEqual(notice["state"], "REVIEW_REQUIRED")
            self.assertNotIn("controller install", notice["summary"])

    def test_monitor_probe_failure_and_stopped_runtime_do_not_change_node_readiness(self):
        with ControllerStatusFixture() as f:
            def timeout(command, **kwargs):
                if command[-1] == f.monitor_unit.name:
                    raise subprocess.TimeoutExpired("systemctl", 5)
                return f.probe(command, **kwargs)
            f.run.side_effect = timeout
            report = f.report()
            self.assertEqual(report["overall_state"], "READY")
            self.assertEqual(report["checks"]["controller"]["startup"]["state"], "UNAVAILABLE")
            f.run.side_effect = f.probe
            f.monitor_properties.update(ActiveState="inactive", SubState="dead")
            report = f.report()
            self.assertEqual(report["overall_state"], "READY")
            self.assertTrue(report["checks"]["controller"]["startup_warning"])
            self.assertIn("monitor is stopped", " ".join(report["operator_guidance"]))
            self.assertIn("usdb-node up", " ".join(report["operator_guidance"]))

    def test_standard_launcher_is_recognized_without_user_bin_in_path(self):
        with ControllerStatusFixture() as fixture:
            stable = fixture.root / ".local/bin/usdb-node"
            stable.parent.mkdir(parents=True)
            stable.symlink_to(fixture.launcher)
            fixture.launcher = stable
            fixture.write_unit()
            with mock.patch.dict(os.environ, {"USDB_NODE_LAUNCHER": ""}), \
                 mock.patch.object(Path, "home", return_value=fixture.root), \
                 mock.patch.object(NODE.shutil, "which", side_effect=lambda command:
                                   str(fixture.docker) if command == "docker" else None):
                report = fixture.report()
            self.assertEqual(report["checks"]["controller"]["configuration_state"], "current")
            self.assertEqual(report["next_actions"], [])

    def test_progress_distinguishes_historical_manual_exit_from_real_failure(self):
        for exit_status, expected in (("2", "idle"), ("1", "failed")):
            with self.subTest(exit_status=exit_status), ControllerStatusFixture() as fixture:
                fixture.properties.update(ActiveState="failed", Result="exit-code", ExecMainCode="1", ExecMainStatus=exit_status)
                base = dict(release_id="test", observed_at="now", overall_state="READY",
                            components=[], controller_state="failed")
                with mock.patch.object(NODE, "_collect_node_progress", return_value=base):
                    progress = NODE.collect_node_progress(fixture.layout)
                rendered = NODE.render_node_progress(progress)
                self.assertIn("controller=" + expected, rendered)
                if exit_status == "2":
                    self.assertNotIn("systemd=failed", rendered)
                else:
                    self.assertIn("systemd=failed | last exit=1", rendered)
                self.assertIn("systemd=failed | last exit=" + exit_status,
                              NODE.render_node_progress(progress, details=True))
                self.assertEqual(progress["overall_state"], "READY")
                self.assertEqual(progress["controller_state"], "failed")
                self.assertEqual(progress["controller"]["action_required"], exit_status == "1")

    def test_waiting_for_seed_is_actionable_in_progress_and_lifecycle_status(self):
        for active, result, code, status in (("failed", "exit-code", "1", "2"), ("inactive", "success", "1", "0")):
            with self.subTest(active=active), ControllerStatusFixture() as fixture:
                fixture.properties.update(ActiveState=active, Result=result, ExecMainCode=code, ExecMainStatus=status)
                for overall in ("WAITING", "SYNCING", "STARTING"):
                    progress = fixture.progress(overall)
                    controller = progress["controller"]
                    self.assertEqual(controller["display_state"], "waiting_for_seed")
                    self.assertEqual(controller["runtime_state"], active)
                    self.assertEqual(controller["exit_status"], int(status))
                    self.assertEqual(progress["overall_state"], overall)
                    rendered = NODE.render_node_progress(progress)
                    self.assertIn("controller=waiting_for_seed", rendered)
                    self.assertIn("== Attention", rendered)
                    self.assertIn("Action: usdb-node peers add ENODE", rendered)
                    self.assertIn("Action: usdb-node peers status --watch", rendered)
                    self.assertNotIn("systemd=", rendered)
                    self.assertNotIn("controller logs", rendered)
                    self.assertIn(f"systemd={active} | last exit={status}", NODE.render_node_progress(progress, details=True))
                report = fixture.report("AWAITING_PEERS", checks={
                    "runtime": {"state": "ready"},
                    "network_membership": {"state": "WAITING", "reason": "SEED_REQUIRED"},
                })
                self.assertEqual(report["checks"]["controller"]["display_state"], "waiting_for_seed")
                self.assertEqual(report["up"], {"mode": "manual", "summary": "Startup completed; add a seed to join the network."})
                self.assertIn("usdb-node peers add ENODE", report["next_actions"])

    def test_seed_wait_does_not_hide_real_controller_failures_or_unreliable_probes(self):
        with ControllerStatusFixture() as fixture:
            fixture.properties.update(ActiveState="failed", Result="exit-code", ExecMainCode="1", ExecMainStatus="1")
            progress = fixture.progress()
            self.assertEqual(progress["controller"]["display_state"], "failed")
            self.assertIn("systemd=failed | last exit=1", NODE.render_node_progress(progress))
            self.assertEqual(progress["controller"]["actions"], ["usdb-node controller logs --follow"])
            fixture.properties["ExecMainStatus"] = "2"
            for fields in ({"observation_unavailable": True}, {"last_observed_at": "earlier"},
                           {"state": "BLOCKED"}, {"state": "STARTING"}):
                with self.subTest(fields=fields):
                    self.assertEqual(fixture.progress(**fields)["controller"]["display_state"], "manual_action")
            for overall in ("BLOCKED", "FAILED", "DEGRADED"):
                self.assertEqual(fixture.progress(overall)["controller"]["display_state"], "manual_action")
            fixture.properties["DropInPaths"] = "/etc/systemd/system/custom.conf"
            self.assertEqual(fixture.progress()["controller"]["display_state"], "review_required")

    def test_progress_keeps_controller_probe_failure_actionable(self):
        with ControllerStatusFixture() as fixture:
            fixture.run.side_effect = subprocess.TimeoutExpired("systemctl", 5)
            base = dict(release_id="test", observed_at="now", overall_state="READY", components=[])
            with mock.patch.object(NODE, "_collect_node_progress", return_value=base) as collect:
                progress = NODE.collect_node_progress(fixture.layout)
            collect.assert_called_once_with(fixture.layout, controller_state="unavailable")
            self.assertEqual(fixture.run.call_count, 2)
            rendered = NODE.render_node_progress(progress)
            self.assertIn("controller=unavailable", rendered)
            self.assertIn("Action: usdb-node controller status", rendered)
            self.assertEqual(progress["overall_state"], "READY")

    def test_completed_controller_is_visible_without_downgrading_ready_node(self):
        with ControllerStatusFixture() as fixture:
            report = fixture.report()
            item = report["checks"]["controller"]
            self.assertEqual(item["configuration_state"], "current")
            self.assertEqual(item["display_state"], "idle")
            self.assertEqual(item["autostart"], "enabled")
            self.assertEqual(report["overall_state"], "READY")
            self.assertEqual(report["next_actions"], [])
            output = io.StringIO()
            with redirect_stdout(output):
                NODE._print_node_status_report(report)
            self.assertIn("Controller     IDLE", output.getvalue())
            self.assertIn("automatic startup after reboot is enabled", output.getvalue())
            self.assertEqual(json.loads(json.dumps(report))["checks"]["controller"], item)
            self.assertEqual(fixture.run.call_args.kwargs["timeout"], 5)

    def test_same_launcher_retargets_release_without_requiring_unit_install(self):
        with ControllerStatusFixture() as fixture:
            before = fixture.unit.read_bytes()
            fixture.launcher.unlink()
            for release in ("r25", "r26"):
                target = fixture.root / release / "usdb-node"
                target.parent.mkdir()
                target.write_text("#!/bin/sh\n")
                target.chmod(0o755)
                fixture.launcher.symlink_to(target)
                fixture.layout.release_id = release
                self.assertEqual(fixture.report()["checks"]["controller"]["configuration_state"], "current")
                fixture.launcher.unlink()
            self.assertEqual(fixture.unit.read_bytes(), before)

    def test_old_template_or_pinned_launcher_requires_update_preserving_options(self):
        with ControllerStatusFixture() as fixture:
            fixture.write_unit(sync_timeout_secs=123, pull=False)
            original = fixture.unit.read_text()
            for old in (original.replace("RestartSec=30s", "RestartSec=1s"),
                        original.replace(str(fixture.launcher), str(fixture.root / "r25/usdb-node")),
                        original.replace(str(fixture.layout.node_env), str(fixture.root / "old/node.env"))):
                with self.subTest(unit=old):
                    fixture.unit.write_text(old)
                    report = fixture.report("STARTING")
                    item = report["checks"]["controller"]
                    self.assertEqual(item["configuration_state"], "update_required")
                    self.assertTrue(item["action_required"])
                    self.assertEqual(report["next_actions"][0], "usdb-node controller install --sync-timeout-secs 123 --skip-pull")
                    self.assertEqual(fixture.unit.read_text(), old)

    def test_custom_timeout_and_pull_are_not_template_drift(self):
        with ControllerStatusFixture() as fixture:
            fixture.write_unit(sync_timeout_secs=123, pull=False)
            report = fixture.report()
            self.assertEqual(report["checks"]["controller"]["configuration_state"], "current")
            self.assertEqual(report["next_actions"], [])

    def test_missing_controller_keeps_remaining_monitor_probe_read_only(self):
        with ControllerStatusFixture() as fixture:
            fixture.unit.unlink()
            for overall in ("STARTING", "READY_TO_START", "PREPARATION_REQUIRED", "ACTIVATION_REQUIRED"):
                with self.subTest(overall=overall):
                    report = fixture.report(overall)
                    self.assertEqual(report["checks"]["controller"]["display_state"], "missing")
                    self.assertEqual(report["next_actions"][0], "usdb-node controller install")
                    self.assertEqual(report["overall_state"], overall)
            ready = fixture.report()
            self.assertEqual(ready["next_actions"], [])
            self.assertIn("foreground", " ".join(ready["operator_guidance"]))
            self.assertTrue(all(call.args[0][-1] == fixture.monitor_unit.name for call in fixture.run.call_args_list))

    def test_disabled_autostart_is_explicit_and_restoration_is_optional(self):
        with ControllerStatusFixture() as fixture:
            fixture.write_unit(sync_timeout_secs=456, pull=False)
            fixture.properties["UnitFileState"] = "disabled"
            for active in ("active", "inactive"):
                fixture.properties["ActiveState"] = active
                report = fixture.report()
                self.assertEqual(report["checks"]["controller"]["autostart"], "disabled")
                self.assertIn("is disabled", report["checks"]["controller"]["summary"])
                self.assertEqual(report["next_actions"], [])
                self.assertIn("If reboot recovery is intended", " ".join(report["operator_guidance"]))
                self.assertIn("otherwise leave it disabled", " ".join(report["operator_guidance"]))
                self.assertIn("--sync-timeout-secs 456 --skip-pull", " ".join(report["operator_guidance"]))

    def test_exit_two_for_peers_is_manual_action_not_reinstall_or_crash(self):
        with ControllerStatusFixture() as fixture:
            fixture.properties.update(ActiveState="failed", Result="exit-code", ExecMainCode="1", ExecMainStatus="2")
            report = fixture.report("AWAITING_PEERS")
            self.assertEqual(report["checks"]["controller"]["display_state"], "manual_action")
            self.assertTrue(report["checks"]["controller"]["action_required"])
            self.assertEqual(report["checks"]["controller"]["actions"], report["next_actions"])
            self.assertEqual(report["next_actions"], NODE.STATUS_RECOVERY["AWAITING_PEERS"]["next_actions"])
            self.assertEqual(fixture.report()["next_actions"], [])
            fixture.properties["ExecMainStatus"] = "1"
            failed = fixture.report()
            self.assertEqual(failed["overall_state"], "READY")
            self.assertEqual(failed["checks"]["controller"]["display_state"], "failed")
            self.assertEqual(failed["next_actions"], ["usdb-node controller logs --follow"])

    def test_probe_failures_never_hide_runtime_status_or_leak_raw_errors(self):
        for failure in (OSError("secret in raw error"), subprocess.TimeoutExpired("secret", 5),
                        subprocess.CompletedProcess([], 1, "secret", "secret"),
                        subprocess.CompletedProcess([], 0, "ActiveState=active\n", "")):
            with self.subTest(failure=failure), ControllerStatusFixture() as fixture:
                fixture.run.side_effect = failure if isinstance(failure, Exception) else None
                fixture.run.return_value = failure
                report = fixture.report()
                self.assertEqual(report["overall_state"], "READY")
                self.assertEqual(report["checks"]["controller"]["display_state"], "unavailable")
                self.assertNotIn("secret", json.dumps(report))
                self.assertEqual(report["next_actions"], ["usdb-node controller status"])

    def test_dropins_masking_and_unrecognized_commands_require_review(self):
        with ControllerStatusFixture() as fixture:
            original = fixture.unit.read_text()
            variants = [("dropin", {"DropInPaths": "/etc/systemd/system/example.d/custom.conf"}),
                        ("masked", {"LoadState": "masked", "UnitFileState": "masked"}),
                        ("command", {}), ("owner", {}), ("extra_setting", {}), ("extra_environment", {})]
            for name, properties in variants:
                with self.subTest(name=name):
                    fixture.properties.update(DropInPaths="", LoadState="loaded", UnitFileState="enabled")
                    fixture.properties.update(properties)
                    content = original
                    if name == "command":
                        content = content.replace("controller run", "controller run --unknown=secret")
                    if name == "owner":
                        content = content.replace("\nUser=", "\nUser=other-")
                    if name == "extra_setting":
                        content = content.replace("\nType=simple", "\nType=simple\nNice=5")
                    if name == "extra_environment":
                        content = content.replace("\nType=simple", "\nType=simple\nEnvironment=EXTRA=secret")
                    fixture.unit.write_text(content)
                    report = fixture.report()
                    self.assertEqual(report["checks"]["controller"]["display_state"], "review_required")
                    self.assertEqual(report["next_actions"], ["usdb-node controller status"])
                    self.assertNotIn("secret", json.dumps(report))

    def test_reload_needed_is_actionable_even_when_disk_template_matches(self):
        with ControllerStatusFixture() as fixture:
            fixture.properties["NeedDaemonReload"] = "yes"
            report = fixture.report()
            self.assertEqual(report["checks"]["controller"]["display_state"], "update_required")
            self.assertEqual(report["next_actions"], ["usdb-node controller install"])


if __name__ == "__main__":
    unittest.main()
