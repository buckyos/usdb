"""Select the operator before publishing a release. Only the verified installer runs provisioning."""

from __future__ import annotations

import grp
import os
from pathlib import Path
import pwd
import re
import subprocess
import sys
import tempfile
from types import SimpleNamespace

UNIT_DIR = Path("/etc/systemd/system")
MARKER = "# USDB dedicated operator v1\n"
BUNDLE = r"usdb-(?:testnet|mainnet)-v[0-9]+"
UNIT = re.compile(rf"(?:usdb-node-(?:bootstrap|monitor)|usdb-console-monitor)-({BUNDLE})\.service")
TOOLS = Path(__file__).resolve().parent
OPERATOR = "usdb"
DEFAULT_HOME = Path("/home/usdb")
SYSTEM_PATH = "/usr/sbin:/usr/bin:/sbin:/bin"
JOURNAL_LINE = "SupplementaryGroups=systemd-journal\n"


def configured(home: Path) -> bool:
    """Recognize pending upgrades and dangling configurations. Propagate read errors."""
    root = home / ".config/usdb"
    try:
        entries = list(root.iterdir())
    except FileNotFoundError:
        return False
    for directory in entries:
        if re.fullmatch(BUNDLE, directory.name):
            for name in ("node.env", ".usdb-upgrade-pending.json"):
                try:
                    (directory / name).lstat()
                    return True
                except FileNotFoundError:
                    continue
    return False


def ownership(directory: Path) -> dict:
    """Only trust unambiguous unit owners. Never source another user's node.env."""
    units = {}
    if not directory.exists():
        return units
    for path in directory.iterdir():
        if not UNIT.fullmatch(path.name):
            continue
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 65536 or path.with_suffix(".service.d").exists():
            raise ValueError(f"Review custom service {path} before installation")
        content = path.read_text()
        users = re.findall(r"^\s*User\s*=\s*([a-zA-Z_][\w.-]*)\s*$", content, re.M)
        if len(users) != 1 or len(re.findall(r"^\s*User\s*=", content, re.M)) != 1:
            raise ValueError(f"Unknown service owner for {path}")
        units[path.name] = (users[0], content.startswith(MARKER))
    return units


def select(account, home, units):
    """Preserve an established operator. Never infer a migration from the caller's HOME."""
    if home != Path(account.pw_dir):
        raise ValueError("HOME differs from the effective account. Use a login shell for the original operator.")
    owners = {owner for owner, _ in units.values()}
    if configured(home):
        owners.add(account.pw_name)
    if len(owners) > 1:
        raise ValueError("Conflicting USDB operators: " + ", ".join(sorted(owners)) + ". Review the original deployments.")
    if owners and OPERATOR not in owners:
        owner = next(iter(owners))
        if owner != account.pw_name:
            raise ValueError(f"Existing USDB services belong to {owner}. Re-run as {owner} with --operator current.")
        return "current"
    return OPERATOR


def validate(account):
    home = Path(account.pw_dir)
    if (account.pw_name != OPERATOR or account.pw_uid == 0 or account.pw_gid == 0
            or account.pw_shell not in {"/bin/bash", "/bin/sh", "/usr/bin/bash", "/usr/bin/sh"}
            or not home.is_absolute() or home == Path("/")
            or not re.fullmatch(r"/[a-zA-Z0-9_./-]+", str(home)) or home.resolve() != home
            or not home.is_dir() or home.stat().st_uid != account.pw_uid or home.stat().st_mode & 0o022):
        raise ValueError("Expected an unprivileged usdb account with a private, owned home directory")
    return home


def managed(path):
    if path.is_symlink() or not path.is_file():
        return False
    with path.open("rb") as stream:
        return stream.read(len(MARKER)) == MARKER.encode()


def require_operator(layout, controller):
    """Reject wrong-account setup before even creating the configuration lock."""
    if not managed(controller):
        return
    account = pwd.getpwuid(os.geteuid())
    home = Path(account.pw_dir)
    expected = home / ".config/usdb" / layout.bundle_id / "node.env"
    if (account.pw_name != OPERATOR or account.pw_uid == 0 or Path.home() != home
            or layout.node_env != expected or (expected.exists() and expected.stat().st_uid != account.pw_uid)):
        raise ValueError(f"Dedicated service {controller.name} requires the usdb login and its standard node.env. "
                         "Use sudo -iu usdb and verify configuration ownership.")


def monitor_journal(path):
    """Only carry forward an explicit choice in a dedicated service."""
    return (managed(path) and path.stat().st_size <= 65536
            and ("\nUser=usdb\n" + JOURNAL_LINE) in path.read_text())


