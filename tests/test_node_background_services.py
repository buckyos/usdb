"""Upgrade reconciliation must not skip ready nodes or overwrite operator policy."""

from contextlib import redirect_stdout
import errno
import io
from itertools import repeat
import json
from pathlib import Path
import subprocess
import sys
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "docker/scripts/tools"))
import node_background_services as SERVICES
import usdb_node as NODE
from common.background_services import BackgroundServicesFixture


class BackgroundServicesTests(unittest.TestCase):
    def test_mount_order_upgrade_preserves_disabled_controller(self):
        with BackgroundServicesFixture() as f:
            template = f.unit.read_text()
            f.unit.write_text(template.replace(" docker.service local-fs.target remote-fs.target\n", " docker.service\n"))
            f.states[f.unit.name].update(UnitFileState="disabled")
            self.assertEqual(NODE.ensure_background_services(f.layout)["controller_autostart"], "disabled")
            self.assertEqual(f.unit.read_text(), template)
            self.assertNotIn(["systemctl", "enable", f.unit.name], f.commands)

    def test_down_and_disable_cover_current_and_legacy_observers_in_either_order(self):
        import control_plane_monitor as console
        for installed in ("current", "legacy", "both"):
            for disable_first in (False, True):
                with self.subTest(installed=installed, disable_first=disable_first), BackgroundServicesFixture() as f:
                    observers = [f.observer] if installed != "legacy" else []
                    if installed != "current":
                        old = f.unit.with_name(console.legacy_unit_name(f.layout))
                        old.write_text(console.legacy_render_unit(f.layout, NODE, f.context))
                        f.states[old.name] = {**f.properties, "FragmentPath": str(old)}
                        observers.append(old)
                    if installed == "legacy":
                        f.remove_observer()
                    for unit in (f.unit, *observers):
                        f.states[unit.name].update(ActiveState="active", SubState="running", UnitFileState="enabled")
                    contents = {unit: unit.read_bytes() for unit in (f.unit, *observers)}
                    if disable_first:
                        NODE.disable_controller_unit(f.layout)
                    NODE.down_node(f.layout, keep_bitcoin=False)
                    if not disable_first:
                        # down stops processes without silently changing reboot policy.
                        self.assertTrue(all(f.states[unit.name]["UnitFileState"] == "enabled" for unit in observers))
                        NODE.disable_controller_unit(f.layout)
                    for unit in (f.unit, *observers):
                        self.assertEqual(f.states[unit.name]["ActiveState"], "inactive")
                        self.assertEqual(f.states[unit.name]["UnitFileState"], "disabled")
                        self.assertEqual(unit.read_bytes(), contents[unit])
                    for unit in observers:
                        self.assertIn(["systemctl", "stop", unit.name], f.commands)
                        self.assertIn(["systemctl", "disable", unit.name], f.commands)
                    f.helper.assert_has_calls([
                        mock.call(f.layout, "run_testnet_runtime.sh", ["down"]),
                        mock.call(f.layout, "run_testnet_bitcoin.sh", ["down"]),
                    ])
                    self.assertFalse(any("start" in command or "restart" in command for command in f.commands))

    def test_legacy_console_observer_migrates_without_duplicate_collectors(self):
        import control_plane_monitor as console
        for autostart in ("enabled", "disabled"):
            with self.subTest(autostart=autostart), BackgroundServicesFixture() as f:
                old = f.unit.with_name(console.legacy_unit_name(f.layout))
                old.write_text(console.legacy_render_unit(f.layout, NODE, f.context))
                f.states[old.name] = {**f.properties, "FragmentPath": str(old), "UnitFileState": autostart,
                                      "ActiveState": "active", "SubState": "running", "MainPID": "100"}
                f.unit.write_text(f.unit.read_text().replace("Wants=network-online.target docker.service\n",
                                  "Wants=network-online.target docker.service " + old.name + "\n"))
                f.remove_observer()
                result = NODE.ensure_background_services(f.layout)
                self.assertEqual(result["monitor"], "running")
                self.assertEqual(result["monitor_autostart"], autostart)
                stopped = f.commands.index(["systemctl", "disable", "--now", old.name])
                started = f.commands.index(["systemctl", "start", f.observer.name])
                self.assertLess(stopped, started)
                self.assertNotIn("Requires=docker", f.observer.read_text())
                self.assertNotIn("usdb-console-monitor-", f.unit.read_text())

    def test_custom_legacy_observer_prevents_any_migration_writes(self):
        import control_plane_monitor as console
        with BackgroundServicesFixture() as f:
            old = f.unit.with_name(console.legacy_unit_name(f.layout))
            old.write_text(console.legacy_render_unit(f.layout, NODE, f.context) + "\n[Service]\nNice=5\n")
            f.layout.release_id = "r27"
            with self.assertRaisesRegex(ValueError, "legacy.*customized"):
                NODE.ensure_background_services(f.layout)
            self.assertEqual(f.commands, [])

    def test_disabled_monitor_is_not_started_by_up_or_upgrade(self):
        with BackgroundServicesFixture() as f:
            f.layout.node_env.write_text("USDB_MONITOR_ENABLED=0\nUSDB_FIREWALL_MODE=external\n")
            f.layout.release_id = "r27"
            result = NODE.ensure_background_services(f.layout)
            self.assertEqual(result["monitor"], "disabled")
            self.assertFalse(any("start" in command or "restart" in command for command in f.commands))
            self.assertEqual(f.states[f.observer.name]["UnitFileState"], "disabled")
            snapshot = json.loads((f.layout.node_env.parent / "console/node-progress.json").read_text())
            self.assertEqual(snapshot["monitor"]["state"], "disabled")
            self.assertFalse(snapshot["observation_available"])

    def test_process_without_initialized_database_is_not_reported_ready(self):
        with BackgroundServicesFixture() as f:
            SERVICES.monitor.initialized_process.return_value = False
            with self.assertRaisesRegex(ValueError, "event database has not initialized"):
                NODE.ensure_background_services(f.layout)
            self.assertAlmostEqual(f.elapsed, SERVICES.PROCESS_RELEASE_WAIT_SECS)

    def test_ready_up_repairs_legacy_units_and_keeps_installed_options(self):
        with BackgroundServicesFixture() as f:
            f.write_unit(sync_timeout_secs=123, pull=False)
            f.unit.write_text(f.unit.read_text().replace(" docker.service " + f.observer.name, " docker.service"))
            f.remove_observer()
            with mock.patch.object(NODE, "collect_node_status", return_value={"overall_state": "READY"}), \
                    mock.patch.object(NODE, "start_controller_unit") as start, \
                    mock.patch.object(NODE, "activate_release") as activate:
                result, code = NODE.submit_up_to_controller(f.layout, dry_run=False, allow_activation=False)
            self.assertEqual((code, result["outcome"]), (0, "ready"))
            self.assertEqual(result["background_services"]["monitor"], "running")
            self.assertIn("--sync-timeout-secs 123 --skip-pull", f.unit.read_text())
            self.assertNotIn("usdb-console-monitor-", f.unit.read_text())
            self.assertIn(["systemctl", "enable", f.observer.name], f.commands)
            self.assertNotIn(["systemctl", "enable", f.unit.name], f.commands)
            f.helper.assert_called_once_with(f.layout, "run_testnet_runtime.sh", ["up-console"], output_to_stderr=True)
            start.assert_not_called()
            activate.assert_not_called()

    def test_existing_disabled_services_stay_disabled_and_new_observer_inherits_policy(self):
        for missing in (False, True):
            with self.subTest(missing=missing), BackgroundServicesFixture() as f:
                for state in f.states.values():
                    state["UnitFileState"] = "disabled"
                if missing:
                    f.remove_observer()
                result = NODE.ensure_background_services(f.layout)
                self.assertEqual(result["controller_autostart"], "disabled")
                self.assertEqual(result["monitor_autostart"], "disabled")
                self.assertFalse(any("enable" in command or "disable" in command for command in f.commands))
                self.assertEqual(result["monitor"], "running")

    def test_repeated_up_does_not_restart_current_running_observer(self):
        with BackgroundServicesFixture() as f:
            NODE.ensure_background_services(f.layout)
            f.commands.clear()
            result = NODE.ensure_background_services(f.layout)
            self.assertEqual(result["actions"], [])
            self.assertEqual(f.commands, [])

    def test_upgrade_restarts_only_observer_to_load_new_release(self):
        with BackgroundServicesFixture() as f:
            f.running_observer()
            f.layout.release_id = "r27"
            original = f.unit.read_text()
            result = NODE.ensure_background_services(f.layout)
            self.assertEqual(f.unit.read_text(), original)
            self.assertIn("USDB_NODE_MONITOR_RELEASE=r27", f.observer.read_text())
            self.assertEqual(result["actions"], ["install:" + f.observer.name, "restart:" + f.observer.name])
            self.assertFalse(any(command[-1] == f.unit.name for command in f.commands))
            f.commands.clear()
            NODE.ensure_background_services(f.layout)
            self.assertEqual(f.commands, [])

    def test_unit_already_refreshed_does_not_hide_running_old_process(self):
        with BackgroundServicesFixture() as f:
            f.running_observer(release="r25")
            result = NODE.ensure_background_services(f.layout)
            self.assertEqual(result["actions"], ["restart:" + f.observer.name])
            self.assertNotIn("SECRET", json.dumps(result))

    def test_activating_observer_joins_start_job_instead_of_false_ready(self):
        with BackgroundServicesFixture() as f:
            f.states[f.observer.name].update(ActiveState="activating", SubState="start")
            result = NODE.ensure_background_services(f.layout)
            self.assertEqual(result["monitor"], "running")
            self.assertIn(["systemctl", "start", f.observer.name], f.commands)

    def test_unreadable_process_stamp_is_actionable_and_not_exported(self):
        with BackgroundServicesFixture() as f:
            f.running_observer()
            (f.proc / "321/environ").unlink()
            (f.proc / "321/environ").mkdir()
            with self.assertRaisesRegex(ValueError, "check access to its /proc"):
                NODE.ensure_background_services(f.layout)
            self.assertEqual(f.commands, [])

    def test_first_start_waits_for_process_permissions_without_restarting(self):
        with BackgroundServicesFixture() as f:
            f.process_read_errors([PermissionError(errno.EACCES, "SECRET"),
                                   PermissionError(errno.EPERM, "SECRET")])
            result = NODE.ensure_background_services(f.layout)
            self.assertEqual(result["monitor"], "running")
            self.assertEqual(result["actions"], ["start:" + f.observer.name])
            self.assertEqual(len(f.waits), 2)
            self.assertNotIn("SECRET", json.dumps(result))

    def test_existing_observer_with_transient_permission_error_is_not_restarted(self):
        with BackgroundServicesFixture() as f:
            f.running_observer()
            f.process_read_errors([PermissionError(errno.EACCES, "SECRET")])
            result = NODE.ensure_background_services(f.layout)
            self.assertEqual(result["actions"], [])
            self.assertEqual(f.commands, [])
            self.assertEqual(len(f.waits), 1)

    def test_disappearing_process_is_reprobed_and_replacement_pid_is_verified(self):
        for error in (FileNotFoundError(errno.ENOENT, "gone"), ProcessLookupError(errno.ESRCH, "gone")):
            with self.subTest(error=type(error).__name__), BackgroundServicesFixture() as f:
                f.running_observer()
                f.process_read_errors([error])
                f.on_wait = lambda: f.running_observer(pid=322)
                result = NODE.ensure_background_services(f.layout)
                self.assertEqual(result["monitor"], "running")
                self.assertEqual(f.commands, [])
                self.assertEqual(len(f.waits), 1)
                self.assertEqual(SERVICES._running_release.call_args.args[1]["MainPID"], "322")

    def test_persistent_permission_failure_is_bounded_and_reports_safe_diagnostics(self):
        with BackgroundServicesFixture() as f:
            f.running_observer()
            f.process_read_errors(repeat(PermissionError(errno.EACCES, "SECRET")))
            with self.assertRaisesRegex(ValueError, "verification timed out after 5s") as caught:
                NODE.ensure_background_services(f.layout)
            self.assertIn("PID 321: PermissionError (errno=13)", str(caught.exception))
            self.assertNotIn("SECRET", str(caught.exception))
            self.assertAlmostEqual(f.elapsed, SERVICES.PROCESS_RELEASE_WAIT_SECS)
            self.assertEqual(f.commands, [])
            for call in f.run.call_args_list:
                self.assertGreater(call.kwargs["timeout"], 0)
                self.assertLessEqual(call.kwargs["timeout"], SERVICES.PROCESS_RELEASE_WAIT_SECS)

    def test_start_waits_for_pid_and_release_stamp_publication(self):
        for missing in ("pid", "stamp"):
            with self.subTest(missing=missing), BackgroundServicesFixture() as f:
                def starting():
                    if missing == "pid":
                        f.states[f.observer.name]["MainPID"] = "0"
                    else:
                        (f.proc / "321/environ").write_bytes(b"UNRELATED=SECRET\0")

                f.on_start = starting
                f.on_wait = f.running_observer
                result = NODE.ensure_background_services(f.layout)
                self.assertEqual(result["monitor"], "running")
                self.assertEqual(len(f.waits), 1)
                self.assertEqual(result["actions"], ["start:" + f.observer.name])

    def test_failed_or_wrong_release_after_start_is_not_accepted(self):
        for failure in ("failed", "old_release"):
            with self.subTest(failure=failure), BackgroundServicesFixture() as f:
                def starting():
                    if failure == "failed":
                        f.states[f.observer.name].update(ActiveState="failed", SubState="failed", MainPID="0")
                    else:
                        f.running_observer(release="r25")

                f.on_start = starting
                message = "did not reach running" if failure == "failed" else "not running the selected release"
                with self.assertRaisesRegex(ValueError, message):
                    NODE.ensure_background_services(f.layout)
                self.assertEqual(f.waits, [])
                self.assertFalse(any(command[-1] == f.unit.name for command in f.commands))

    def test_missing_stamp_after_start_times_out_without_continuing_startup(self):
        with BackgroundServicesFixture() as f:
            f.on_start = lambda: (f.proc / "321/environ").write_bytes(b"UNRELATED=SECRET\0")
            with mock.patch.object(NODE, "collect_node_status", return_value={"overall_state": "READY"}), \
                    mock.patch.object(NODE, "start_controller_unit") as start:
                with self.assertRaisesRegex(ValueError, "running process has no release stamp yet"):
                    NODE.submit_up_to_controller(f.layout, dry_run=False, allow_activation=False)
            self.assertAlmostEqual(f.elapsed, SERVICES.PROCESS_RELEASE_WAIT_SECS)
            start.assert_not_called()
            f.helper.assert_not_called()

    def test_systemd_override_appearing_during_retry_still_requires_review(self):
        with BackgroundServicesFixture() as f:
            f.running_observer()
            f.process_read_errors([PermissionError(errno.EACCES, "SECRET")])
            f.on_wait = lambda: f.states[f.observer.name].update(DropInPaths="/etc/systemd/system/custom.conf")
            with self.assertRaisesRegex(ValueError, "override.*manual review"):
                NODE.ensure_background_services(f.layout)
            self.assertEqual(len(f.waits), 1)
            self.assertEqual(f.commands, [])

    def test_invalid_process_environment_is_not_retried_or_exposed(self):
        for data in (b"USDB_NODE_MONITOR_RELEASE=SECRET\xff\0", b"SECRET" * (128 * 1024)):
            with self.subTest(size=len(data)), BackgroundServicesFixture() as f:
                f.running_observer()
                (f.proc / "321/environ").write_bytes(data)
                with self.assertRaisesRegex(ValueError, "could not verify") as caught:
                    NODE.ensure_background_services(f.layout)
                self.assertNotIn("SECRET", str(caught.exception))
                self.assertEqual(f.waits, [])
                self.assertEqual(f.commands, [])

    def test_legacy_unstamped_observer_is_recognized(self):
        with BackgroundServicesFixture() as f:
            f.observer.write_text("\n".join(line for line in f.observer.read_text().splitlines()
                                           if "USDB_NODE_MONITOR_RELEASE=" not in line) + "\n")
            NODE.ensure_background_services(f.layout)
            self.assertIn("USDB_NODE_MONITOR_RELEASE=", f.observer.read_text())

    def test_both_units_are_reviewed_before_any_write(self):
        variants = {
            "extra": lambda text: text + "\n[Service]\nNice=5\n",
            "edited": lambda text: text.replace("RestartSec=", "RestartSec=999"),
            "path": lambda text: text.replace(str("node.env"), "another.env"),
            "command": lambda text: text.replace("ExecStart=", "ExecStart=/unrecognized "),
        }
        for target in ("unit", "observer"):
            for name, change in variants.items():
                with self.subTest(target=target, name=name), BackgroundServicesFixture() as f:
                    unit = getattr(f, target)
                    unit.write_text(change(unit.read_text()))
                    original = unit.read_text()
                    f.layout.release_id = "r27"
                    with self.assertRaisesRegex(ValueError, "manual|review"):
                        NODE.ensure_background_services(f.layout)
                    self.assertEqual(unit.read_text(), original)
                    self.assertEqual(f.commands, [])

    def test_systemd_overrides_and_masks_are_never_overwritten(self):
        for target in ("unit", "observer"):
            for properties in ({"DropInPaths": "/etc/systemd/system/custom.conf"},
                               {"UnitFileState": "masked", "LoadState": "masked"},
                               {"FragmentPath": "/usr/lib/systemd/system/custom.service"},
                               {"UnitFileState": "enabled-runtime"}):
                with self.subTest(target=target, properties=properties), BackgroundServicesFixture() as f:
                    f.states[getattr(f, target).name].update(properties)
                    with self.assertRaisesRegex(ValueError, "review"):
                        NODE.ensure_background_services(f.layout)
                    self.assertEqual(f.commands, [])

    def test_missing_observer_with_dropin_is_not_auto_installed(self):
        with BackgroundServicesFixture() as f:
            f.remove_observer()
            f.states[f.observer.name]["DropInPaths"] = "/etc/systemd/system/observer.d/custom.conf"
            with self.assertRaisesRegex(ValueError, "override"):
                NODE.ensure_background_services(f.layout)
            self.assertFalse(f.observer.exists())
            self.assertEqual(f.commands, [])

    def test_symlinked_or_missing_bootstrap_requires_explicit_operator_action(self):
        for target in (None, "/dev/null"):
            with self.subTest(target=target), BackgroundServicesFixture() as f:
                f.unit.unlink()
                if target:
                    f.unit.symlink_to(target)
                with self.assertRaisesRegex(ValueError, "review|foreground"):
                    NODE.ensure_background_services(f.layout)
                self.assertEqual(f.commands, [])

    def test_probe_failure_leaves_both_units_unchanged(self):
        with BackgroundServicesFixture() as f:
            f.run.side_effect = subprocess.TimeoutExpired("systemctl", 5)
            with self.assertRaisesRegex(ValueError, "observation unavailable"):
                NODE.ensure_background_services(f.layout)
            self.assertEqual(f.commands, [])

    def test_sudo_failure_does_not_report_ready(self):
        with BackgroundServicesFixture() as f:
            f.remove_observer()
            f.privileged.side_effect = subprocess.CalledProcessError(1, "sudo")
            with mock.patch.object(NODE, "collect_node_status", return_value={"overall_state": "READY"}), \
                    mock.patch.object(NODE, "start_controller_unit") as start:
                with self.assertRaisesRegex(ValueError, "sudo.*retry usdb-node up"):
                    NODE.submit_up_to_controller(f.layout, dry_run=False, allow_activation=False)
            start.assert_not_called()
            f.helper.assert_not_called()

    def test_systemd_start_acknowledgement_without_running_process_is_not_success(self):
        with BackgroundServicesFixture() as f:
            f.privileged.return_value = subprocess.CompletedProcess([], 0)
            f.privileged.side_effect = None
            with self.assertRaisesRegex(ValueError, "did not reach running"):
                NODE.ensure_background_services(f.layout)

    def test_reload_only_does_not_enable_or_reinstall_units(self):
        with BackgroundServicesFixture() as f:
            f.states[f.observer.name].update(NeedDaemonReload="yes", ActiveState="active", SubState="running")
            NODE.ensure_background_services(f.layout)
            self.assertIn(["systemctl", "daemon-reload"], f.commands)
            self.assertIn(["systemctl", "restart", f.observer.name], f.commands)
            self.assertFalse(any(command[0] == "install" or "enable" in command for command in f.commands))

    def test_dry_run_and_foreground_never_install_systemd_services(self):
        with BackgroundServicesFixture() as f:
            with mock.patch.object(NODE, "collect_node_status", return_value={"overall_state": "READY"}), \
                    mock.patch.object(NODE, "ensure_background_services", side_effect=AssertionError("systemd")):
                NODE.submit_up_to_controller(f.layout, dry_run=True, allow_activation=False)
                NODE.up_node(f.layout, dry_run=False, allow_activation=False,
                             sync_timeout_secs=60, pull=True, json_output=False)
            self.assertEqual(f.commands, [])

    def test_activation_required_is_not_bypassed_by_background_repair(self):
        with BackgroundServicesFixture() as f:
            f.remove_observer()
            with mock.patch.object(NODE, "collect_node_status", return_value={"overall_state": "ACTIVATION_REQUIRED"}):
                result, code = NODE.submit_up_to_controller(f.layout, dry_run=False, allow_activation=False)
            self.assertEqual((code, result["outcome"]), (1, "manual_action_required"))
            self.assertEqual(f.commands, [])

    def test_json_failure_remains_machine_readable(self):
        with BackgroundServicesFixture() as f:
            f.remove_observer()
            f.privileged.side_effect = subprocess.CalledProcessError(1, "sudo")
            output = io.StringIO()
            with mock.patch.object(sys, "argv", ["usdb-node", "up", "--json"]), \
                    mock.patch.object(NODE, "load_release_layout", return_value=f.layout), \
                    mock.patch.object(NODE, "collect_node_status", return_value={"overall_state": "READY"}), \
                    redirect_stdout(output):
                code = NODE.main()
            self.assertEqual(code, 1)
            self.assertEqual(json.loads(output.getvalue())["outcome"], "error")


if __name__ == "__main__":
    unittest.main()
