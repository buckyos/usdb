"""Dedicated deployment boundaries without creating users or touching host services."""

from contextlib import redirect_stdout
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "docker/scripts/tools"))
import node_background_services as background
import node_firewall as policy
import node_operator as operator
import node_monitor
import usdb_node as node
from common.background_services import BackgroundServicesFixture

BUNDLE = "usdb-testnet-v13"
RELEASE = BUNDLE + "-r2"


class OperatorTests(unittest.TestCase):
    def test_only_known_bootstrap_ordering_change_is_migrated(self):
        name = node.controller_unit_name(SimpleNamespace(bundle_id=BUNDLE))
        new = operator.templates(self.home, RELEASE)[name]
        old = new.replace(" docker.service local-fs.target remote-fs.target\n", " docker.service\n")
        self.assertNotEqual(old, new)
        path = self.units / name
        path.write_text(old)
        self.assertEqual(operator.changes(self.units, {name: new}), {path: new})
        path.write_text(old.replace("Restart=on-failure", "Restart=no"))
        with self.assertRaisesRegex(ValueError, "customized"):
            operator.changes(self.units, {name: new})

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.units = self.home / "units"
        self.units.mkdir()
        self.caller = SimpleNamespace(pw_name="admin", pw_dir=str(self.home), pw_uid=1001)
        self.account = SimpleNamespace(pw_name="usdb", pw_dir=str(self.home), pw_uid=1002, pw_gid=1002, pw_shell="/bin/bash")

    def test_journal_access_is_monitor_only_opt_in_preserved_and_reversible(self):
        name = f"usdb-node-monitor-{BUNDLE}.service"
        path = self.units / name
        line = operator.JOURNAL_LINE
        with mock.patch.object(operator, "UNIT_DIR", self.units), \
             mock.patch.dict(os.environ, USDB_SYSTEMD_UNIT_DIR=str(self.units)):
            original = operator.templates(self.home, RELEASE)
            enabled = operator.templates(self.home, RELEASE, "enable")
            self.assertFalse(any(line in content for content in original.values()))
            self.assertEqual([key for key in original if original[key] != enabled[key]], [name])
            self.assertEqual(enabled[name].replace(line, ""), original[name])
            for key, content in original.items():
                (self.units / key).write_text(content)
            self.assertEqual(operator.changes(self.units, enabled), {path: enabled[name]})
            path.write_text(enabled[name])
            self.assertEqual(operator.templates(self.home, RELEASE), enabled)
            upgraded = operator.templates(self.home, BUNDLE + "-r3")
            self.assertIn(line, operator.changes(self.units, upgraded)[path])
            layout = SimpleNamespace(bundle_id=BUNDLE, release_id=RELEASE,
                                     node_env=self.home / ".config/usdb" / BUNDLE / "node.env")
            context = node.ControllerInstallContext(launcher=self.home / ".local/bin/usdb-node",
                docker_launcher=Path("/usr/bin/docker"), service_user="usdb", home=self.home)
            self.assertEqual(operator.MARKER + node_monitor.render_unit(layout, node, context), enabled[name])
            with mock.patch.object(background, "_probe", return_value={"UnitFileState": "enabled"}):
                self.assertFalse(any(item["changed"] for item in background._plan(layout, node, context)))
            with mock.patch.object(node, "_privileged_command") as privileged:
                node_monitor.install(layout, node, context)
                privileged.assert_not_called()
            self.assertEqual(operator.changes(self.units, operator.templates(self.home, RELEASE, "disable")),
                             {path: original[name]})
            for extra in (" adm", "\n" + line.strip()):
                path.write_text(enabled[name].replace(line, line.strip() + extra + "\n"))
                with self.assertRaisesRegex(ValueError, "customized"):
                    operator.changes(self.units, original)
            path.write_text(enabled[name].removeprefix(operator.MARKER))
            self.assertFalse(operator.monitor_journal(path))
            with self.assertRaisesRegex(ValueError, "customized"):
                operator.changes(self.units, enabled)

    def test_missing_journal_group_blocks_only_an_explicit_grant_before_mutation(self):
        with mock.patch.object(operator, "UNIT_DIR", self.units), mock.patch.object(os, "access", return_value=True), \
             mock.patch.object(operator, "validate", return_value=self.home), \
             mock.patch.object(operator.grp, "getgrnam", side_effect=KeyError), mock.patch.object(subprocess, "run") as run:
            with self.assertRaisesRegex(ValueError, "Missing systemd-journal"):
                operator.prepare(self.account, RELEASE, True, "enable")
            run.assert_not_called()

    def test_selection_preserves_old_operator_even_with_only_a_pending_upgrade(self):
        self.assertEqual(operator.select(self.caller, self.home, {}), "usdb")
        directory = self.home / ".config/usdb/usdb-mainnet-v1"
        directory.mkdir(parents=True)
        for name in ("node.env", ".usdb-upgrade-pending.json"):
            entry = directory / name
            entry.symlink_to("absent")
            self.assertEqual(operator.select(self.caller, self.home, {}), "current")
            with self.assertRaisesRegex(ValueError, "Conflicting"):
                operator.select(self.caller, self.home, {"unit": ("usdb", False)})
            entry.unlink()
        with self.assertRaisesRegex(ValueError, "HOME"):
            operator.select(self.caller, self.home / "wrong", {})

    def test_service_owner_prevents_accidental_cross_account_install(self):
        name = "usdb-node-bootstrap-" + BUNDLE + ".service"
        path = self.units / name
        path.write_text("[Service]\nUser=root\n")
        with self.assertRaisesRegex(ValueError, "belong to root"):
            operator.select(self.caller, self.home, operator.ownership(self.units))
        path.write_text("[Service]\nUser=admin\n")
        self.assertEqual(operator.select(self.caller, self.home, operator.ownership(self.units)), "current")
        path.write_text("[Service]\nUser=admin\nUser=usdb\n")
        with self.assertRaisesRegex(ValueError, "Unknown service owner"):
            operator.ownership(self.units)
        path.unlink()
        path.symlink_to("/dev/null")
        with self.assertRaisesRegex(ValueError, "custom service"):
            operator.ownership(self.units)

    def test_unprivileged_identity_and_real_login_are_required(self):
        with mock.patch.dict(os.environ, USER="other", LOGNAME="other"), \
             mock.patch.object(os, "geteuid", return_value=1234), \
             mock.patch.object(node.pwd, "getpwuid", return_value=self.account) as lookup:
            self.assertEqual(node.default_docker_user(), "usdb")
            lookup.assert_called_once_with(1234)
        self.account.pw_uid = 0
        with self.assertRaisesRegex(ValueError, "unprivileged"):
            operator.validate(self.account)

    def test_no_automatic_docker_grant_to_unnamed_first_login(self):
        layout = SimpleNamespace(node_env=self.home / "node.env")
        with mock.patch.object(node, "default_docker_user", return_value="admin"), \
             mock.patch.object(operator, "configured", return_value=False), \
             mock.patch.object(node, "run_host_action") as host, \
             mock.patch("usdb_p2p.host_preflight_report", return_value="ok"), redirect_stdout(io.StringIO()):
            args = node.build_parser().parse_args(["prepare-host"])
            with self.assertRaisesRegex(ValueError, "sudo -iu usdb"):
                node._execute_command(layout, args)
            host.assert_not_called()
            for expected in ("usdb", "admin"):
                args = node.build_parser().parse_args(["host", "install"])
                node._execute_command(layout, args)
                self.assertEqual(host.call_args.kwargs["docker_user"], expected)
                layout.node_env.touch()

    def test_wrong_login_cannot_create_another_setup_or_operation_lock(self):
        unit = self.units / ("usdb-node-bootstrap-" + BUNDLE + ".service")
        unit.write_text(operator.MARKER + "[Service]\nUser=usdb\n")
        layout = SimpleNamespace(bundle_id=BUNDLE, node_env=self.home / ".config/usdb" / BUNDLE / "node.env")
        with mock.patch.object(node, "load_release_layout", return_value=layout), \
             mock.patch.object(operator.pwd, "getpwuid", return_value=self.caller), \
             mock.patch.dict(os.environ, HOME=str(self.home), USDB_SYSTEMD_UNIT_DIR=str(self.units)), \
             mock.patch.object(sys, "argv", ["usdb-node", "setup"]), mock.patch.object(sys, "stderr", io.StringIO()) as error:
            self.assertEqual(node.main(), 1)
            self.assertIn("sudo -iu usdb", error.getvalue())
            self.assertFalse(layout.node_env.parent.exists())
            with mock.patch.object(operator.pwd, "getpwuid", return_value=self.account):
                operator.require_operator(layout, unit)

    def test_dedicated_permissions_are_literal_and_parseable(self):
        rules = policy.service_rule_content(BUNDLE, "usdb")
        for line in rules.splitlines()[1:]:
            self.assertRegex(line, r"^usdb ALL=\(root\) NOPASSWD: NOSETENV: /usr/bin/systemctl "
                             r"(?:start --no-block|start|stop|restart|enable|disable(?: --now)?|reset-failed) "
                             r"usdb-node-(?:monitor|bootstrap)-usdb-testnet-v13\.service$")
        self.assertNotIn("daemon-reload", rules)
        for bundle, user in (("bad*", "usdb"), (BUNDLE, "admin")):
            with self.assertRaises(ValueError):
                policy.service_rule_content(bundle, user)
        if shutil.which("visudo"):
            path = self.home / "rules"
            path.write_text(rules)
            subprocess.run(["visudo", "-cf", str(path)], capture_output=True, check=True)

    def test_existing_usdb_services_do_not_trigger_host_changes(self):
        name = "usdb-node-bootstrap-" + BUNDLE + ".service"
        with mock.patch.object(operator, "ownership", return_value={name: ("usdb", False)}), \
             mock.patch.object(operator, "select", return_value="usdb"), \
             mock.patch.object(operator.pwd, "getpwnam", return_value=self.account), \
             mock.patch.object(operator, "prepare") as prepare, mock.patch.object(subprocess, "run") as run:
            operator.main(RELEASE, "no", False)
            with self.assertRaisesRegex(ValueError, "dedicated managed"):
                operator.main(RELEASE, "no", False, "enable")
            prepare.assert_not_called()
            run.assert_not_called()

    def test_declining_preparation_has_no_side_effects(self):
        with mock.patch.object(operator, "UNIT_DIR", self.units), mock.patch.object(os, "access", return_value=True), \
             mock.patch.object(operator, "validate", return_value=self.home), \
             mock.patch.object(background, "_probe", return_value={"LoadState": "not-found"}), \
             mock.patch.object(sys.stdin, "isatty", return_value=True), mock.patch("builtins.input", return_value="n"), \
             mock.patch.object(subprocess, "run") as run, mock.patch.object(policy, "install_rule") as install, \
             redirect_stdout(io.StringIO()) as out:
            with self.assertRaisesRegex(ValueError, "cancelled"):
                operator.prepare(self.account, RELEASE, False)
            self.assertIn("root-level", out.getvalue())
            run.assert_not_called()
            install.assert_not_called()
            self.assertEqual(list(self.units.iterdir()), [])

    def test_provisioning_does_not_start_services_or_replace_custom_templates(self):
        with mock.patch.object(operator, "UNIT_DIR", self.units), mock.patch.object(os, "access", return_value=True), \
             mock.patch.object(operator, "validate", return_value=self.home), \
             mock.patch.object(background, "_probe", return_value={"LoadState": "not-found"}), \
             mock.patch.object(subprocess, "run", side_effect=lambda cmd, **kw: SimpleNamespace(returncode=int("check" in cmd))) as run, \
             mock.patch.object(policy, "_validate_policy"), mock.patch.object(policy, "installed_rule"), \
             mock.patch.object(policy, "install_rule") as install, redirect_stdout(io.StringIO()):
            operator.prepare(self.account, RELEASE, True)
            install.assert_called_once_with(BUNDLE, "usdb", services=True)
            commands = [call.args[0] for call in run.call_args_list]
            self.assertEqual(commands[1][-3:], ["install", "--docker-user", "usdb"])
            self.assertEqual(commands[2][:3], ["/usr/sbin/runuser", "-u", "usdb"])
            self.assertEqual(commands[3], ["/usr/bin/systemctl", "daemon-reload"])
            self.assertFalse(any("start" in cmd or "enable" in cmd for cmd in commands[:4]))
            for cmd in commands[4:]:
                self.assertEqual(cmd[3:7], ["--", "/usr/bin/sudo", "-n", "-l"])
        self.assertEqual(len(operator.ownership(self.units)), 2)
        self.assertFalse((self.home / ".config").exists())
        expected = operator.templates(self.home, RELEASE)
        self.assertEqual(operator.changes(self.units, expected), {})
        updates = operator.changes(self.units, operator.templates(self.home, BUNDLE + "-r3"))
        self.assertEqual(len(updates), 1)
        monitor = next(iter(updates))
        self.assertIn("-monitor-", monitor.name)
        monitor.write_text(monitor.read_text() + "Also=other.service\n")
        with self.assertRaisesRegex(ValueError, "customized"):
            operator.changes(self.units, expected)

    def test_account_creation_and_systemd_failures_are_bounded(self):
        home = self.home / "usdb"
        with mock.patch.object(operator, "DEFAULT_HOME", home), mock.patch.object(operator, "UNIT_DIR", self.units), \
             mock.patch.object(os, "access", return_value=True), mock.patch.object(operator, "validate", return_value=home), \
             mock.patch.object(background, "_probe", return_value={"LoadState": "not-found"}), \
             mock.patch.object(operator.pwd, "getpwnam", return_value=self.account), \
             mock.patch.object(policy, "_validate_policy"), mock.patch.object(policy, "install_rule") as install, \
             mock.patch.object(subprocess, "run", side_effect=[SimpleNamespace(returncode=0), SimpleNamespace(returncode=0),
                               subprocess.CalledProcessError(1, ["docker", "info"])]) as run, redirect_stdout(io.StringIO()):
            with self.assertRaises(subprocess.CalledProcessError):
                operator.prepare(None, RELEASE, True)
            create = run.call_args_list[0].args[0]
            self.assertEqual(create, ["/usr/sbin/useradd", "--create-home", "--user-group", "--home-dir", str(home),
                                      "--shell", "/bin/bash", "usdb"])
            install.assert_not_called()
            self.assertEqual(list(self.units.iterdir()), [])

    def test_setup_and_runtime_need_only_delegated_systemctl_actions(self):
        with BackgroundServicesFixture() as f:
            for path in (f.unit, f.observer):
                path.write_text(operator.MARKER + path.read_text())
            original = f.unit.read_bytes(), f.observer.read_bytes()
            with self.assertRaisesRegex(ValueError, "external firewall"):
                node.set_firewall_mode(f.layout, "managed")
            self.assertIn("USDB_FIREWALL_MODE=external", f.layout.node_env.read_text())
            with mock.patch("node_network_switch.reconcile"), mock.patch("control_plane_monitor.prepare"):
                node.install_controller_unit(f.layout)
                node.start_controller_unit(f.layout)
                node.stop_controller_unit(f.layout)
                node.disable_controller_unit(f.layout)
            rules = policy.service_rule_content(f.layout.bundle_id, "usdb")
            for command in f.commands:
                self.assertIn("/usr/bin/" + " ".join(command) + "\n", rules)
            self.assertEqual(original, (f.unit.read_bytes(), f.observer.read_bytes()))
            self.assertGreaterEqual(len(f.commands), 6)


if __name__ == "__main__":
    unittest.main()