def templates(home, release, journal="preserve"):
    """Render exactly the same units as setup. No node configuration is created here."""
    import node_monitor
    import usdb_node as node
    bundle = release.rsplit("-r", 1)[0]
    layout = SimpleNamespace(bundle_id=bundle, release_id=release, node_env=home / ".config/usdb" / bundle / "node.env")
    context = node.ControllerInstallContext(launcher=home / ".local/bin/usdb-node",
        docker_launcher=Path("/usr/bin/docker"), service_user=OPERATOR, home=home)
    if journal not in ("preserve", "enable", "disable"):
        raise ValueError("Expected --monitor-journal enable or disable")
    enabled = monitor_journal(UNIT_DIR / node_monitor.unit_name(layout)) if journal == "preserve" else journal == "enable"
    return {
        node.controller_unit_name(layout): MARKER + node.render_controller_unit(layout, **vars(context)),
        node_monitor.unit_name(layout): MARKER + node_monitor.render_unit(layout, node, context, journal=enabled),
    }


def changes(directory, expected):
    """Only migrate known mount ordering, monitor release and journal options."""
    updates = {}
    for name, content in expected.items():
        path = directory / name
        if path.is_symlink():
            raise ValueError(f"Refusing to replace linked unit {path}")
        if path.exists():
            previous = path.read_text()
            if content == previous:
                continue
            stamp = rf'(?m)^Environment="USDB_NODE_MONITOR_RELEASE={BUNDLE}-r[0-9]+"$'
            old_bootstrap = (name.startswith("usdb-node-bootstrap-") and
                             previous == content.replace(" docker.service local-fs.target remote-fs.target\n", " docker.service\n"))
            old_monitor = False
            if name.startswith("usdb-node-monitor-"):
                base = re.sub(stamp, "", content).replace(JOURNAL_LINE, "")
                opted_in = base.replace("\nUser=usdb\n", "\nUser=usdb\n" + JOURNAL_LINE)
                old_monitor = re.sub(stamp, "", previous) in (base, opted_in)
            if not old_bootstrap and not old_monitor:
                raise ValueError(f"Refusing to replace customized service {path}")
        updates[path] = content
    return updates


def prepare(account, release, approved, journal="preserve"):
    """Run as an administrator, from a private verified kit outside the operator home."""
    import node_background_services as background
    import node_firewall as policy
    bundle = release.rsplit("-r", 1)[0]
    home = validate(account) if account else DEFAULT_HOME
    if account is None and (home.exists() or home.is_symlink()):
        raise ValueError("Unowned /home/usdb already exists. Review its contents before creating usdb.")
    for program in ("/usr/bin/sudo", "/usr/sbin/visudo", "/usr/sbin/runuser"):
        if not os.access(program, os.X_OK):
            raise ValueError(f"Install the host prerequisite {program} before continuing")
    expected = templates(home, release, journal)
    if journal == "enable":
        try:
            grp.getgrnam("systemd-journal")
        except KeyError:
            raise ValueError("Missing systemd-journal group, cannot enable monitor journal access") from None
        if not os.access("/usr/bin/journalctl", os.X_OK):
            raise ValueError("Missing /usr/bin/journalctl, cannot enable monitor journal access")
        print("The monitor service and its child processes will be able to read the full system journal.")
    elif journal == "disable":
        print("Remove the monitor service supplementary journal group. Account groups will not change.")
    updates = changes(UNIT_DIR, expected)
    for name in expected:
        path = UNIT_DIR / name
        state = background._probe(path)
        if (path.exists() and state["LoadState"] != "loaded") or (not path.exists() and state["LoadState"] != "not-found"):
            raise ValueError(f"Inconsistent systemd state for {name}. Review it before installation.")
    print(f"Dedicated operator: usdb (UID {account.pw_uid if account else 'assigned on creation'}, HOME {home})")
    print("Data root: selected separately during setup. No existing data will be moved.")
    print("Prepare host dependencies as needed and grant usdb Docker access (root-level host control).")
    print(f"Authorize only systemctl lifecycle commands for {', '.join(expected)} via sudoers.")
    print("No sudo group, remote login, node startup or autostart will be added by the installer.", flush=True)
    if not approved:
        approved = sys.stdin.isatty() and input("Proceed with host preparation for usdb? [y/N] ").strip().lower() in {"y", "yes"}
    if not approved:
        raise ValueError("Host preparation cancelled. For unattended provisioning review and pass --yes-prepare-usdb.")
    policy._validate_policy()
    if account:
        policy.installed_rule(bundle, account.pw_uid, services=True)
    if account is None:
        subprocess.run(["/usr/sbin/useradd", "--create-home", "--user-group", "--home-dir", str(home),
                        "--shell", "/bin/bash", OPERATOR], check=True)
        account = pwd.getpwnam(OPERATOR)
        if validate(account) != home:
            raise ValueError("Unexpected home for newly created usdb")
    host = ["/bin/bash", str(TOOLS / "prepare_usdb_host.sh")]
    if subprocess.run([*host, "check", "--docker-user", OPERATOR], capture_output=True).returncode:
        subprocess.run([*host, "install", "--docker-user", OPERATOR], check=True)
    # A successful root probe does not establish operator access to the socket.
    subprocess.run(["/usr/sbin/runuser", "-u", OPERATOR, "--", "/usr/bin/env", "-i",
                    "HOME=" + str(home), "PATH=" + SYSTEM_PATH, "/usr/bin/docker", "info",
                    "--format", "{{.ServerVersion}}"], check=True, cwd="/")
    for path, content in updates.items():
        with tempfile.NamedTemporaryFile(mode="w", dir=UNIT_DIR, delete=False) as output:
            tmp = Path(output.name)
            try:
                output.write(content)
                output.flush()
                os.fchmod(output.fileno(), 0o644)
                if path.exists():
                    changes(UNIT_DIR, {path.name: content})
                    os.replace(tmp, path)
                else:
                    os.link(tmp, path)
            finally:
                tmp.unlink(missing_ok=True)
    subprocess.run(["/usr/bin/systemctl", "daemon-reload"], check=True)
    policy.install_rule(bundle, OPERATOR, services=True)
    # A validated fragment may be excluded by the site's main sudoers file.
    for name in expected:
        result = subprocess.run(["/usr/sbin/runuser", "-u", OPERATOR, "--", "/usr/bin/sudo",
                                 "-n", "-l", "--", "/usr/bin/systemctl", "enable", name],
                                capture_output=True)
        if result.returncode:
            raise ValueError(f"The usdb service permission for {name} is not effective. "
                             "Check sudoers.d inclusion and site policy before setup.")


def main(release, approved, admin, journal="preserve"):
    caller = pwd.getpwuid(os.geteuid())
    units = ownership(UNIT_DIR)
    if not admin and select(caller, Path.home(), units) != OPERATOR:
        raise ValueError("Operator changed during installation. Re-run the installer.")
    if admin and (os.geteuid() != 0 or any(owner != OPERATOR for owner, _ in units.values())):
        raise ValueError("Account or service ownership changed. Recheck the original operator.")
    if not re.fullmatch(BUNDLE + r"-r[1-9][0-9]*", release):
        raise ValueError("Invalid release ID")
    try:
        account = pwd.getpwnam(OPERATOR)
    except KeyError:
        account = None
    if not account and units:
        raise ValueError("Existing services refer to a missing usdb account. Review ownership before installing.")
    if account:
        if account.pw_uid == 0:
            raise ValueError("Refusing a privileged usdb account")
        target = [marked for name, (_, marked) in units.items() if UNIT.fullmatch(name)[1] == release.rsplit("-r", 1)[0]]
        if target and not any(target):
            if journal != "preserve":
                raise ValueError("--monitor-journal requires dedicated managed services")
            return  # Existing system units, including customized legacy policies, remain untouched.
        home = Path(account.pw_dir)
        if target and not all(target):
            raise ValueError("Mixed managed and legacy USDB services. Review before continuing.")
        if caller.pw_name == OPERATOR or os.geteuid() == 0:
            if not target and configured(home) and not any(marked for _, marked in units.values()):
                if journal != "preserve":
                    raise ValueError("--monitor-journal requires dedicated managed services")
                return  # Preserve an existing foreground or manually managed deployment.
            if caller.pw_name == OPERATOR and target and not changes(UNIT_DIR, templates(home, release, journal)):
                return
    if caller.pw_name == OPERATOR:
        raise ValueError("Run the release installer from an administrator login to prepare dedicated services.")
    if not admin and os.geteuid() != 0:
        print("Administrator access is needed to inspect or prepare the usdb host. "
              "Account and permission changes require confirmation.", flush=True)
        subprocess.run(["/usr/bin/sudo", "-H", "--", "/usr/bin/env", "-i", "PATH=" + SYSTEM_PATH,
                        "HOME=/root", "/usr/bin/python3", "-IB", str(Path(__file__).resolve()), release, approved, "admin", journal],
                       check=True, cwd="/")
    else:
        os.environ.clear()
        os.environ.update(PATH=SYSTEM_PATH, HOME="/root", LC_ALL="C.UTF-8")
        prepare(account, release, approved == "yes", journal)


if __name__ == "__main__":
    sys.path.insert(0, str(TOOLS))
    try:
        release, approved, mode, *options = sys.argv[1:]
        if len(options) > 1 or mode not in {"select", "prepare", "admin"}:
            raise ValueError("Invalid installer arguments")
        journal = options[0] if options else "preserve"
        if mode == "select":
            print(select(pwd.getpwuid(os.geteuid()), Path.home(), ownership(UNIT_DIR)))
        else:
            main(release, approved, mode == "admin", journal)
    except (OSError, ValueError, subprocess.CalledProcessError, EOFError) as error:
        sys.exit(f"USDB operator preparation failed: {error}")
