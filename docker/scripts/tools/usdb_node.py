#!/usr/bin/env python3
"""Configure and operate one node from an immutable USDB release node kit."""

from __future__ import annotations

import argparse
import fcntl
import grp
import hashlib
import json
import os
import pwd
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from contextlib import contextmanager, nullcontext, redirect_stdout
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Iterator


SCRIPT_DIR = Path(__file__).resolve().parent
# Keep the CLI and imported mining engine on the same module instance.
if __name__ == "__main__":
    sys.modules["usdb_node"] = sys.modules[__name__]
KIT_ROOT = SCRIPT_DIR.parents[2]
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from generate_bitcoin_rpcauth import generate as generate_rpcauth  # noqa: E402
from peer_sources import load_bootnodes, parse_seeds, resolve_bootnodes  # noqa: E402
from release_manifest import (  # noqa: E402
    SCHEMA_VERSION as RELEASE_MANIFEST_SCHEMA_VERSION,
    build_network_identity,
    build_snapshot_state,
)
from runtime_compatibility import (  # noqa: E402
    DATA_LAYOUT_VERSION,
    DATASET_IDENTITY_FILE,
    PERSISTENT_DATA_SERVICES,
    build_dataset_identity,
    build_legacy_data_paths,
    build_persistent_data_paths,
    build_runtime_compatibility,
    network_secure_dir,
    snapshot_artifact_dir,
)
from snapshot_distribution import (  # noqa: E402
    DEFAULT_DOWNLOAD_CHUNK_SIZE_MIB,
    DEFAULT_DOWNLOAD_CONCURRENCY,
    install_release as install_snapshot_artifact,
)
from validate_network_bundle import (  # noqa: E402
    BITCOIN_RESOURCE_PROFILES,
    DEFAULT_BITCOIN_RESOURCE_PROFILE,
    btc_registry_stable_lag_blocks,
    chain_query_settings,
    read_env,
    validate_network_bundle,
    validate_node_env,
)
from resource_policy import (  # noqa: E402
    CAP_DEFAULTS,
    MIN_HOST_MEMORY_BYTES,
    POLICY_KEYS,
    STORAGE_PROFILES,
    DEFAULT_MEMORY_PERCENT,
    RUNTIME_PHASES as RESOURCE_PHASES,
    POLICY_VERSION_KEY,
    runtime_policy,
    resource_phases,
    chain_resources_ready,
    check_concurrent_services,
    SERVICE_MEMORY_KEYS,
    build_resource_plan,
    effective_memory_bytes,
    memory_bytes,
    resource_cap_defaults,
    resource_mode,
    validate_resource_environment,
)
from node_progress_timing import ProgressTiming, service_elapsed  # noqa: E402
import node_bootstrap_schedule as bootstrap  # noqa: E402
import node_observation  # noqa: E402
import node_restart  # noqa: E402
from node_resource_metrics import (  # noqa: E402
    SERIALIZE_RESERVE_SECS, capture_probes, remaining, trace_helper, trace_chain_rpc,
)
from node_progress_render import (  # noqa: E402
    duration_text as _duration_text,
    human_size as _human_size,
    network_status_lines as _network_status_lines,
    render_node_progress,
)


RELEASE_ID_RE = re.compile(r"^usdb-(?:testnet|mainnet)-v[0-9]+-r[1-9][0-9]*$")
SNAPSHOT_RELEASE_ID_RE = re.compile(
    r"^balance-history-[a-z0-9-]+-h[0-9]+-[0-9a-f]{16}$"
)
IMAGE_RE = re.compile(r"^ghcr\.io/buckyos/[a-z0-9-]+@sha256:[0-9a-f]{64}$")
ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
ENV_KEY_RE = re.compile(r"^([A-Z][A-Z0-9_]*)=(.*)$")
# A fresh node temporarily retains source data, signed snapshot artifacts, and
# installed databases together, so setup needs substantial free headroom.
MIN_DATA_ROOT_BYTES = 3 * 1024**4 // 2
RECOMMENDED_DATA_ROOT_BYTES = 2 * 1024**4
FIREWALL_MODES = ("external", "managed")
NODE_STATUS_SCHEMA_VERSION = "usdb-node-status:v3"
NODE_UP_SCHEMA_VERSION = "usdb-node-up:v1"
NODE_PROGRESS_SCHEMA_VERSION = "usdb-node-progress:v5"
SNAPSHOT_IMPORT_PROGRESS_SCHEMA_VERSION = "balance-history-core-snapshot-install-progress:v1"
SNAPSHOT_IMPORT_MARKER_SCHEMA_VERSION = "balance-history-core-install-marker:v1"
CONTROLLER_MANUAL_EXIT_CODE = 2
# prepare_usdb_host.sh reserves this status for a pending login-session refresh.
HOST_SESSION_PENDING_EXIT_CODE = 20
CONTROLLER_UNIT_PREFIX = "usdb-node-bootstrap"
CONTROLLER_RESTART_SECS = 30
CONTROLLER_START_LIMIT_INTERVAL_SECS = 1800
CONTROLLER_START_LIMIT_BURST = 20
DEFAULT_SYNC_TIMEOUT_SECS = 604800
MAX_UP_TRANSITIONS = 4
DEFAULT_PROGRESS_REFRESH_SECS = 5.0
MAX_STALE_PROGRESS_AGE_SECS = 60.0
MAX_STALE_SNAPSHOT_PROGRESS_AGE_SECS = 60
BITCOIN_REPLAY_LOG_SCAN_BYTES = 64 * 1024 * 1024
BITCOIN_REPLAY_LOG_TAIL_BYTES = 512 * 1024
AUTO_BITCOIN_RESOURCE_PROFILE = "auto"
PERFORMANCE_BITCOIN_RESOURCE_PROFILE = "performance-64g"
IBD_BITCOIN_RESOURCE_PROFILE = "ibd-64g"
HIGH_MEMORY_BITCOIN_RESOURCE_PROFILES = frozenset(
    {PERFORMANCE_BITCOIN_RESOURCE_PROFILE, IBD_BITCOIN_RESOURCE_PROFILE}
)
HIGH_MEMORY_PROFILE_MIN_HOST_MEMORY_BYTES = 56 * 1024**3
ALT_SCREEN_ENTER = "\x1b[?1049h"
ALT_SCREEN_EXIT = "\x1b[?1049l"
CURSOR_HIDE = "\x1b[?25l"
CURSOR_SHOW = "\x1b[?25h"
SCREEN_CLEAR = "\x1b[H\x1b[2J"
PROGRESS_COMPONENTS = (
    ("snapshot", "Core snapshot"),
    ("script_registry", "Script registry"),
    ("bitcoin", "Bitcoin"),
    ("balance_history", "Balance history"),
    ("usdb_indexer", "USDB indexer"),
    ("usdb_chain", "USDB chain"),
)
BITCOIN_START_RE = re.compile(r"(?m)^.*Bitcoin Core version .*$")
BITCOIN_REPLAY_TARGET_RE = re.compile(
    r"LoadBlockIndexDB: last block file info: .*?heights=[0-9]+\.\.\.([0-9]+)"
)
BITCOIN_REPLAY_HEIGHT_RE = re.compile(
    r"Rolling forward [0-9a-f]{64} \(([0-9]+)\)"
)
_BITCOIN_REPLAY_LOG_CACHE: dict[Path, dict[str, Any]] = {}
CORE_RUNTIME_SERVICES = (
    "btc-node",
    "balance-history",
    "usdb-indexer",
    "usdb-chain",
    "usdb-control-plane",
)


@dataclass(frozen=True)
class BitcoinDataStartAnchor:
    stable_height: int
    minimum_tip_height: int
    stable_lag_blocks: int
    block_hash: str | None


@dataclass(frozen=True)
class ReleaseLayout:
    kit_root: Path
    manifest_path: Path
    release_id: str
    bundle_id: str
    bundle_dir: Path
    node_env: Path
    network_identity: dict[str, Any]
    runtime_compatibility: dict[str, Any]
    images: dict[str, str]
    snapshot: dict[str, Any]


@dataclass(frozen=True)
class SetupResult:
    node_env: Path
    apply_firewall: bool
    install_snapshot: bool
    edited: bool = False


@dataclass(frozen=True)
class DataRootCapacity:
    filesystem_path: Path
    total_bytes: int
    free_bytes: int
    retained_bitcoin_bytes: int = 0
    required_free_bytes: int = MIN_DATA_ROOT_BYTES
    recommended_free_bytes: int = RECOMMENDED_DATA_ROOT_BYTES
    reuse_note: str = ""


@dataclass(frozen=True)
class ControllerInstallContext:
    launcher: Path
    docker_launcher: Path
    service_user: str
    home: Path


def controller_unit_name(layout: ReleaseLayout) -> str:
    """Return the systemd unit name scoped to one immutable network bundle."""
    return f"{CONTROLLER_UNIT_PREFIX}-{layout.bundle_id}.service"


def controller_unit_path(layout: ReleaseLayout) -> Path:
    """Return the system-level unit path, allowing an isolated test override."""
    root = Path(os.environ.get("USDB_SYSTEMD_UNIT_DIR", "/etc/systemd/system"))
    return root / controller_unit_name(layout)


def _systemd_quote(value: str) -> str:
    if any(character in value for character in ("\n", "\r", "\0")):
        raise ValueError("systemd unit value contains an unsupported control character")
    escaped = value.replace("\\", "\\\\").replace('"', '\\"').replace("%", "%%")
    return f'"{escaped}"'


def _controller_launcher_path(launcher: Path | None = None) -> Path:
    candidate = launcher
    if candidate is None:
        configured = os.environ.get("USDB_NODE_LAUNCHER", "")
        if configured:
            candidate = Path(configured)
        else:
            discovered = shutil.which("usdb-node")
            if discovered is None:
                # systemd preserves HOME but need not include the user's bin in PATH.
                candidate = Path.home() / ".local/bin/usdb-node"
            else:
                candidate = Path(discovered)
    path = candidate.expanduser().absolute()
    if not path.is_file() or not os.access(path, os.X_OK):
        raise ValueError(f"usdb-node launcher is not executable: {path}")
    return path


def render_controller_unit(
    layout: ReleaseLayout,
    *,
    launcher: Path,
    service_user: str,
    home: Path,
    docker_launcher: Path = Path("/usr/bin/docker"),
    sync_timeout_secs: int = DEFAULT_SYNC_TIMEOUT_SECS,
    pull: bool = True,
) -> str:
    """Render the non-activating bootstrap controller as a systemd service."""
    if not service_user or re.fullmatch(r"[A-Za-z0-9_.-]+", service_user) is None:
        raise ValueError(f"invalid systemd service user: {service_user}")
    if sync_timeout_secs <= 0:
        raise ValueError("controller sync timeout must be positive")
    command_parts = [
        _systemd_quote(str(launcher)),
        "--node-env",
        _systemd_quote(str(layout.node_env)),
        "controller",
        "run",
        "--sync-timeout-secs",
        str(sync_timeout_secs),
    ]
    if not pull:
        command_parts.append("--skip-pull")
    command = " ".join(command_parts)
    return f"""[Unit]
Description=USDB bootstrap controller for {layout.bundle_id}
Wants=network-online.target docker.service
After=network-online.target docker.service local-fs.target remote-fs.target
StartLimitIntervalSec={CONTROLLER_START_LIMIT_INTERVAL_SECS}s
StartLimitBurst={CONTROLLER_START_LIMIT_BURST}

[Service]
Type=simple
User={service_user}
Environment={_systemd_quote(f"HOME={home}")}
Environment=PYTHONDONTWRITEBYTECODE=1
ExecStartPre={_systemd_quote(str(docker_launcher))} info --format {{{{.ServerVersion}}}}
ExecStart={command}
Restart=on-failure
RestartSec={CONTROLLER_RESTART_SECS}s
RestartPreventExitStatus={CONTROLLER_MANUAL_EXIT_CODE}
TimeoutStartSec=infinity
TimeoutStopSec=45s
KillMode=control-group
UMask=0077

[Install]
WantedBy=multi-user.target
"""


def _privileged_command(
    arguments: list[str],
    *,
    check: bool = True,
) -> subprocess.CompletedProcess[str]:
    command = arguments
    if os.geteuid() != 0:
        sudo = shutil.which("sudo")
        if sudo is None:
            raise ValueError("this controller operation requires root privileges or sudo")
        command = [sudo, *arguments]
    return subprocess.run(command, check=check, text=True)


def _systemd_available() -> bool:
    return shutil.which("systemctl") is not None and Path("/run/systemd/system").is_dir()


def _controller_install_context(launcher: Path | None = None) -> ControllerInstallContext:
    """Validate host prerequisites before node configuration or unit installation."""
    if not _systemd_available():
        raise ValueError(
            "a running systemd system manager is required; "
            "use setup --no-controller only for explicit foreground operation"
        )
    stable_launcher = _controller_launcher_path(launcher)
    docker_command = shutil.which("docker")
    if docker_command is None:
        raise ValueError("docker is required before installing the bootstrap controller")
    if os.geteuid() != 0 and shutil.which("sudo") is None:
        raise ValueError("sudo is required to install the systemd bootstrap controller")
    account = pwd.getpwuid(os.geteuid())
    return ControllerInstallContext(
        launcher=stable_launcher,
        docker_launcher=Path(docker_command).absolute(),
        service_user=account.pw_name,
        home=Path(account.pw_dir),
    )


def _install_service_unit(destination: Path, content: str, service_user: str) -> None:
    """Write a generated unit without changing its enablement or runtime state."""
    import node_operator
    if node_operator.managed(destination):
        if destination.read_text() != node_operator.MARKER + content:
            raise ValueError(f"Administrator-managed unit {destination.name} differs. "
                             "Review the release installer and requested controller settings.")
        return
    if destination.is_symlink():
        raise ValueError(f"refusing to replace symlinked controller unit: {destination}")
    if destination.is_file():
        existing_user = next(
            (
                line.removeprefix("User=")
                for line in destination.read_text(encoding="utf-8").splitlines()
                if line.startswith("User=")
            ),
            "",
        )
        if existing_user != service_user:
            raise ValueError(
                f"refusing to change {destination.name} service user from "
                f"{existing_user or 'unknown'} to {service_user}"
            )
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{destination.name}.")
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as target:
            target.write(content)
            target.flush()
            os.fsync(target.fileno())
        _privileged_command(["install", "-m", "0644", str(temporary), str(destination)])
    finally:
        temporary.unlink(missing_ok=True)


def install_controller_unit(
    layout: ReleaseLayout,
    *,
    launcher: Path | None = None,
    sync_timeout_secs: int = DEFAULT_SYNC_TIMEOUT_SECS,
    pull: bool = True,
) -> Path:
    """Install and enable the restartable controller without starting node services."""
    if not layout.node_env.is_file():
        raise ValueError("configure the node before installing its bootstrap controller")
    import node_network_switch
    node_network_switch.reconcile(layout, sys.modules[__name__])
    context = _controller_install_context(launcher)
    content = render_controller_unit(
        layout, launcher=context.launcher, service_user=context.service_user, home=context.home,
        docker_launcher=context.docker_launcher, sync_timeout_secs=sync_timeout_secs, pull=pull,
    )
    destination = controller_unit_path(layout)
    import node_monitor
    import node_background_services
    import node_operator
    dedicated = node_operator.managed(destination)
    if dedicated != node_operator.managed(node_monitor.unit_path(layout, sys.modules[__name__])):
        raise ValueError("Incomplete dedicated services. Have the administrator rerun the release installer.")
    legacy = node_background_services.legacy_monitor_plan(layout, sys.modules[__name__], context)
    _install_service_unit(destination, content, context.service_user)
    import node_firewall
    node_firewall.ensure(layout, sys.modules[__name__], context)
    node_monitor.install(layout, sys.modules[__name__], context)
    node_background_services.retire_legacy_monitor(legacy, sys.modules[__name__])
    if not dedicated:
        _privileged_command(["systemctl", "daemon-reload"])
    _privileged_command(["systemctl", "enable" if node_monitor.enabled(layout, sys.modules[__name__]) else "disable", node_monitor.unit_name(layout)])
    _privileged_command(["systemctl", "enable", destination.name])
    return destination


def ensure_background_services(layout: ReleaseLayout) -> dict[str, Any]:
    """Reconcile managed systemd services before background up can report success."""
    from node_background_services import ensure
    return ensure(layout, node=sys.modules[__name__])


def _require_controller_unit(layout: ReleaseLayout) -> Path:
    path = controller_unit_path(layout)
    if not path.is_file():
        raise ValueError(
            f"bootstrap controller is not installed: {path}; run usdb-node controller install"
        )
    return path


def start_controller_unit(layout: ReleaseLayout) -> str:
    """Submit the controller to systemd and return its stable unit name."""
    unit = _require_controller_unit(layout).name
    import control_plane_monitor
    control_plane_monitor.start(layout, sys.modules[__name__])
    # An explicit operator start is allowed to clear a previous bounded retry stop.
    _privileged_command(["systemctl", "reset-failed", unit], check=False)
    _privileged_command(["systemctl", "start", "--no-block", unit])
    return unit


def stop_controller_unit(layout: ReleaseLayout) -> None:
    """Stop only bootstrap orchestration; detached Docker services remain running."""
    unit = _require_controller_unit(layout).name
    _privileged_command(["systemctl", "stop", unit])


def disable_controller_unit(layout: ReleaseLayout) -> None:
    """Stop orchestration and disable controller/monitor autostart, retaining history."""
    unit = _require_controller_unit(layout).name
    _privileged_command(["systemctl", "disable", "--now", unit])
    import node_monitor
    for monitor_unit in node_monitor.installed_unit_paths(layout, sys.modules[__name__]):
        _privileged_command(["systemctl", "disable", monitor_unit.name])
    try:
        if layout.node_env.is_file() and node_restart.managed(read_env(layout.node_env)):
            with node_operation_lock(layout, "controller-disable"):
                node_restart.adopt_controller(layout, sys.modules[__name__])
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise ValueError("Systemd autostart is disabled. Docker policy could not be confirmed. "
                         "Check existing node containers before rebooting.") from error


def down_node(layout: ReleaseLayout, *, keep_bitcoin: bool) -> None:
    """Stop bootstrap orchestration and then stop node services in dependency order."""
    import usdb_sourcedao
    usdb_sourcedao.require_idle(layout)
    import control_plane_monitor
    control_plane_monitor.stop(layout, sys.modules[__name__])
    if controller_unit_path(layout).is_file():
        stop_controller_unit(layout)
    with node_operation_lock(layout, "down"):
        node_restart.stopping(layout, sys.modules[__name__])
        run_helper(layout, "run_testnet_runtime.sh", ["down"])
        if not keep_bitcoin:
            run_helper(layout, "run_testnet_bitcoin.sh", ["down"])
        import usdb_peers
        usdb_peers.pause_bootstrap(layout)


def show_controller_unit(layout: ReleaseLayout) -> int:
    """Print the systemd controller status without changing node state."""
    unit = _require_controller_unit(layout).name
    return_code = subprocess.run(
        ["systemctl", "status", "--no-pager", unit],
        check=False,
        text=True,
    ).returncode
    if return_code != 0 and collect_node_status(layout)["overall_state"] == "READY":
        return 0
    return return_code


def follow_controller_logs(layout: ReleaseLayout, *, follow: bool) -> int:
    """Print controller journal records, optionally following new entries."""
    unit = _require_controller_unit(layout).name
    command = ["journalctl", "--unit", unit, "--no-pager"]
    if follow:
        command.append("--follow")
    return subprocess.run(command, check=False, text=True).returncode


def controller_active_state(layout: ReleaseLayout) -> str:
    """Return systemd's current ActiveState for the installed controller."""
    unit = _require_controller_unit(layout).name
    result = subprocess.run(
        ["systemctl", "show", "--property=ActiveState", "--value", unit],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "systemctl show failed"
        raise ValueError(f"failed to query bootstrap controller: {detail}")
    state = result.stdout.strip()
    if not state:
        raise ValueError("systemd returned an empty bootstrap controller state")
    return state


def controller_observed_state(layout: ReleaseLayout) -> str:
    """Return a non-failing controller state for read-only progress reports."""
    if not controller_unit_path(layout).is_file():
        return "uninstalled"
    try:
        return controller_active_state(layout)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return "unavailable"


@contextmanager
def node_operation_lock(layout: ReleaseLayout, operation: str) -> Iterator[None]:
    """Serialize bundle-scoped operations that mutate configuration or runtime state."""
    if operation not in {"down", "upgrade-release"}:
        import node_upgrade
        node_upgrade.ensure_no_pending(layout)
    lock_path = layout.node_env.parent / ".usdb-node-operation.lock"
    lock_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    flags = os.O_RDWR | os.O_CREAT
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(lock_path, flags, 0o600)
    acquired = False
    with os.fdopen(descriptor, "r+", encoding="utf-8") as lock:
        os.fchmod(lock.fileno(), 0o600)
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except BlockingIOError as error:
            lock.seek(0)
            holder = lock.read().strip()
            detail = f": {holder}" if holder else ""
            guidance = (
                " Wait for the active operation to finish and retry; do not remove "
                "the lock file while its process is running."
            )
            try:
                holder_metadata = json.loads(holder) if holder else {}
            except json.JSONDecodeError:
                holder_metadata = {}
            if (
                operation == "activate-release"
                and holder_metadata.get("operation") == "up"
            ):
                guidance = (
                    " Release activation requires stopped node services. Run "
                    "'usdb-node down', wait for it to complete, then rerun "
                    "'usdb-node activate-release'."
                )
            raise ValueError(
                f"another usdb-node operation is already running for "
                f"{layout.bundle_id}{detail}.{guidance}"
            ) from error

        metadata = {
            "operation": operation,
            "pid": os.getpid(),
            "release_id": layout.release_id,
            "started_at": datetime.now(timezone.utc).isoformat(),
        }
        lock.seek(0)
        lock.truncate()
        lock.write(json.dumps(metadata, sort_keys=True) + "\n")
        lock.flush()
        os.fsync(lock.fileno())
        try:
            if not operation.startswith("sourcedao-"):
                import usdb_sourcedao
                usdb_sourcedao.require_idle(layout)
            yield
        finally:
            if acquired:
                lock.seek(0)
                lock.truncate()
                lock.flush()
                os.fsync(lock.fileno())
                fcntl.flock(lock.fileno(), fcntl.LOCK_UN)


def _strict_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _load_json(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"), object_pairs_hook=_strict_object)
    if not isinstance(value, dict):
        raise ValueError(f"JSON document must be an object: {path}")
    return value


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _verify_checksum(path: Path) -> None:
    checksum_path = path.with_name(path.name + ".sha256")
    if not checksum_path.is_file():
        raise ValueError(f"missing checksum: {checksum_path}")
    expected = f"{_sha256(path)}  {path.name}\n"
    if checksum_path.read_text(encoding="utf-8") != expected:
        raise ValueError(f"checksum mismatch or non-canonical checksum file: {path}")


def _require_image(manifest: dict[str, Any], key: str, name: str) -> str:
    images = manifest.get("images")
    if not isinstance(images, dict) or not isinstance(images.get(key), dict):
        raise ValueError(f"release manifest is missing images.{key}")
    reference = images[key].get("reference")
    expected_prefix = f"ghcr.io/buckyos/{name}@sha256:"
    if not isinstance(reference, str) or IMAGE_RE.fullmatch(reference) is None:
        raise ValueError(f"release manifest images.{key}.reference is not digest-pinned")
    if not reference.startswith(expected_prefix):
        raise ValueError(f"release manifest images.{key}.reference has the wrong image name")
    return reference


def _load_release_manifest(root: Path) -> dict[str, Any]:
    """Read checksummed package identity without probing services or snapshot artifacts."""
    manifest_path = root / "release/usdb-release-manifest.json"
    if not manifest_path.is_file():
        raise ValueError(f"release node kit is missing its manifest: {manifest_path}")
    _verify_checksum(manifest_path)
    manifest = _load_json(manifest_path)
    if manifest.get("schema_version") != RELEASE_MANIFEST_SCHEMA_VERSION:
        raise ValueError("unsupported USDB release manifest schema")
    release_id = manifest.get("release_id")
    if not isinstance(release_id, str) or RELEASE_ID_RE.fullmatch(release_id) is None:
        raise ValueError("invalid release ID in release manifest")
    network_identity = manifest.get("network_bundle")
    if not isinstance(network_identity, dict):
        raise ValueError("release manifest is missing network_bundle")
    bundle_id = network_identity.get("bundle_id")
    if not isinstance(bundle_id, str) or not release_id.startswith(f"{bundle_id}-r"):
        raise ValueError("release ID does not belong to the manifest network bundle")
    return manifest


def load_release_layout(
    kit_root: Path = KIT_ROOT,
    node_env: Path | None = None,
) -> ReleaseLayout:
    root = kit_root.expanduser().resolve()
    manifest_path = root / "release/usdb-release-manifest.json"
    manifest = _load_release_manifest(root)
    release_id = manifest["release_id"]
    network_identity = manifest["network_bundle"]
    bundle_id = network_identity["bundle_id"]
    bundle_dir = root / "docker/networks" / bundle_id
    network = validate_network_bundle(bundle_dir)
    if network_identity != build_network_identity(bundle_dir):
        raise ValueError("release manifest network identity does not match the bundled network")
    if network.get("network_bundle_id") != bundle_id:
        raise ValueError("bundled network ID does not match the release manifest")
    snapshot = build_snapshot_state(bundle_dir)
    if manifest.get("snapshot") != snapshot:
        raise ValueError("release manifest snapshot binding does not match the bundled network")
    runtime_compatibility = build_runtime_compatibility(network_identity)
    if manifest.get("runtime_compatibility") != runtime_compatibility:
        raise ValueError(
            "release manifest runtime compatibility does not match the bundled network"
        )
    images = {
        "USDB_SERVICES_IMAGE": _require_image(manifest, "usdb_services", "usdb-services"),
        "USDB_CHAIN_IMAGE": _require_image(manifest, "usdb_chain", "usdb-chain"),
        "USDB_BITCOIN_IMAGE": _require_image(manifest, "bitcoin_core", "usdb-bitcoin-core"),
    }
    _require_image(manifest, "sourcedao_tools", "sourcedao-bootstrap-tools")
    private_node_env = (
        node_env.expanduser().resolve()
        if node_env is not None
        else (Path.home() / ".config/usdb" / bundle_id / "node.env").resolve()
    )
    return ReleaseLayout(
        kit_root=root,
        manifest_path=manifest_path,
        release_id=release_id,
        bundle_id=bundle_id,
        bundle_dir=bundle_dir,
        node_env=private_node_env,
        network_identity=network_identity,
        runtime_compatibility=runtime_compatibility,
        images=images,
        snapshot=snapshot,
    )


def collect_node_version(kit_root: Path, node_env: Path | None = None) -> dict[str, Any]:
    """Report the selected tool package and configured image agreement, never runtime health."""
    root = kit_root.expanduser().resolve()
    manifest = _load_release_manifest(root)
    network = manifest["network_bundle"]
    config_path = (node_env or Path.home() / ".config/usdb" / network["bundle_id"] / "node.env").expanduser().absolute()
    images = {
        "USDB_SERVICES_IMAGE": _require_image(manifest, "usdb_services", "usdb-services"),
        "USDB_CHAIN_IMAGE": _require_image(manifest, "usdb_chain", "usdb-chain"),
        "USDB_BITCOIN_IMAGE": _require_image(manifest, "bitcoin_core", "usdb-bitcoin-core"),
    }
    config = {"state": "UNAVAILABLE", "mismatched_images": [],
              "next_actions": ["usdb-node doctor"]}
    try:
        if not stat.S_ISREG(config_path.stat().st_mode):
            raise ValueError("node configuration is not a regular file")
        env = read_env(config_path)
        mismatches = [key for key, expected in images.items() if env.get(key) != expected]
        config = {
            "state": "ACTIVATION_REQUIRED" if mismatches else "MATCHES_RELEASE",
            "mismatched_images": mismatches,
            "next_actions": ["usdb-node down", "usdb-node activate-release", "usdb-node up"] if mismatches else [],
        }
    except FileNotFoundError:
        if not config_path.is_symlink():
            config = {"state": "UNCONFIGURED", "mismatched_images": [],
                      "next_actions": ["usdb-node setup"]}
    except (OSError, ValueError):
        # Config can contain RPC secrets: neither raw values nor parser errors belong here.
        # Keep the visible UNAVAILABLE state; version lookup itself still succeeds.
        pass
    repositories = manifest.get("repositories", {})
    source = repositories.get("usdb", {}) if isinstance(repositories, dict) else {}
    revision = source.get("revision") if isinstance(source, dict) else None
    return {
        "schema_version": "usdb-node-version:v1",
        "release_id": manifest["release_id"],
        "created_at_utc": manifest.get("created_at_utc"),
        "source_revision": revision,
        "network": {key: network.get(key) for key in ("bundle_id", "chain_id", "network_id", "btc_network_id")},
        "kit_root": str(root),
        "node_env": str(config_path),
        "images": images,
        "configured_images": config,
        "runtime_observed": False,
    }


def print_node_version(kit_root: Path, node_env: Path | None = None, *, json_output: bool = False) -> int:
    """Provide an offline version command, including before the first setup."""
    report = collect_node_version(kit_root, node_env)
    if json_output:
        print(json.dumps(report, indent=2, sort_keys=True))
        return 0
    network, config = report["network"], report["configured_images"]
    print(f"USDB node | {report['release_id']}")
    print(f"Network: {network['bundle_id']} | Chain ID: {network['chain_id']}")
    print(f"Release created: {report['created_at_utc'] or 'unknown'}")
    print(f"USDB source revision: {report['source_revision'] or 'unknown'}")
    print(f"Installed kit: {report['kit_root']}")
    print(f"Node config: {report['node_env']}")
    print(f"Configured images: {config['state']}")
    notes = {
        "UNCONFIGURED": "Node setup has not been completed.",
        "MATCHES_RELEASE": "Configured service images match this tool release.",
        "ACTIVATION_REQUIRED": "Configured service images differ from this tool release; follow the upgrade sequence:",
        "UNAVAILABLE": "Node configuration could not be read; installed tool version is shown above.",
    }
    print(f"  {notes[config['state']]}")
    for command in config["next_actions"]:
        print(f"  {command}")
    print("Running services were not queried; use 'usdb-node status' to check runtime state.")
    return 0


def _validate_env_value(key: str, value: str) -> None:
    if "\n" in value or "\r" in value:
        raise ValueError(f"{key} contains a newline")


def render_env(template: str, updates: dict[str, str]) -> str:
    for key, value in updates.items():
        _validate_env_value(key, value)
    remaining = set(updates)
    rendered: list[str] = []
    for line in template.splitlines():
        match = ENV_KEY_RE.fullmatch(line)
        if match is not None and match.group(1) in updates:
            key = match.group(1)
            rendered.append(f"{key}={updates[key]}")
            remaining.remove(key)
        else:
            rendered.append(line)
    if remaining:
        raise ValueError(f"node.env template is missing keys: {sorted(remaining)}")
    return "\n".join(rendered) + "\n"


def upsert_env(template: str, updates: dict[str, str]) -> str:
    """Replace existing env keys and append explicitly approved new keys."""
    for key, value in updates.items():
        _validate_env_value(key, value)
    remaining = set(updates)
    rendered: list[str] = []
    for line in template.splitlines():
        match = ENV_KEY_RE.fullmatch(line)
        if match is not None and match.group(1) in updates:
            key = match.group(1)
            rendered.append(f"{key}={updates[key]}")
            remaining.remove(key)
        else:
            rendered.append(line)
    if remaining:
        if rendered and rendered[-1]:
            rendered.append("")
        rendered.extend(f"{key}={updates[key]}" for key in sorted(remaining))
    return "\n".join(rendered) + "\n"


def _atomic_write_private(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as target:
            target.write(content)
            target.flush()
            os.fsync(target.fileno())
        temporary.replace(path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _atomic_write_public(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary = Path(temporary_name)
    try:
        os.fchmod(descriptor, 0o644)
        with os.fdopen(descriptor, "w", encoding="utf-8") as target:
            target.write(content)
            target.flush()
            os.fsync(target.fileno())
        temporary.replace(path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def _require_role(role: str, miner_address: str, miner_threads: int) -> None:
    if role not in {"bootnode", "full", "miner"}:
        raise ValueError(f"unsupported node role: {role}")
    if miner_threads < 1:
        raise ValueError("miner threads must be positive")
    if role == "miner":
        if ADDRESS_RE.fullmatch(miner_address) is None or int(miner_address[2:], 16) == 0:
            raise ValueError("miner role requires a non-zero EVM --miner-address")
    elif miner_address:
        raise ValueError("--miner-address is only valid for the miner role")


def _require_port(label: str, value: int) -> int:
    if value < 1 or value > 65535:
        raise ValueError(f"{label} must be between 1 and 65535")
    return value


def _require_firewall_mode(mode: str) -> str:
    if mode not in FIREWALL_MODES:
        raise ValueError("firewall mode must be external or managed")
    return mode


def _require_firewall_choice(layout: ReleaseLayout, mode: str) -> None:
    _require_firewall_mode(mode)
    if mode == "managed":
        import node_operator
        if node_operator.managed(controller_unit_path(layout)):
            raise ValueError("Dedicated services require administrator-managed firewall rules. "
                             "Choose external firewall mode in setup.")


def _host_memory_bytes() -> int:
    """Return physical host memory used to choose a conservative local profile."""
    try:
        values = Path("/proc/meminfo").read_text(encoding="utf-8").splitlines()
    except OSError as error:
        raise ValueError(f"failed to read host memory from /proc/meminfo: {error}") from error
    for line in values:
        if line.startswith("MemTotal:"):
            fields = line.split()
            if len(fields) == 3 and fields[2] == "kB" and fields[1].isdigit():
                return int(fields[1]) * 1024
    raise ValueError("/proc/meminfo does not contain a valid MemTotal value")


def resolve_bitcoin_resource_profile(
    profile: str,
    *,
    host_memory_bytes: int | None = None,
) -> tuple[str, dict[str, str]]:
    """Resolve an operator profile and reject unsafe high-memory selection."""
    memory_bytes = _host_memory_bytes() if host_memory_bytes is None else host_memory_bytes
    selected = profile
    if profile == AUTO_BITCOIN_RESOURCE_PROFILE:
        selected = (
            PERFORMANCE_BITCOIN_RESOURCE_PROFILE
            if memory_bytes >= HIGH_MEMORY_PROFILE_MIN_HOST_MEMORY_BYTES
            else DEFAULT_BITCOIN_RESOURCE_PROFILE
        )
    resources = BITCOIN_RESOURCE_PROFILES.get(selected)
    if resources is None:
        raise ValueError(
            "Bitcoin resource profile must be auto or one of: "
            + ", ".join(BITCOIN_RESOURCE_PROFILES)
        )
    if (
        selected in HIGH_MEMORY_BITCOIN_RESOURCE_PROFILES
        and memory_bytes < HIGH_MEMORY_PROFILE_MIN_HOST_MEMORY_BYTES
    ):
        raise ValueError(
            f"{selected} requires at least 56 GiB of physical host memory"
        )
    return selected, resources


def configured_firewall_mode(layout: ReleaseLayout) -> str:
    env = read_env(layout.node_env)
    # Missing means the mandatory managed behavior used by older node kits.
    return _require_firewall_mode(env.get("USDB_FIREWALL_MODE", "managed"))


def _resource_policy_updates(mode: str, caps: dict[str, str]) -> dict[str, str]:
    """Rebudget an existing automatic phase; only new policies start Bitcoin-only."""
    resource_mode({"USDB_RESOURCE_MODE": mode})
    caps = dict(caps)
    if mode == "auto" and caps.get("USDB_STORAGE_PROFILE") == "auto":
        from node_storage import storage_hint
        if not caps.get("USDB_DATA_ROOT"):
            raise ValueError("automatic disk selection requires a configured data root")
        caps["USDB_STORAGE_PROFILE"] = storage_hint(Path(caps["USDB_DATA_ROOT"]))["recommended_profile"]
    if caps.get("USDB_BOOTSTRAP_SCHEDULE", "auto") != "auto" and mode != "auto":
        raise ValueError("staged bootstrap requires automatic resource management")
    if caps.get("USDB_BOOTSTRAP_SCHEDULE") == "staged":
        caps.setdefault("USDB_STORAGE_PROFILE", "balanced")
    settings = {**resource_cap_defaults(caps), **caps, "USDB_RESOURCE_MODE": mode}
    if mode == "manual":
        settings["USDB_ORD_RESOURCE_POLICY"] = "fixed"
        settings["ORD_STARTUP_DEFERRED"] = "0"
        if settings.get("USDB_MINTING_ENABLED") == "1" and memory_bytes(settings.get("ORD_MEMORY_LIMIT", "4g"), "ORD_MEMORY_LIMIT") < 2 * 1024**3:
            settings.update(ORD_MEMORY_LIMIT=str(4 * 1024**3), ORD_INDEX_CACHE_BYTES=str(1024**3))
    if mode == "auto":
        # Explicit setup/recalculation opts in; merely activating a release
        # continues to validate the old persisted allocation unchanged.
        settings["USDB_ORD_RESOURCE_POLICY"] = "adaptive-v2"
        settings[POLICY_VERSION_KEY] = "2"
        if "USDB_ORD_MEMORY_CAP" not in caps:
            settings["USDB_ORD_MEMORY_CAP"] = "32g"
        # Enabling txindex/Ord is not a rollback of completed synchronization.
        current_phase = caps.get("USDB_RESOURCE_PHASE", "bitcoin") if resource_mode(caps) == "auto" else "bitcoin"
        if current_phase == "steady" and not runtime_policy(caps):
            current_phase = "catchup"
        settings["USDB_RESOURCE_PHASE"] = current_phase
        memory = effective_memory_bytes()
        for phase in resource_phases(settings):
            build_resource_plan(memory, phase, settings)
        settings.update(build_resource_plan(memory, current_phase, settings).environment())
    return settings


def _resource_state_path(layout: ReleaseLayout) -> Path:
    return layout.node_env.with_suffix(".resources.json")


def _read_resource_state(layout: ReleaseLayout) -> dict[str, Any]:
    """Read the durable transition journal; malformed state never authorizes a restart."""
    path = _resource_state_path(layout)
    if path.is_symlink():
        raise ValueError("resource transition state must not be a symlink")
    if not path.exists():
        return {}
    state = _load_json(path)
    if (state.get("schema_version") != "usdb-resource-state:v1"
            or state.get("bundle_id") != layout.bundle_id
            or state.get("phase") not in RESOURCE_PHASES
            or not isinstance(state.get("recover_services"), list)
            or any(service not in SERVICE_MEMORY_KEYS for service in state["recover_services"])
            or not isinstance(state.get("pending"), bool)):
        raise ValueError("invalid resource transition journal")
    return state


def _write_resource_state(layout: ReleaseLayout, state: dict[str, Any]) -> None:
    path = _resource_state_path(layout)
    _atomic_write_private(path, json.dumps(state, indent=2, sort_keys=True) + "\n")
    # Make the journal rename durable before issuing any service stop request.
    descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _resource_service_started(layout: ReleaseLayout, *services: str) -> None:
    """End planned-stop status once a restart was submitted; expose later failures."""
    state = _read_resource_state(layout)
    if state:
        state["recover_services"] = [name for name in state["recover_services"] if name not in services]
        _write_resource_state(layout, state)


def _resource_prepare_restart(layout: ReleaseLayout, *services: str) -> None:
    """Keep a partial chain startup resumable while its one-shot gates are rerun."""
    state = _read_resource_state(layout)
    if not state:
        env = read_env(layout.node_env)
        state = {"schema_version": "usdb-resource-state:v1", "bundle_id": layout.bundle_id,
                 "phase": env["USDB_RESOURCE_PHASE"], "pending": False,
                 "plan_id": _resource_plan_id(env, env["USDB_RESOURCE_PHASE"]),
                 "recover_services": []}
    state["recover_services"] = sorted(set(state["recover_services"]) | set(services))
    _write_resource_state(layout, state)


def _resource_cap_settings(env: dict[str, str], selected: dict[str, str]) -> dict[str, str]:
    """Adopt a new profile's defaults while retaining explicit custom ceilings."""
    previous = resource_cap_defaults(env)
    defaults = resource_cap_defaults(selected)
    changed = selected.get("USDB_STORAGE_PROFILE") != env.get("USDB_STORAGE_PROFILE")
    settings = {}
    for key, default in defaults.items():
        value = env.get(key, previous[key])
        if changed and key != "USDB_EXTERNAL_MEMORY_BUDGET":
            try:
                if memory_bytes(value, key) == memory_bytes(previous[key], key):
                    value = default
            except ValueError:
                # Keep an invalid old value visible, or let an explicit command
                # override repair it; validation still precedes persistence.
                pass
        settings[key] = value
    return settings


def set_resource_policy(layout: ReleaseLayout, mode: str, caps: dict[str, str]) -> None:
    """Opt into automatic transitions, or return to manual tuning, while stopped."""
    if not layout.node_env.is_file():
        raise ValueError("node is not configured; run 'usdb-node setup' first")
    if any(item.get("state") not in {"exited", "dead", "created"}
           for item in _collect_compose_services(layout).values()):
        raise ValueError("stop the node with usdb-node down before changing its resource policy")
    original = layout.node_env.read_text(encoding="utf-8")
    env = read_env(layout.node_env)
    if mode == "manual" and any(key in caps for key in POLICY_KEYS):
        raise ValueError("--storage-profile and --memory-percent require --mode auto")
    selected = {**env, **caps}
    if selected.get("USDB_STORAGE_PROFILE") == "auto":
        from node_storage import storage_hint
        selected["USDB_STORAGE_PROFILE"] = storage_hint(Path(env["USDB_DATA_ROOT"]))["recommended_profile"]
        caps = {**caps, "USDB_STORAGE_PROFILE": selected["USDB_STORAGE_PROFILE"]}
    settings = _resource_cap_settings(env, selected)
    updates = _resource_policy_updates(mode, {**{key: env[key] for key in (*POLICY_KEYS, "USDB_BOOTSTRAP_SCHEDULE") if key in env},
        **settings, **caps, "USDB_DATA_ROOT": env["USDB_DATA_ROOT"],
        **{key: env[key] for key in ("USDB_RESOURCE_MODE", "USDB_RESOURCE_PHASE", POLICY_VERSION_KEY,
                                   "USDB_RESOURCE_RUNTIME_BUDGET") if key in env},
        "USDB_MINTING_ENABLED": env.get("USDB_MINTING_ENABLED", "0"), "ORD_MEMORY_LIMIT": env.get("ORD_MEMORY_LIMIT", "4g"),
        "SNAPSHOT_MODE": env.get("SNAPSHOT_MODE", "none")})
    if mode == "manual" and resource_mode(env) == "auto":
        selected, resources = resolve_bitcoin_resource_profile(DEFAULT_BITCOIN_RESOURCE_PROFILE)
        updates.update({"BTC_RESOURCE_PROFILE": selected,
                        "BTC_MEMORY_LIMIT": resources["memory_limit"],
                        "BTC_MEMORY_SWAP_LIMIT": resources["memory_swap_limit"],
                        "BTC_DBCACHE_MB": resources["dbcache_mb"]})
    try:
        _atomic_write_private(layout.node_env, upsert_env(original, updates))
        _validate_node_config(layout, require_runtime=False, require_bitcoin_runtime=True)
        validate_resource_environment(read_env(layout.node_env), effective_memory_bytes())
    except BaseException:
        _atomic_write_private(layout.node_env, original)
        raise
    _resource_state_path(layout).unlink(missing_ok=True)


def set_query_mode(layout: ReleaseLayout, *, state_mode: str | None, tracing: str | None) -> None:
    """Change history retention and private HTTP tracing without changing node identity."""
    if not layout.node_env.is_file():
        raise ValueError("node is not configured; run 'usdb-node setup' first")
    if state_mode is None and tracing is None:
        raise ValueError("set-query-mode requires --state-mode or --tracing")
    if any(item.get("state") not in {"exited", "dead", "created"}
           for item in _collect_compose_services(layout).values()):
        raise ValueError("stop the node with usdb-node down before changing its query mode")
    original = layout.node_env.read_text(encoding="utf-8")
    env = read_env(layout.node_env)
    current_mode, current_tracing, remaining = chain_query_settings(env)
    if tracing not in {None, "on", "off"}:
        raise ValueError("tracing must be on or off")
    updates = {"USDB_CHAIN_GCMODE": state_mode if state_mode is not None else current_mode,
               "USDB_CHAIN_TRACING": current_tracing if tracing is None else str(int(tracing == "on"))}
    if "USDB_CHAIN_EXTRA_ARGS" in env:
        updates["USDB_CHAIN_EXTRA_ARGS"] = " ".join(remaining)
    try:
        _atomic_write_private(layout.node_env, upsert_env(original, updates))
        _validate_node_config(layout, require_runtime=False, require_bitcoin_runtime=True)
    except BaseException:
        _atomic_write_private(layout.node_env, original)
        raise


def print_query_mode(layout: ReleaseLayout, *, json_output: bool) -> None:
    """Report configured policy without claiming verified historical coverage."""
    env = read_env(layout.node_env)
    mode, tracing, _ = chain_query_settings(env)
    report = {"role": env.get("USDB_NODE_ROLE", "full"), "state_mode": mode,
              "private_http_tracing": tracing == "1", "historical_coverage": "unverified"}
    if json_output:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(f"Configured query mode: role={report['role']}, state={mode}, "
              f"private HTTP tracing={'on' if tracing == '1' else 'off'}")
        print("Historical coverage is unverified. Archive retains future states; it does not restore pruned history.")


def print_bootstrap_preview(layout: ReleaseLayout, args: argparse.Namespace) -> None:
    """Simulate a clean install, keeping the deployed plan and shrink diagnostics separate."""
    if layout.snapshot.get("status") != "native":
        raise ValueError("bootstrap schedule preview requires a native AssumeUTXO release")
    env = (read_env(layout.node_env) if layout.node_env.is_file() else
           {"SNAPSHOT_MODE": "assumeutxo", "USDB_RESOURCE_MODE": "auto"})
    if args.host_memory_gb is not None and not 0 < args.host_memory_gb * 1_000_000_000 < 2**63:
        raise ValueError("--host-memory-gb must be positive whole decimal GB within the signed byte range")
    host = effective_memory_bytes()
    memory = host if args.host_memory_gb is None else args.host_memory_gb * 1_000_000_000
    schedule = bootstrap.SCHEDULES[args.bootstrap_schedule]
    plans = bootstrap.preview(memory, schedule, env)
    phases = []
    for plan in plans:
        limits = {key: plan.limits[key] for key in sorted(plan.budgeted_keys)}
        phases.append(dict(phase=plan.phase, limits=limits, allowed_services=sorted(plan.allowed_services),
                           runtime_budget=plan.runtime_budget or ("compact" if plan.compact_runtime else "bootstrap"),
                           dbcache_mib=plan.dbcache_mib, external_services_bytes=plan.external_services_bytes,
                           bh_cache_bytes=plan.utxo_cache_bytes + plan.balance_cache_bytes if plan.phase != "bitcoin" else 0,
                           system_reserve_bytes=plan.reserve_bytes, budget_bytes=plan.total_bytes,
                           unallocated_bytes=memory - plan.total_bytes))
    report = dict(schema_version="usdb-node-bootstrap-preview:v1", preview_only=True,
                  mutually_exclusive_services=[["usdb-chain-init", "usdb-chain"]],
                  bootstrap_schedule=schedule.name, experimental=schedule != bootstrap.STANDARD,
                  effective_host_memory_bytes=host, preview_host_memory_bytes=memory,
                  minimum_net_memory_bytes=schedule.minimum_bytes, tip_stable_seconds=schedule.tip_stable_seconds,
                  storage_profile=plans[0].storage_profile, memory_percent=plans[0].memory_percent, phases=phases)
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
        return
    print(f"Fresh bootstrap preview only: {schedule.name}, {memory / 1e9:.2f} GB "
          f"(actual host: {host / 1e9:.2f} GB), {plans[0].storage_profile}, {plans[0].memory_percent}%")
    if report["experimental"]:
        print("Experimental budget only. Opt in with setup --bootstrap-schedule staged. No configuration changed.")
    print("Data handoff: verified snapshot and completed preparation" +
          (f", foreground tip stable for {schedule.tip_stable_seconds}s" if schedule.tip_stable_seconds else ""))
    for item in phases:
        limits = item["limits"]
        print(f"{item['phase']}/{item['runtime_budget']}: Core={limits['BTC_MEMORY_LIMIT'] / 2**30:.2f} GiB "
              f"(dbcache={item['dbcache_mib']} MiB), BH={limits.get('BH_MEMORY_LIMIT', 0) / 2**30:.2f} GiB "
              f"(cache={item['bh_cache_bytes'] / 2**30:.2f} GiB), system={_human_bytes(item['system_reserve_bytes'])}, "
              f"external={_human_bytes(item['external_services_bytes'])}, free budget={_human_bytes(item['unallocated_bytes'])}")
        print("  Allowed services: " + ", ".join(item["allowed_services"]))
        if "usdb-chain-init" in item["allowed_services"]:
            print("  Chain initialization and the chain process share one limit and must run separately.")


def print_resource_plan(layout: ReleaseLayout, *, json_output: bool) -> None:
    """Preview reachable phases without changing configured or running resources."""
    env = read_env(layout.node_env) if layout.node_env.is_file() else {}
    memory = effective_memory_bytes()
    import node_resource_lifecycle as lifecycle
    recovery, desired = lifecycle.inspect_recovery(layout, sys.modules[__name__], env, memory)
    preview = desired or env
    plans = []
    variants = []
    phases = () if recovery and not desired else resource_phases(preview)
    for phase in phases:
        variants.append((phase, preview))
        if (phase == "catchup" and preview.get("USDB_ORD_RESOURCE_POLICY") == "adaptive-v2"
                and preview.get("USDB_MINTING_ENABLED") == "1"
                and preview.get("USDB_RESOURCE_RUNTIME_BUDGET") not in {"core-ready", "runtime-ready"}):
            budget = ("runtime-ready" if preview.get("USDB_RESOURCE_RUNTIME_BUDGET") in
                      {"compact", "core-catchup"} or memory < MIN_HOST_MEMORY_BYTES else "core-ready")
            variants.append((phase, {**preview, "USDB_RESOURCE_RUNTIME_BUDGET": budget}))
    for phase, settings in variants:
        plan = build_resource_plan(memory, phase, settings)
        ord_cache = None
        if "ORD_MEMORY_LIMIT" in plan.limits:
            ord_cache = plan.ord_cache_bytes
            if ord_cache is None:
                ord_cache = memory_bytes(env.get("ORD_INDEX_CACHE_BYTES", str(1024**3)), "ORD_INDEX_CACHE_BYTES")
        plans.append({"phase": phase, "limits": plan.limits,
                      "runtime_budget": plan.environment().get("USDB_RESOURCE_RUNTIME_BUDGET"),
                      "external_services_bytes": plan.external_services_bytes,
                      "system_reserve_bytes": plan.reserve_bytes,
                      "budget_bytes": plan.total_bytes,
                      "node_pool_bytes": memory - plan.reserve_bytes - plan.external_services_bytes,
                      "unallocated_bytes": memory - plan.total_bytes,
                      "ord_deferred": plan.ord_deferred,
                      "dbcache_mib": plan.dbcache_mib,
                      "utxo_cache_bytes": plan.utxo_cache_bytes,
                      "balance_cache_bytes": plan.balance_cache_bytes,
                      "ord_cache_bytes": ord_cache,
                      "ord_steady_cache_bytes": plan.ord_steady_cache_bytes})
    report = {"mode": resource_mode(env), "effective_host_memory_bytes": memory,
              "policy_version": env.get(POLICY_VERSION_KEY, "1"),
              "runtime_budget": env.get("USDB_RESOURCE_RUNTIME_BUDGET"),
              "storage_profile": env.get("USDB_STORAGE_PROFILE", "legacy"),
              "memory_percent": env.get("USDB_RESOURCE_MEMORY_PERCENT"),
              "configured_host_memory_bytes": env.get("USDB_RESOURCE_HOST_MEMORY_BYTES"),
              "configured_phase": env.get("USDB_RESOURCE_PHASE"),
              "bootstrap_schedule": env.get("USDB_BOOTSTRAP_SCHEDULE", "auto"),
              "caps": {key: env.get(key, value) for key, value in resource_cap_defaults(env).items()},
              "phases": plans}
    if recovery:
        report["recovery"] = recovery
    if json_output:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        print(f"Resource policy: {report['mode']}; effective host memory: {_human_bytes(memory)}")
        if recovery:
            print(lifecycle.recovery_summary(recovery))
        if runtime_policy(env):
            print(f"Policy v2: phase={report['configured_phase']}; runtime budget={report['runtime_budget']}. "
                  f"Schedule={report['bootstrap_schedule']}. Fresh bootstrap requires "
                  f"{bootstrap.SCHEDULES[report['bootstrap_schedule']].minimum_bytes // 10**9} GB; "
                  "resumed catchup/steady requires at least 16 GB.")
        print(f"Storage profile: {report['storage_profile']}; node memory percentage: {report['memory_percent'] or 'legacy formula'}")
        print("Budgets use effective host/cgroup RAM minus external reserve, not fluctuating MemAvailable.")
        if plans:
            print(f"Node memory pool: {_human_bytes(plans[0]['node_pool_bytes'])}; shared by active node services.")
        for item in plans:
            limits = item["limits"]
            label = item["phase"]
            if label == "catchup" and item["runtime_budget"]:
                label += "/" + item["runtime_budget"]
            ord_summary = (f"Ord={_human_bytes(limits['ORD_MEMORY_LIMIT'])} "
                           f"(cache={_human_bytes(item['ord_cache_bytes'])}), " if "ORD_MEMORY_LIMIT" in limits else "")
            bh_summary = "" if item["phase"] == "bitcoin" else f"balance-history={_human_bytes(limits['BH_MEMORY_LIMIT'])}, "
            print(f"{label:<10} Bitcoin={_human_bytes(limits['BTC_MEMORY_LIMIT'])} "
                  f"(dbcache={_human_bytes(item['dbcache_mib'] * 1024**2)}), "
                  f"{bh_summary}"
                  f"{ord_summary}"
                  f"external-services={_human_bytes(item['external_services_bytes'])}, "
                  f"system reserve={_human_bytes(item['system_reserve_bytes'])}, "
                  f"unallocated={_human_bytes(item['unallocated_bytes'])}, "
                  f"total including reserve={_human_bytes(item['budget_bytes'])}")
            if item["phase"] == "bitcoin":
                print("           BH/indexer/chain are not running or charged to this phase's memory pool.")
            if item["ord_deferred"]:
                print("           Ord supervisor only; indexing waits for catch-up resources.")
            elif item["ord_steady_cache_bytes"] is not None:
                print(f"           Ord cache: catch-up {_human_bytes(item['ord_cache_bytes'])}, "
                      f"caught-up {_human_bytes(item['ord_steady_cache_bytes'])}; "
                      "container ceiling stays reserved for catch-up and file cache.")


def detect_ssh_server_port(environment: dict[str, str] | None = None) -> int:
    values = os.environ if environment is None else environment
    connection = values.get("SSH_CONNECTION", "").split()
    if len(connection) == 4:
        try:
            return _require_port("detected SSH server port", int(connection[3]))
        except ValueError:
            pass
    return 22


def default_docker_user() -> str:
    # USER and LOGNAME may still refer to the invoking administrator.
    return "" if os.geteuid() == 0 else pwd.getpwuid(os.geteuid()).pw_name


def _docker_session_pending() -> bool:
    """Compare account membership with the groups inherited by this process."""
    if os.geteuid() == 0:
        return False
    try:
        docker_gid = grp.getgrnam("docker").gr_gid
    except KeyError:
        return False
    account = pwd.getpwuid(os.getuid())
    return (
        docker_gid in os.getgrouplist(account.pw_name, account.pw_gid)
        and docker_gid not in {*os.getgroups(), os.getegid()}
    )


def _warn_pending_docker_session() -> bool:
    """Explain how the operator can refresh a session after host installation."""
    if not _docker_session_pending():
        return False
    print(
        "WARN Docker session: your account belongs to the docker group, but this "
        "terminal has not acquired it. Before doctor/up, log out and back in, or "
        "run 'newgrp docker' and continue in the new shell. "
        "Use 'exit' to leave that shell; other existing sessions remain unchanged."
    )
    return True


def default_bitcoin_rpc_user(layout: ReleaseLayout, hostname: str | None = None) -> str:
    host = hostname if hostname is not None else socket.gethostname()
    normalized = re.sub(r"[^A-Za-z0-9._-]+", "-", host).strip("-._") or "node"
    return f"{layout.bundle_id}-{normalized}"[:96].rstrip("-._")


def _data_directories(layout: ReleaseLayout, data_root: Path) -> dict[str, Path]:
    return build_persistent_data_paths(
        data_root,
        layout.network_identity,
        layout.runtime_compatibility,
    )


def _dataset_marker_content(service: str, layout: ReleaseLayout) -> str:
    identity = build_dataset_identity(service, layout.runtime_compatibility)
    return json.dumps(identity, indent=2, sort_keys=True) + "\n"


def _initialize_dataset_directory(path: Path, service: str, layout: ReleaseLayout) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    path.chmod(0o700)
    marker = path / DATASET_IDENTITY_FILE
    expected = _dataset_marker_content(service, layout)
    if marker.exists():
        if not marker.is_file() or marker.is_symlink():
            raise ValueError(f"dataset identity marker is not a regular file: {marker}")
        if marker.read_text(encoding="utf-8") != expected:
            raise ValueError(
                f"dataset identity mismatch for {service} at {path}; use a separate "
                "data root or rebuild the dataset"
            )
        return
    if any(path.iterdir()):
        raise ValueError(
            f"refusing to adopt non-empty unmarked {service} data directory: {path}; "
            "use the original release or an explicit reviewed migration"
        )
    _atomic_write_public(marker, expected)


def _validate_dataset_directories(layout: ReleaseLayout, env: dict[str, str]) -> None:
    layout_version = env.get("USDB_DATA_LAYOUT", "")
    if layout_version != DATA_LAYOUT_VERSION:
        raise ValueError(
            "legacy node data layout cannot be activated by this release; keep the old "
            "release or create a new node configuration and rebuild explicitly"
        )
    expected_compatibility_id = layout.runtime_compatibility["compatibility_id"]
    if env.get("USDB_RUNTIME_COMPATIBILITY_ID") != expected_compatibility_id:
        raise ValueError(
            "node runtime compatibility ID does not match this release; "
            f"configured={env.get('USDB_RUNTIME_COMPATIBILITY_ID', '<missing>')}, "
            f"target={expected_compatibility_id}; automatic data migration is not supported. "
            "Run usdb-node upgrade-plan to inspect component reuse and rebuild requirements"
        )
    for key, service in PERSISTENT_DATA_SERVICES.items():
        data_dir = Path(env.get(key, "")).expanduser().resolve()
        marker = data_dir / DATASET_IDENTITY_FILE
        if not marker.is_file() or marker.is_symlink():
            raise ValueError(f"dataset identity marker is missing or invalid: {marker}")
        if marker.read_text(encoding="utf-8") != _dataset_marker_content(service, layout):
            raise ValueError(
                f"dataset identity mismatch for {service} at {data_dir}; rebuild is required"
            )


def _validate_node_config(
    layout: ReleaseLayout,
    *,
    require_runtime: bool,
    require_bitcoin_runtime: bool,
    require_snapshot_artifacts: bool = True,
    allow_pending_upgrade: bool = False,
) -> None:
    if not allow_pending_upgrade:
        import node_upgrade
        node_upgrade.ensure_no_pending(layout)
    network = validate_network_bundle(layout.bundle_dir)
    env = read_env(layout.node_env)
    _validate_dataset_directories(layout, env)
    expected_paths = _data_directories(layout, Path(env.get("USDB_DATA_ROOT", "")))
    validate_node_env(
        layout.node_env,
        network,
        require_runtime,
        require_bitcoin_runtime,
        expected_paths,
        layout.runtime_compatibility["compatibility_id"],
        require_snapshot_artifacts=require_snapshot_artifacts,
    )


def configure_node(
    layout: ReleaseLayout,
    *,
    data_root: Path,
    role: str,
    miner_address: str,
    miner_threads: int,
    bootnodes: str | None = None,
    nat: str,
    bitcoin_rpc_user: str | None,
    bitcoin_p2p: str,
    ssh_port: int = 22,
    firewall_mode: str = "external",
    select_snapshot: bool = False,
    bitcoin_resource_profile: str = DEFAULT_BITCOIN_RESOURCE_PROFILE,
    resource_management: str = "manual",
    resource_caps: dict[str, str] | None = None,
    p2p_options: dict[str, Any] | None = None,
    expected_p2p: dict[str, str] | None = None,
    explorer_queries: bool = False,
    minting: bool = False,
    monitor: bool = True,
) -> Path:
    """Create node configuration, optionally enabling both full Explorer RPC capabilities.

    expected_p2p pins the setup preview: recheck selection before writing any files.
    """
    if layout.node_env.exists():
        raise ValueError(
            f"refusing to replace existing node configuration: {layout.node_env}; "
            "use set-role for role changes"
        )
    if role == "miner":
        raise ValueError("Configure a full node first; use usdb-node mining enable after upstream and chain initialization")
    _require_role(role, miner_address, miner_threads)
    bootnodes = resolve_bootnodes(layout.bundle_dir, layout.bundle_id, bootnodes)
    p2p_updates = {}
    if p2p_options is not None:
        import usdb_p2p
        p2p_updates, reason = usdb_p2p.select(**p2p_options)
        if expected_p2p is not None and p2p_updates != expected_p2p:
            raise ValueError("P2P_HOST_CHANGED: address family or advertised endpoints changed after the setup preview; rerun setup to review them before writing configuration")
        if expected_p2p is None:
            print(usdb_p2p.selection_report(p2p_updates, reason, bootnodes=bootnodes), file=sys.stderr)
    if bitcoin_p2p not in {"private", "public"}:
        raise ValueError("bitcoin P2P mode must be private or public")
    _require_firewall_choice(layout, firewall_mode)
    _require_port("operator SSH port", ssh_port)
    bitcoin_profile, bitcoin_resources = resolve_bitcoin_resource_profile(
        bitcoin_resource_profile if resource_management == "manual" else DEFAULT_BITCOIN_RESOURCE_PROFILE
    )
    native = layout.snapshot.get("contract") if layout.snapshot.get("status") == "native" else None
    if native is not None and select_snapshot:
        raise ValueError("Native releases cannot select a legacy database snapshot")
    if (resource_caps or {}).get("USDB_BOOTSTRAP_SCHEDULE") == "staged" and explorer_queries:
        raise ValueError("staged bootstrap cannot enable archive or tracing")
    resource_updates = _resource_policy_updates(resource_management, {
        **(resource_caps or {}), "USDB_DATA_ROOT": str(data_root.expanduser().resolve()),
        "USDB_MINTING_ENABLED": str(int(minting)), **({"SNAPSHOT_MODE": "assumeutxo"} if native else {})})
    query_updates = {"USDB_CHAIN_GCMODE": "archive" if explorer_queries else "full",
                     "USDB_CHAIN_TRACING": "1" if explorer_queries else "0"}
    import usdb_minting
    if minting:
        _validate_data_root_capacity(data_root, layout=layout, extra_bytes=usdb_minting.MIN_NEW_INDEX_FREE_BYTES)
    else:
        _validate_data_root_capacity(data_root, layout=layout)
    root = data_root.expanduser().resolve()
    minting_updates = usdb_minting.environment(root, minting, legacy_txindex="0" if native else "1")
    minting_updates.update({key: resource_updates[key] for key in ("ORD_MEMORY_LIMIT", "ORD_INDEX_CACHE_BYTES", "ORD_STARTUP_DEFERRED")
                            if key in resource_updates})
    import node_network_switch
    node_network_switch.reconcile(layout, sys.modules[__name__], data_root=root)
    usdb_minting.prepare({**resource_updates, **minting_updates, "USDB_DATA_ROOT": str(root)})
    secure_dir = network_secure_dir(root, layout.bundle_id)
    snapshot_dir = snapshot_artifact_dir(root)
    rpcauth_path = secure_dir / "bitcoin-mainnet-rpcauth"
    data_directories = _data_directories(layout, root)
    native_updates = {}
    if native is not None:
        from assumeutxo_deployment import environment
        native_updates = environment(native, root, layout.bundle_id)
        for key in ("BTC_ASSUMEUTXO_ARTIFACT_HOST_DIR", "BTC_ASSUMEUTXO_STATE_HOST_DIR"):
            path = Path(native_updates[key])
            if path.is_symlink():
                raise ValueError(f"Refusing a symlink for {key}")
            path.mkdir(mode=0o755, parents=True, exist_ok=True)
    for path, mode in ((secure_dir, 0o700), (snapshot_dir, 0o755)):
        path.mkdir(mode=mode, parents=True, exist_ok=True)
        path.chmod(mode)
    for key, path in data_directories.items():
        _initialize_dataset_directory(path, PERSISTENT_DATA_SERVICES[key], layout)

    credentials_created = False
    try:
        credentials = generate_rpcauth(
            bitcoin_rpc_user or default_bitcoin_rpc_user(layout),
            rpcauth_path,
        )
        credentials_created = True
        template_path = layout.bundle_dir / "node.env.example"
        updates = {
            **layout.images,
            "USDB_DATA_ROOT": str(root),
            "USDB_DATA_LAYOUT": DATA_LAYOUT_VERSION,
            "USDB_RUNTIME_COMPATIBILITY_ID": layout.runtime_compatibility[
                "compatibility_id"
            ],
            **{key: str(path) for key, path in data_directories.items()},
            "BTC_RPCAUTH_HOST_FILE": str(rpcauth_path),
            "BTC_RPC_USER": credentials["username"],
            "BTC_RPC_PASSWORD": credentials["password"],
            "BTC_P2P_BIND_ADDRESS": "0.0.0.0" if bitcoin_p2p == "public" else "127.0.0.1",
            "USDB_FIREWALL_MODE": firewall_mode,
            "USDB_OPERATOR_SSH_PORT": str(ssh_port),
            "BTC_CONTAINER_UID": str(os.getuid()),
            "BTC_CONTAINER_GID": str(os.getgid()),
            "BTC_RESOURCE_PROFILE": bitcoin_profile,
            "BTC_MEMORY_LIMIT": bitcoin_resources["memory_limit"],
            "BTC_MEMORY_SWAP_LIMIT": bitcoin_resources["memory_swap_limit"],
            "BTC_DBCACHE_MB": bitcoin_resources["dbcache_mb"],
            **resource_updates,
            "BH_SNAPSHOT_HOST_DIR": str(snapshot_dir),
            "USDB_NODE_ROLE": role,
            "USDB_BOOTNODES": bootnodes,
            "USDB_NAT": nat,
            "USDB_MINER_ADDRESS": miner_address,
            "USDB_MINER_THREADS": str(miner_threads),
            "USDB_MINER_ANCHOR_GAP": "2",
        }
        if select_snapshot:
            updates.update(
                _snapshot_env_updates(
                    _approved_snapshot_record(layout),
                    layout.snapshot["record"]["url"],
                )
            )
        content = render_env(template_path.read_text(encoding="utf-8"),
                             {key: value for key, value in updates.items() if key not in resource_updates})
        # Persist operator-local policies even when the immutable bundle template
        # does not yet contain these fields, including the resolved P2P family.
        content = upsert_env(content, {**resource_updates, **query_updates, **native_updates, **p2p_updates, **minting_updates,
                                      "USDB_MONITOR_ENABLED": "1" if monitor else "0"})
        _atomic_write_private(layout.node_env, content)
        _validate_node_config(
            layout,
            require_runtime=False,
            require_bitcoin_runtime=True,
        )
    except BaseException:
        layout.node_env.unlink(missing_ok=True)
        if credentials_created:
            rpcauth_path.unlink(missing_ok=True)
        raise
    return layout.node_env


def _prompt(label: str, *, default: str = "", input_fn: Any = input) -> str:
    suffix = f" [{default}]" if default else ""
    value = input_fn(f"{label}{suffix}: ").strip()
    return value or default


def _prompt_choice(
    label: str,
    choices: tuple[str, ...],
    *,
    default: str,
    input_fn: Any,
    output: Any,
) -> str:
    while True:
        value = _prompt(
            f"{label} ({'/'.join(choices)})",
            default=default,
            input_fn=input_fn,
        ).lower()
        if value in choices:
            return value
        print(f"Choose one of: {', '.join(choices)}", file=output)


def _prompt_yes_no(label: str, *, default: bool, input_fn: Any, output: Any) -> bool:
    default_text = "Y/n" if default else "y/N"
    while True:
        value = input_fn(f"{label} [{default_text}]: ").strip().lower()
        if not value:
            return default
        if value in {"y", "yes"}:
            return True
        if value in {"n", "no"}:
            return False
        print("Enter yes or no.", file=output)


def _human_bytes(value: int) -> str:
    size = float(value)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024 or unit == "TiB":
            return f"{size:.1f} {unit}"
        size /= 1024
    raise AssertionError("unreachable")


def _snapshot_required_free_bytes(snapshot: dict[str, Any]) -> int:
    download_size = snapshot["total_download_size_bytes"]
    database_size = snapshot["snapshot_db_size_bytes"]
    safety_margin = max(64 * 1024**3, database_size // 5)
    return download_size + database_size + safety_margin


def _data_root_capacity(path: Path) -> DataRootCapacity:
    candidate = path.expanduser().resolve()
    while not candidate.exists() and candidate != candidate.parent:
        candidate = candidate.parent
    if not candidate.is_dir():
        raise ValueError(f"data root must be a directory: {candidate}")
    usage = shutil.disk_usage(candidate)
    return DataRootCapacity(
        filesystem_path=candidate,
        total_bytes=usage.total,
        free_bytes=usage.free,
    )


def _inspect_data_root_capacity(path: Path, *, layout: ReleaseLayout | None = None,
                                extra_bytes: int = 0) -> DataRootCapacity:
    """Apply only measurable, compatible Core reuse to the free-space budget."""
    from node_storage import MIN_REBUILD_FREE_BYTES, retained_bitcoin_bytes
    capacity = _data_root_capacity(path)
    retained, note = 0, ""
    root = path.expanduser().resolve()
    if layout is not None and (root / "datasets/bitcoin").exists():
        bitcoin = _data_directories(layout, root)["BTC_NODE_DATA_HOST_DIR"]
        retained, note = retained_bitcoin_bytes(root, bitcoin, DATASET_IDENTITY_FILE,
                                              _dataset_marker_content("bitcoin_core", layout))
    credit = min(retained, MIN_DATA_ROOT_BYTES - MIN_REBUILD_FREE_BYTES)
    return replace(capacity, retained_bitcoin_bytes=retained, reuse_note=note,
                   required_free_bytes=MIN_DATA_ROOT_BYTES - credit + extra_bytes,
                   recommended_free_bytes=RECOMMENDED_DATA_ROOT_BYTES - credit + extra_bytes)


def _print_data_root_capacity(path: Path, capacity: DataRootCapacity, *, extra_bytes: int, output: Any) -> None:
    """Show actual filesystem figures and the admission budget before accepting a path."""
    print(f"Data root: {path.expanduser().resolve()}", file=output)
    print(f"  Filesystem measured at: {capacity.filesystem_path}", file=output)
    print(f"  Total capacity: {_human_bytes(capacity.total_bytes)}", file=output)
    print(f"  Available now: {_human_bytes(capacity.free_bytes)}", file=output)
    print(f"  Required total capacity: {_human_bytes(MIN_DATA_ROOT_BYTES + extra_bytes)}", file=output)
    if capacity.retained_bitcoin_bytes:
        credit = MIN_DATA_ROOT_BYTES + extra_bytes - capacity.required_free_bytes
        print(f"  Retained Bitcoin stores: {_human_bytes(capacity.retained_bitcoin_bytes)}; "
              f"capacity allowance: {_human_bytes(credit)}", file=output)
        print("  Rebuild free-space floor: 512 GiB for BH/indexer, bootstrap work and growth; Ord is additional.", file=output)
    if extra_bytes:
        print(f"  Additional Ord budget: {_human_bytes(extra_bytes)}", file=output)
    print(f"  Required/recommended free: {_human_bytes(capacity.required_free_bytes)} / "
          f"{_human_bytes(capacity.recommended_free_bytes)}", file=output)
    if capacity.reuse_note:
        print(f"  Warning: {capacity.reuse_note}", file=output)


def _validate_data_root_capacity(path: Path, *, layout: ReleaseLayout | None = None,
                                 extra_bytes: int = 0, output: Any = None) -> DataRootCapacity:
    """Keep total capacity, rebuilding headroom and optional Ord admission mandatory."""
    capacity = _inspect_data_root_capacity(path, layout=layout, extra_bytes=extra_bytes)
    if output is not None:
        _print_data_root_capacity(path, capacity, extra_bytes=extra_bytes, output=output)
    required = MIN_DATA_ROOT_BYTES + extra_bytes
    detail = f" ({_human_bytes(MIN_DATA_ROOT_BYTES)} base node + {_human_bytes(extra_bytes)} for Ord)" if extra_bytes else ""
    if capacity.total_bytes < required:
        raise ValueError(
            f"data root filesystem is too small: {capacity.filesystem_path} has "
            f"{_human_bytes(capacity.total_bytes)} total; at least "
            f"{_human_bytes(required)}{detail} is required"
        )
    if capacity.free_bytes < capacity.required_free_bytes:
        raise ValueError(
            f"data root filesystem has insufficient available space: "
            f"{capacity.filesystem_path} has {_human_bytes(capacity.free_bytes)} free; "
            f"at least {_human_bytes(capacity.required_free_bytes)} is required before setup "
            f"({_human_bytes(capacity.required_free_bytes - capacity.free_bytes)} short){detail}"
        )
    if output is not None and (capacity.total_bytes < RECOMMENDED_DATA_ROOT_BYTES + extra_bytes
                              or capacity.free_bytes < capacity.recommended_free_bytes):
        print("  Warning: filesystem meets the hard minimum but is below the recommended long-running headroom.", file=output)
    return capacity


def _select_data_root(layout: ReleaseLayout, *, default: Path, input_fn: Any, output: Any,
                      extra_bytes: int = 0) -> Path:
    """Keep prompting until a measured directory passes; never offer a bypass."""
    print("Default data directory capacity:", file=output)
    try:
        capacity = _inspect_data_root_capacity(default, layout=layout, extra_bytes=extra_bytes)
        _print_data_root_capacity(default, capacity, extra_bytes=extra_bytes, output=output)
    except (OSError, ValueError) as error:
        print(f"  Cannot inspect default directory: {error}", file=output)
    while True:
        try:
            selected = Path(_prompt("Host data root", default=str(default), input_fn=input_fn))
        except EOFError as error:
            raise ValueError("setup cancelled; no configuration was written") from error
        try:
            _validate_data_root_capacity(selected, layout=layout, extra_bytes=extra_bytes, output=output)
            return selected
        except (OSError, ValueError) as error:
            print(f"Cannot use this data directory: {error}", file=output)
            print("Enter another directory on a mounted data disk, or free space and retry. "
                  "This check cannot be skipped; press Ctrl+C to exit without saving.", file=output)
            default = selected


def _disk_free_bytes(path: Path) -> int:
    return _data_root_capacity(path).free_bytes


def setup_node(
    layout: ReleaseLayout,
    *,
    input_fn: Any = input,
    output: Any = sys.stdout,
    bitcoin_resource_profile: str | None = None,
    resource_management: str | None = None,
    resource_caps: dict[str, str] | None = None,
    p2p_options: dict[str, Any] | None = None,
) -> SetupResult:
    if layout.node_env.exists() or layout.node_env.is_symlink():
        import usdb_setup
        usdb_setup.edit(layout, sys.modules[__name__], input_fn=input_fn, output=output,
                        resource_mode=resource_management, bitcoin_profile=bitcoin_resource_profile,
                        caps=resource_caps, p2p_options=p2p_options)
        return SetupResult(layout.node_env, False, False, edited=True)
    bitcoin_resource_profile = bitcoin_resource_profile or DEFAULT_BITCOIN_RESOURCE_PROFILE
    resource_management = resource_management or "manual"
    print(f"USDB node setup for immutable release {layout.release_id}", file=output)
    data_root = _select_data_root(layout, default=Path.home() / ".usdb", input_fn=input_fn, output=output)
    if resource_management == "auto":
        from node_storage import storage_hint
        hint = storage_hint(data_root)
        print(f"Data disk hint: {hint['kind']}; devices: {', '.join(hint['devices']) or 'unknown'}. "
              "Virtual/network storage may require an explicit slow-disk choice.", file=output)
        requested = (resource_caps or {}).get("USDB_STORAGE_PROFILE", "auto")
        selected = _prompt_choice("Storage resource profile", ("auto", *STORAGE_PROFILES),
            default=requested, input_fn=input_fn, output=output)
        resource_caps = {**(resource_caps or {}), "USDB_STORAGE_PROFILE": selected,
                         "USDB_DATA_ROOT": str(data_root)}
        while True:
            percent = _prompt("Node memory budget percent (80-90)",
                default=resource_caps.get("USDB_RESOURCE_MEMORY_PERCENT", DEFAULT_MEMORY_PERCENT), input_fn=input_fn)
            if percent.isascii() and percent.isdigit() and 80 <= int(percent) <= 90:
                resource_caps["USDB_RESOURCE_MEMORY_PERCENT"] = percent
                break
            print("Enter an integer from 80 to 90; at least 4 GiB stays reserved for the system.", file=output)
        print("Memory pool: effective host/cgroup RAM minus external reservation, then the selected percentage; "
              "system reserve is at least 4 GiB. Dedicated node use is recommended.", file=output)
    host_memory_bytes = _host_memory_bytes()
    bitcoin_profile, bitcoin_resources = resolve_bitcoin_resource_profile(
        bitcoin_resource_profile if resource_management == "manual" else DEFAULT_BITCOIN_RESOURCE_PROFILE,
        host_memory_bytes=host_memory_bytes,
    )
    if resource_management == "auto":
        managed = _resource_policy_updates(resource_management, {**(resource_caps or {}),
            "SNAPSHOT_MODE": "assumeutxo" if layout.snapshot.get("status") == "native" else "none"})
        bitcoin_profile = managed["BTC_RESOURCE_PROFILE"]
        bitcoin_resources = {"memory_limit": managed["BTC_MEMORY_LIMIT"],
                             "memory_swap_limit": managed["BTC_MEMORY_SWAP_LIMIT"],
                             "dbcache_mb": managed["BTC_DBCACHE_MB"]}
        print(f"Automatic whole-node resources: {managed.get('USDB_STORAGE_PROFILE', 'legacy')}; bitcoin -> overlap -> catchup -> steady.", file=output)
        if managed.get("USDB_BOOTSTRAP_SCHEDULE") == "staged":
            print("Experimental staged bootstrap: full state, no minting or tracing, 60s stable Core tip required.", file=output)
        print(f"Balance-history memory cap: {managed['USDB_BH_MEMORY_CAP']}", file=output)
    print("Bitcoin resource profile:", file=output)
    print(f"  Selected: {bitcoin_profile}", file=output)
    print(f"  Host memory: {_human_bytes(host_memory_bytes)}", file=output)
    print(f"  Container limit: {_human_bytes(memory_bytes(bitcoin_resources['memory_limit'], 'BTC_MEMORY_LIMIT'))}", file=output)
    print(
        "  Memory + swap limit: "
        f"{_human_bytes(memory_bytes(bitcoin_resources['memory_swap_limit'], 'BTC_MEMORY_SWAP_LIMIT'))}",
        file=output,
    )
    print(f"  Bitcoin dbcache: {_human_bytes(int(bitcoin_resources['dbcache_mb']) * 1024**2)}", file=output)
    if bitcoin_profile == IBD_BITCOIN_RESOURCE_PROFILE:
        print(
            "  Temporary profile: switch to performance-64g after IBD and txindex complete.",
            file=output,
        )
    role = _prompt_choice(
        "Node role",
        ("full", "bootnode"),
        default="full",
        input_fn=input_fn,
        output=output,
    )
    miner_address = ""
    miner_threads = 1
    print("Enable mining after the full node is ready with usdb-node mining enable --address ADDRESS.", file=output)
    default_seeds = load_bootnodes(layout.bundle_dir, layout.bundle_id)
    print(f"Default network seeds ({len(default_seeds)}):", file=output)
    for seed in default_seeds:
        print(f"  {seed}", file=output)
    seed_choice = _prompt("Seed enode(s), comma separated; 'default' uses the list above, 'none' disables seeds",
                          default="default" if default_seeds else "none", input_fn=input_fn)
    if seed_choice.lower() == "default":
        bootnodes = ",".join(default_seeds)
    elif seed_choice.lower() == "none":
        bootnodes = ""
    else:
        bootnodes = ",".join(parse_seeds(seed_choice))
    if not bootnodes:
        print("No seed configured: upstream sync can proceed; network membership will remain SEED_REQUIRED. "
              "Only the network founder uses mining enable --first-node.", file=output)
    import usdb_p2p
    p2p_options = {"requested": "auto", **{key: value for key, value in (p2p_options or {}).items() if value is not None}}
    print("Choose dual/ipv6 when IPv6 is required; auto may fall back to IPv4 if host checks fail.", file=output)
    p2p_options["requested"] = _prompt_choice(
        "USDB P2P address family", usdb_p2p.FAMILIES,
        default=p2p_options["requested"], input_fn=input_fn, output=output,
    )
    try:
        p2p_updates, p2p_reason = usdb_p2p.select(**p2p_options)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(usdb_p2p.diagnostic_guidance(str(error)), file=output)
        raise
    explorer_queries = _prompt_yes_no(
        "Provide full Explorer support (archive + private tracing)",
        default=False,
        input_fn=input_fn,
        output=output,
    )
    if explorer_queries:
        print("Archive retains historical states and uses more disk; it does not restore pruned history.", file=output)
        print("This enables private node RPC capabilities only; deploy usdb-explorer separately.", file=output)
    minting = _prompt_yes_no(
        "Enable local minting backend (txindex + private Ord)",
        default=False, input_fn=input_fn, output=output,
    )
    if minting:
        import usdb_minting
        print("Ord uses the selected resource policy and requires 300 GiB additional free disk for a new index.", file=output)
        print("The 300 GiB admission budget includes headroom; the separate runtime free-space floor is 50 GiB. "
              "Bitcoin txindex and other service growth need additional capacity.", file=output)
        try:
            _validate_data_root_capacity(data_root, layout=layout,
                                        extra_bytes=usdb_minting.MIN_NEW_INDEX_FREE_BYTES, output=output)
        except (OSError, ValueError) as error:
            print(f"Cannot enable Ord at this data directory: {error}", file=output)
            data_root = _select_data_root(layout, default=data_root, input_fn=input_fn, output=output,
                                          extra_bytes=usdb_minting.MIN_NEW_INDEX_FREE_BYTES)
            if resource_management == "auto":
                resource_caps["USDB_DATA_ROOT"] = str(data_root)
                hint = storage_hint(data_root)
                print(f"Selected data disk hint: {hint['kind']}; recommended profile: {hint['recommended_profile']}", file=output)
        print("Data-disk capacity check passed. Bitcoin history and txindex must finish before Ord starts.", file=output)
        print("Node synchronization remains independent; production wallet signing is not enabled by this option.", file=output)
        if resource_management == "auto":
            preview = _resource_policy_updates("auto", {**(resource_caps or {}), "USDB_MINTING_ENABLED": "1",
                "SNAPSHOT_MODE": "assumeutxo" if layout.snapshot.get("status") == "native" else "none"})
            print(f"Revised Bitcoin startup ceiling: {_human_bytes(int(preview['BTC_MEMORY_LIMIT']))}; "
                  f"Ord supervisor: {_human_bytes(int(preview['ORD_MEMORY_LIMIT']))}. "
                  "Full indexing budget is applied at the catchup resource phase.", file=output)
    bitcoin_public = _prompt_yes_no(
        "Accept inbound Bitcoin peers on TCP/8333",
        default=False,
        input_fn=input_fn,
        output=output,
    )
    import node_operator
    if node_operator.managed(controller_unit_path(layout)):
        print("Dedicated operator: the administrator manages the host firewall externally.", file=output)
        manage_firewall = False
    else:
        manage_firewall = _prompt_yes_no(
            "Manage this host firewall with the bundled UFW profile",
            default=False,
            input_fn=input_fn,
            output=output,
        )
    firewall_mode = "managed" if manage_firewall else "external"
    ssh_port = detect_ssh_server_port()
    if manage_firewall:
        ssh_port_text = _prompt(
            "Operator SSH server port",
            default=str(ssh_port),
            input_fn=input_fn,
        )
        try:
            ssh_port = _require_port("operator SSH port", int(ssh_port_text))
        except ValueError as error:
            raise ValueError("operator SSH port must be an integer between 1 and 65535") from error
    install_snapshot = False
    snapshot = layout.snapshot
    if snapshot.get("status") == "native":
        print(f"Native AssumeUTXO bootstrap: B={snapshot['contract']['snapshot']['base_height']}, G={snapshot['contract']['origin_height']}; Core/BH import and replay run under the controller.", file=output)
    if snapshot.get("status") == "available":
        required_free = _snapshot_required_free_bytes(snapshot)
        available_free = _disk_free_bytes(data_root)
        print("", file=output)
        print("Release-approved balance-history snapshot:", file=output)
        print(f"  ID: {snapshot['snapshot_release_id']}", file=output)
        print(f"  BTC height: {snapshot['height']}", file=output)
        print(f"  Core download: {_human_bytes(snapshot['download_size_bytes'])}", file=output)
        registry = snapshot["script_registry"]
        if "download_size_bytes" in registry:
            print(
                "  Optional registry download: "
                f"{_human_bytes(registry['download_size_bytes'])}",
                file=output,
            )
        print(
            f"  Total download: {_human_bytes(snapshot['total_download_size_bytes'])}",
            file=output,
        )
        print(f"  Recommended free space: {_human_bytes(required_free)}", file=output)
        print(f"  Current free space: {_human_bytes(available_free)}", file=output)
        install_snapshot = _prompt_yes_no(
            "Use this release-approved snapshot",
            default=available_free >= required_free,
            input_fn=input_fn,
            output=output,
        )
    monitor_enabled = _prompt_yes_no("Enable node monitor (local events and alerts)", default=True,
                                     input_fn=input_fn, output=output)
    print("", file=output)
    print(f"Node monitor: {'enabled' if monitor_enabled else 'disabled'}; configure notifications in the private console or monitor/notifications/config.json.", file=output)
    print(f"Data root: {data_root.expanduser().resolve()}", file=output)
    print(f"Role: {role}", file=output)
    print("Explorer support: " + ("archive + private HTTP tracing" if explorer_queries
                                 else "disabled (full state mode, tracing off)"), file=output)
    print("Local minting backend: " + ("enabled; txindex=1, Ord starts when ready" if minting else "disabled"), file=output)
    print(usdb_p2p.selection_report(p2p_updates, p2p_reason, bootnodes=bootnodes), file=output)
    print(f"Bitcoin P2P: {'public' if bitcoin_public else 'private'}", file=output)
    print(f"Host firewall: {firewall_mode}", file=output)
    if manage_firewall:
        print(f"Operator SSH port preserved by UFW: {ssh_port}", file=output)
    import node_network_switch
    previous = node_network_switch.conflicts(layout, sys.modules[__name__], data_root)
    if previous:
        print("Shared data from existing networks: " + ", ".join(item["bundle"] for item in previous), file=output)
        print("Saving will check that old containers are stopped, then disable supported old controller/monitor autostart "
              "(sudo may be requested). Old configuration and data are retained. Custom units require review.", file=output)
    if not _prompt_yes_no(
        "Write this node configuration",
        default=True,
        input_fn=input_fn,
        output=output,
    ):
        raise ValueError("setup cancelled; no configuration was written")
    path = configure_node(
        layout,
        p2p_options=p2p_options,
        expected_p2p=p2p_updates,
        data_root=data_root,
        role=role,
        miner_address=miner_address,
        miner_threads=miner_threads,
        bootnodes=bootnodes,
        nat="",
        bitcoin_rpc_user=None,
        bitcoin_p2p="public" if bitcoin_public else "private",
        ssh_port=ssh_port,
        firewall_mode=firewall_mode,
        select_snapshot=install_snapshot,
        bitcoin_resource_profile=bitcoin_profile,
        resource_management=resource_management,
        resource_caps=resource_caps,
        explorer_queries=explorer_queries,
        minting=minting,
        monitor=monitor_enabled,
    )
    import node_identity
    node_identity.guidance(layout, sys.modules[__name__], output)
    return SetupResult(
        node_env=path,
        apply_firewall=manage_firewall,
        install_snapshot=install_snapshot,
    )


def set_role(
    layout: ReleaseLayout,
    *,
    role: str,
    miner_address: str,
    miner_threads: int,
) -> None:
    if not layout.node_env.is_file():
        raise ValueError("node is not configured; run 'usdb-node setup' first")
    if role == "miner":
        raise ValueError("Use usdb-node mining enable --address ADDRESS; set-role cannot bypass mining preflight")
    _require_role(role, miner_address, miner_threads)
    original = layout.node_env.read_text(encoding="utf-8")
    updated = render_env(
        original,
        {
            "USDB_NODE_ROLE": role,
            "USDB_MINER_ADDRESS": miner_address,
            "USDB_MINER_THREADS": str(miner_threads),
        },
    )
    try:
        _atomic_write_private(layout.node_env, updated)
        _validate_node_config(
            layout,
            require_runtime=False,
            require_bitcoin_runtime=True,
        )
    except BaseException:
        _atomic_write_private(layout.node_env, original)
        raise


def set_firewall_mode(layout: ReleaseLayout, mode: str) -> None:
    if not layout.node_env.is_file():
        raise ValueError("node is not configured; run 'usdb-node setup' first")
    _require_firewall_choice(layout, mode)
    original = layout.node_env.read_text(encoding="utf-8")
    updated = upsert_env(original, {"USDB_FIREWALL_MODE": mode})
    try:
        _atomic_write_private(layout.node_env, updated)
        _validate_node_config(
            layout,
            require_runtime=False,
            require_bitcoin_runtime=True,
        )
    except BaseException:
        _atomic_write_private(layout.node_env, original)
        raise


def set_bitcoin_resource_profile(
    layout: ReleaseLayout,
    profile: str,
) -> tuple[str, dict[str, str]]:
    """Atomically update operator-owned Bitcoin memory settings for the next reconcile."""
    if not layout.node_env.is_file():
        raise ValueError("node is not configured; run 'usdb-node setup' first")
    if resource_mode(read_env(layout.node_env)) == "auto":
        raise ValueError("automatic resource policy owns Bitcoin tuning; use set-resource-policy --mode manual first")
    services = _collect_compose_services(layout)
    active_services = sorted(
        name
        for name, service in services.items()
        if service.get("state") not in {"exited", "dead"}
    )
    if active_services:
        raise ValueError(
            "Bitcoin resource profile can only change while all node containers are stopped; "
            "run 'usdb-node down' first; active services: "
            + ", ".join(active_services)
        )
    selected, resources = resolve_bitcoin_resource_profile(profile)
    original = layout.node_env.read_text(encoding="utf-8")
    updated = upsert_env(
        original,
        {
            "BTC_RESOURCE_PROFILE": selected,
            "BTC_MEMORY_LIMIT": resources["memory_limit"],
            "BTC_MEMORY_SWAP_LIMIT": resources["memory_swap_limit"],
            "BTC_DBCACHE_MB": resources["dbcache_mb"],
        },
    )
    try:
        _atomic_write_private(layout.node_env, updated)
        _validate_node_config(
            layout,
            require_runtime=False,
            require_bitcoin_runtime=True,
        )
    except BaseException:
        _atomic_write_private(layout.node_env, original)
        raise
    return selected, resources


def _validate_node_release_images(layout: ReleaseLayout) -> None:
    env = read_env(layout.node_env)
    for key, expected in layout.images.items():
        if env.get(key) != expected:
            raise ValueError(
                f"{key} does not match {layout.release_id}; run activate-release before startup"
            )


def activate_release(layout: ReleaseLayout, *, from_kit: Path | None = None) -> None:
    import node_network_switch
    node_network_switch.require_selected_network(layout)
    if not layout.node_env.is_file():
        raise ValueError(node_network_switch.unconfigured_message(layout, sys.modules[__name__]))
    original = layout.node_env.read_text(encoding="utf-8")
    updates = {
        **layout.images,
        "USDB_FIREWALL_MODE": configured_firewall_mode(layout),
    }
    import usdb_minting
    env = read_env(layout.node_env)
    if (env.get("SNAPSHOT_MODE") == "assumeutxo" and resource_mode(env) == "auto"
            and env.get("BTC_BOOTSTRAP_MEMORY_LIMIT") in {"128m", str(128 * 1024**2)}):
        if any(item.get("state") not in {"exited", "dead", "created"}
               for item in _collect_compose_services(layout).values()):
            raise ValueError("Stop the node with usdb-node down before upgrading the snapshot preparation memory budget")
        plan = build_resource_plan(int(env["USDB_RESOURCE_HOST_MEMORY_BYTES"]), env["USDB_RESOURCE_PHASE"], env)
        validate_resource_environment({**env, **plan.environment()}, effective_memory_bytes())
        updates.update(plan.environment())
        # Validate the migrated candidate before writing configuration or preparing
        # optional datasets. The original is intentionally incompatible with the
        # new automatic plan; all identity/path checks must still run.
        with tempfile.NamedTemporaryFile(mode="w", dir=layout.node_env.parent, prefix=".activate-resources-") as candidate:
            candidate.write(upsert_env(original, updates))
            candidate.flush()
            _validate_node_config(replace(layout, node_env=Path(candidate.name)),
                                  require_runtime=False, require_bitcoin_runtime=True)
    else:
        _validate_node_config(layout, require_runtime=False, require_bitcoin_runtime=True)
    # Genesis configuration and BTC rule history can change without changing block 0.
    import node_upgrade
    upgrade_plan = node_upgrade.plan(layout, sys.modules[__name__], from_kit)
    if upgrade_plan["classification"] != "compatible" or not upgrade_plan["executable"]:
        raise ValueError("Release requires an explicit rebuild/migration; inspect usdb-node upgrade-plan before activation")
    ord_updates = usdb_minting.activation_updates(env)
    if ord_updates:
        if any(item.get("state") not in {"exited", "dead", "created"}
               for item in _collect_compose_services(layout).values()):
            raise ValueError("Stop the node with usdb-node down before selecting the new Ord dataset")
        usdb_minting.prepare({**env, **ord_updates})
        backup = layout.node_env.with_name(layout.node_env.name + ".ord-upgrade-backup")
        if backup.is_symlink():
            raise ValueError("Ord upgrade backup must not be a symlink")
        _atomic_write_private(backup, original)
        updates.update(ord_updates)
    updated = upsert_env(original, updates)
    try:
        _atomic_write_private(layout.node_env, updated)
        _validate_node_config(
            layout,
            require_runtime=False,
            require_bitcoin_runtime=True,
        )
        _validate_node_release_images(layout)
    except BaseException:
        _atomic_write_private(layout.node_env, original)
        raise
    if ord_updates:
        print(f"Selected Ord {usdb_minting.VERSION} dataset: {ord_updates['ORD_DATA_HOST_DIR']}; old index retained at {env['ORD_DATA_HOST_DIR']}.")
        if usdb_minting.enabled(env):
            print("Ord will rebuild its optional index from existing Bitcoin blocks; Bitcoin, BH and USDB data are unchanged.")


def _snapshot_trusted_keys(layout: ReleaseLayout) -> Path:
    path = layout.bundle_dir / layout.snapshot["trusted_keys"]["path"]
    if not path.is_file() or path.is_symlink():
        raise ValueError(f"release-approved snapshot trusted-key catalog is missing: {path}")
    if _sha256(path) != layout.snapshot["trusted_keys"]["sha256"]:
        raise ValueError("release-approved snapshot trusted-key catalog hash mismatch")
    return path


def _approved_snapshot_record(layout: ReleaseLayout) -> dict[str, Any]:
    if layout.snapshot.get("status") != "available":
        raise ValueError(f"release {layout.release_id} has no approved snapshot")
    record_path = layout.bundle_dir / layout.snapshot["record"]["path"]
    if not record_path.is_file() or record_path.is_symlink():
        raise ValueError(f"release-approved snapshot record is missing: {record_path}")
    if _sha256(record_path) != layout.snapshot["record"]["sha256"]:
        raise ValueError("release-approved snapshot record hash mismatch")
    return _load_json(record_path)


def _bitcoin_data_start_anchor(
    layout: ReleaseLayout,
    env: dict[str, str],
) -> BitcoinDataStartAnchor:
    """Resolve the BTC boundary after which balance-history may safely start."""
    origin_height = layout.network_identity.get("btc_index_origin_height")
    if not isinstance(origin_height, int) or isinstance(origin_height, bool):
        raise ValueError("release manifest has no valid BTC index origin height")
    registry_id = layout.network_identity.get("btc_activation_registry_id")
    stable_lag = btc_registry_stable_lag_blocks(registry_id)
    snapshot_mode = env.get("SNAPSHOT_MODE", "none")
    if snapshot_mode == "none":
        stable_height = origin_height
        block_hash = None
    else:
        if snapshot_mode not in {"balance-history", "paired-checkpoint"}:
            raise ValueError(f"unsupported SNAPSHOT_MODE={snapshot_mode}")
        record = _approved_snapshot_record(layout)
        stable_height = record.get("height")
        block_hash = record.get("btc_block_hash")
        if not isinstance(stable_height, int) or isinstance(stable_height, bool):
            raise ValueError("release-approved snapshot has no valid BTC height")
        if not isinstance(block_hash, str) or SHA256_RE.fullmatch(block_hash) is None:
            raise ValueError("release-approved snapshot has no valid BTC block hash")
    minimum_tip_height = stable_height + stable_lag
    if minimum_tip_height > 0xFFFFFFFF:
        raise ValueError("BTC data-start height exceeds u32")
    return BitcoinDataStartAnchor(
        stable_height=stable_height,
        minimum_tip_height=minimum_tip_height,
        stable_lag_blocks=stable_lag,
        block_hash=block_hash,
    )


def _snapshot_env_updates(record: dict[str, Any], record_url: str) -> dict[str, str]:
    core = record["components"]["core"]
    by_role = {item["role"]: item for item in core["files"]}
    release_root = f"/snapshots/{record['snapshot_release_id']}"
    registry = record["components"]["script_registry"]
    return {
        "SNAPSHOT_MODE": "balance-history",
        "BH_SNAPSHOT_FILE": f"{release_root}/{PurePosixPath(by_role['database']['path']).name}",
        "BH_SNAPSHOT_MANIFEST": f"{release_root}/{PurePosixPath(by_role['manifest']['path']).name}",
        "BH_SCRIPT_REGISTRY_ENABLED": "1" if registry is not None else "0",
        "BH_SCRIPT_REGISTRY_RECORD_URL": record_url if registry is not None else "",
        "BH_SCRIPT_REGISTRY_ARTIFACT_ID": (
            registry["artifact_id"] if registry is not None else ""
        ),
        "USDB_INDEXER_CHECKPOINT_MANIFEST": "",
    }


def select_snapshot_release(layout: ReleaseLayout) -> dict[str, Any]:
    """Persist the approved snapshot choice before any long-running download begins."""
    if not layout.node_env.is_file():
        raise ValueError("node is not configured; run 'usdb-node setup' first")
    env = read_env(layout.node_env)
    balance_history_root = Path(env.get("BH_DATA_HOST_DIR", "")).expanduser().resolve()
    database = balance_history_root / "db"
    if database.is_dir() and any(database.iterdir()):
        raise ValueError(
            "refusing to change snapshot selection after balance-history DB initialization; "
            "use a fresh data root or an explicit reviewed recovery procedure"
        )
    record = _approved_snapshot_record(layout)
    updates = _snapshot_env_updates(record, layout.snapshot["record"]["url"])
    if all(env.get(key, "") == value for key, value in updates.items()):
        return record

    original = layout.node_env.read_text(encoding="utf-8")
    try:
        _atomic_write_private(layout.node_env, render_env(original, updates))
        _validate_node_config(
            layout,
            require_runtime=False,
            require_bitcoin_runtime=False,
        )
    except BaseException:
        _atomic_write_private(layout.node_env, original)
        raise
    return record


def install_snapshot_release(
    layout: ReleaseLayout,
    *,
    download_concurrency: int = DEFAULT_DOWNLOAD_CONCURRENCY,
    download_chunk_size_mib: int = DEFAULT_DOWNLOAD_CHUNK_SIZE_MIB,
) -> Path:
    if not 1 <= download_concurrency <= 64:
        raise ValueError("download concurrency must be between 1 and 64")
    if not 1 <= download_chunk_size_mib <= 1024:
        raise ValueError("download chunk size must be between 1 and 1024 MiB")
    record = select_snapshot_release(layout)
    env = read_env(layout.node_env)
    snapshot_root = Path(env.get("BH_SNAPSHOT_HOST_DIR", "")).expanduser().resolve()
    network = validate_network_bundle(layout.bundle_dir)
    btc_source = network.get("btc_source")
    if not isinstance(btc_source, dict) or not isinstance(btc_source.get("index_origin_height"), int):
        raise ValueError("network bundle is missing BTC index origin")
    installed = install_snapshot_artifact(
        record_url=layout.snapshot["record"]["url"],
        destination_root=snapshot_root,
        trusted_keys=_snapshot_trusted_keys(layout),
        component="core",
        approved_record_path=layout.bundle_dir / layout.snapshot["record"]["path"],
        expected_network=env.get("BTC_NETWORK", "bitcoin"),
        max_height=btc_source["index_origin_height"],
        download_concurrency=download_concurrency,
        download_chunk_size_mib=download_chunk_size_mib,
    )
    if installed.release_id != record["snapshot_release_id"]:
        raise ValueError("installed snapshot release ID differs from the approved record")
    _validate_node_config(
        layout,
        require_runtime=True,
        require_bitcoin_runtime=False,
    )
    return installed.release_dir


def install_script_registry_release(layout: ReleaseLayout) -> None:
    if not layout.node_env.is_file():
        raise ValueError("node is not configured; run 'usdb-node setup' first")
    env = read_env(layout.node_env)
    if env.get("BH_SCRIPT_REGISTRY_ENABLED", "0") != "1":
        raise ValueError("the current release selection has no optional script registry")
    record = _approved_snapshot_record(layout)
    registry = record["components"]["script_registry"]
    if not isinstance(registry, dict):
        raise ValueError("the release-approved snapshot has no optional script registry")
    if env.get("BH_SCRIPT_REGISTRY_RECORD_URL") != layout.snapshot["record"]["url"]:
        raise ValueError("script-registry record URL differs from the release manifest")
    if env.get("BH_SCRIPT_REGISTRY_ARTIFACT_ID") != registry["artifact_id"]:
        raise ValueError("script-registry artifact ID differs from the release record")
    _validate_node_config(
        layout,
        require_runtime=False,
        require_bitcoin_runtime=False,
    )
    run_helper(
        layout,
        "run_testnet_runtime.sh",
        ["install-registry"],
        output_to_stderr=True,
    )


def gc_snapshot_artifacts(layout: ReleaseLayout, *, confirm: bool) -> dict[str, Any]:
    if not layout.node_env.is_file():
        raise ValueError("node is not configured; run 'usdb-node setup' first")
    env = read_env(layout.node_env)
    snapshot_root = Path(env.get("BH_SNAPSHOT_HOST_DIR", "")).expanduser().resolve()
    balance_root = Path(env.get("BH_DATA_HOST_DIR", "")).expanduser().resolve()
    registry_root = balance_root / "auxiliary/script-registry/bases"
    protected_core: set[str] = set()
    protected_registry: set[str] = set()

    if layout.snapshot.get("status") == "available":
        record = _approved_snapshot_record(layout)
        protected_core.add(record["snapshot_release_id"])
        registry = record["components"]["script_registry"]
        if isinstance(registry, dict):
            protected_registry.add(registry["artifact_id"])
    selected_manifest = env.get("BH_SNAPSHOT_MANIFEST", "")
    selected_parts = PurePosixPath(selected_manifest).parts
    if len(selected_parts) >= 3 and selected_parts[0] == "/" and selected_parts[1] == "snapshots":
        protected_core.add(selected_parts[2])
    elif len(selected_parts) >= 2 and selected_parts[0] == "snapshots":
        protected_core.add(selected_parts[1])

    state_path = balance_root / "auxiliary/script-registry/state.json"
    selected_registry = env.get("BH_SCRIPT_REGISTRY_ARTIFACT_ID", "")
    if SHA256_RE.fullmatch(selected_registry) is not None:
        protected_registry.add(selected_registry)
    if state_path.exists() or state_path.is_symlink():
        if not state_path.is_file() or state_path.is_symlink():
            raise ValueError(
                "refusing snapshot GC because active registry state is not a regular file"
            )
        try:
            state = _load_json(state_path)
            if set(state) != {
                "schema_version",
                "state",
                "active",
                "last_error",
                "updated_at",
            }:
                raise ValueError("active registry state fields are not canonical")
            if state.get("schema_version") != "balance-history-script-registry-activation:v1":
                raise ValueError("active registry state has an unsupported schema")
            active = state.get("active")
            if active is not None:
                registry_id = active.get("registry_artifact_id") if isinstance(active, dict) else None
                manifest_file = active.get("manifest_file") if isinstance(active, dict) else None
                manifest_sha256 = active.get("manifest_sha256") if isinstance(active, dict) else None
                if (
                    not isinstance(active, dict)
                    or set(active)
                    != {
                        "registry_artifact_id",
                        "manifest_file",
                        "manifest_sha256",
                    }
                    or not isinstance(registry_id, str)
                    or SHA256_RE.fullmatch(registry_id) is None
                    or not isinstance(manifest_sha256, str)
                    or SHA256_RE.fullmatch(manifest_sha256) is None
                    or not isinstance(manifest_file, str)
                    or PurePosixPath(manifest_file).name != manifest_file
                ):
                    raise ValueError("active registry pointer is not canonical")
                protected_registry.add(registry_id)
        except (OSError, ValueError) as error:
            raise ValueError(
                f"refusing snapshot GC because active registry state is unreadable: {error}"
            ) from error

    candidates: list[tuple[str, Path]] = []
    for component, root, pattern, protected in (
        ("core", snapshot_root, SNAPSHOT_RELEASE_ID_RE, protected_core),
        ("script_registry", registry_root, SHA256_RE, protected_registry),
    ):
        if not root.exists():
            continue
        if not root.is_dir() or root.is_symlink():
            raise ValueError(f"snapshot GC root is not a real directory: {root}")
        for path in sorted(root.iterdir()):
            if not pattern.fullmatch(path.name) or path.name in protected:
                continue
            if not path.is_dir() or path.is_symlink():
                raise ValueError(f"snapshot GC candidate is not a real directory: {path}")
            candidates.append((component, path))

    removed: list[str] = []
    if confirm:
        for _component_name, path in candidates:
            shutil.rmtree(path)
            removed.append(str(path))
    return {
        "confirmed": confirm,
        "candidates": [
            {"component": component, "path": str(path)}
            for component, path in candidates
        ],
        "protected": {
            "core": sorted(protected_core),
            "script_registry": sorted(protected_registry),
        },
        "removed": removed,
    }


def _helper_environment(
    layout: ReleaseLayout,
    sync_timeout_secs: int | None = None,
    *,
    quiet_progress: bool = False,
) -> dict[str, str]:
    environment = os.environ.copy()
    environment["USDB_TESTNET_BUNDLE_DIR"] = str(layout.bundle_dir)
    environment["USDB_TESTNET_NODE_ENV"] = str(layout.node_env)
    environment["USDB_CONTROLLER_MANAGED"] = "0"
    if controller_unit_path(layout).is_file() and layout.node_env.is_file():
        config = read_env(layout.node_env)
        if node_restart.managed(config):
            environment["USDB_CONTROLLER_MANAGED"] = "1"
    environment["USDB_TESTNET_PROJECT_NAME"] = layout.bundle_id
    environment["USDB_TESTNET_BITCOIN_PROJECT_NAME"] = f"{layout.bundle_id}-bitcoin"
    if sync_timeout_secs is not None:
        environment["BTC_READY_WAIT_TIMEOUT_SECS"] = str(sync_timeout_secs)
    if quiet_progress:
        environment["BTC_READY_PROGRESS_INTERVAL_SECS"] = "0"
        environment["USDB_READINESS_PROGRESS_INTERVAL_SECS"] = "0"
    return environment


@trace_helper
def run_helper(
    layout: ReleaseLayout,
    helper: str,
    arguments: list[str],
    *,
    check: bool = True,
    sync_timeout_secs: int | None = None,
    capture_output: bool = False,
    output_to_stderr: bool = False,
    quiet_progress: bool = False,
    command_timeout_secs: float | None = None,
    on_output: Any = None,
    staged_core: str | None = None,
) -> subprocess.CompletedProcess[str]:
    path = layout.kit_root / "docker/scripts/tools" / helper
    if not path.is_file():
        raise ValueError(f"release node kit is missing helper: {path}")
    if capture_output and output_to_stderr:
        raise ValueError("helper output cannot be captured and redirected simultaneously")
    options: dict[str, Any] = {
        "check": check,
        "cwd": str(layout.kit_root),
        "env": _helper_environment(
            layout,
            sync_timeout_secs,
            quiet_progress=quiet_progress,
        ),
        "text": True,
        "capture_output": capture_output,
    }
    options["env"].pop("USDB_STAGED_CORE_STARTED_AT", None)
    if staged_core:
        options["env"]["USDB_STAGED_CORE_STARTED_AT"] = staged_core
    if output_to_stderr:
        options["stdout"] = sys.stderr
    if command_timeout_secs is not None:
        options["timeout"] = command_timeout_secs
    if on_output is not None:
        if capture_output or command_timeout_secs is not None:
            raise ValueError("streamed helper output cannot use capture_output or a command timeout")
        # Compose 2.33.1+ emits layer byte counters without parsing terminal bars.
        options["env"]["USDB_IMAGE_PULL_PROGRESS"] = "json"
        command = [str(path), *arguments]
        with subprocess.Popen(command, cwd=options["cwd"], env=options["env"],
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                              errors="replace") as process:
            try:
                for line in process.stdout:
                    on_output(line)
                result = subprocess.CompletedProcess(command, process.wait())
            except BaseException:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                raise
        if check:
            result.check_returncode()
        return result
    return subprocess.run([str(path), *arguments], **options)


class HostSessionRefreshRequired(ValueError):
    """Host preparation needs a new operator session, not another package installation."""

    def __init__(self, docker_user: str) -> None:
        super().__init__(
            "DOCKER_SESSION_REFRESH_REQUIRED: reconnect as " + (docker_user or "the node operator")
            + " or run 'newgrp docker', then rerun 'usdb-node host check'. "
            "Existing installation and node configuration are preserved."
        )


def run_host_action(
    layout: ReleaseLayout,
    action: str,
    *,
    docker_user: str = "",
    docker_mirror: str = "auto",
    check: bool = True,
    output_to_stderr: bool = False,
    capture_output: bool = False,
) -> subprocess.CompletedProcess[str]:
    if action not in {"check", "install"}:
        raise ValueError(f"unsupported host action: {action}")
    arguments = [action]
    if docker_user:
        arguments.extend(["--docker-user", docker_user])
    if action == "install":
        arguments.extend(["--docker-mirror", docker_mirror])
    try:
        return run_helper(
            layout,
            "prepare_usdb_host.sh",
            arguments,
            check=check,
            output_to_stderr=output_to_stderr,
            **({"capture_output": True} if capture_output else {}),
        )
    except subprocess.CalledProcessError as error:
        if error.returncode == HOST_SESSION_PENDING_EXIT_CODE:
            raise HostSessionRefreshRequired(docker_user) from None
        raise ValueError(
            f"HOST_PREREQUISITES_FAILED: host {action} did not complete (exit {error.returncode}); "
            "resolve the failed checks or installation error shown above, "
            "then rerun 'usdb-node host check'."
        ) from None


def prepare_host(
    layout: ReleaseLayout,
    *,
    docker_user: str,
    docker_mirror: str = "auto",
    input_fn: Any = input,
    output: Any = sys.stdout,
) -> None:
    result = run_host_action(layout, "check", docker_user=docker_user, check=False)
    if result.returncode == 0:
        import usdb_p2p
        print(usdb_p2p.host_preflight_report(), file=output)
        return
    if result.returncode == HOST_SESSION_PENDING_EXIT_CODE:
        raise HostSessionRefreshRequired(docker_user)
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise ValueError("host prerequisites failed; run 'usdb-node host install' explicitly")
    if docker_user:
        print(f"WARNING: Docker group access for {docker_user} grants root-level privileges.", file=output)
    if not _prompt_yes_no(
        "Host prerequisites failed; install supported packages now",
        default=False,
        input_fn=input_fn,
        output=output,
    ):
        raise ValueError("host preparation cancelled; no packages were installed")
    run_host_action(layout, "install", docker_user=docker_user, docker_mirror=docker_mirror)
    import usdb_p2p
    print(usdb_p2p.host_preflight_report(), file=output)


def run_firewall_action(
    layout: ReleaseLayout,
    action: str,
    *,
    confirm: bool = False,
    ssh_port: int | None = None,
    output_to_stderr: bool = False,
    capture_output: bool = False,
) -> subprocess.CompletedProcess[str]:
    if action not in {"check", "apply"}:
        raise ValueError(f"unsupported firewall action: {action}")
    if configured_firewall_mode(layout) != "managed":
        raise ValueError(
            "host firewall mode is external; use set-firewall-mode --mode managed "
            "before invoking the bundled UFW profile"
        )
    env = read_env(layout.node_env)
    configured_ssh_port = env.get("USDB_OPERATOR_SSH_PORT", "")
    try:
        effective_ssh_port = _require_port(
            "operator SSH port",
            ssh_port if ssh_port is not None else int(configured_ssh_port),
        )
    except ValueError as error:
        raise ValueError("node configuration contains an invalid operator SSH port") from error
    bitcoin_bind = env.get("BTC_P2P_BIND_ADDRESS", "")
    if bitcoin_bind == "127.0.0.1":
        bitcoin_p2p = "private"
    elif bitcoin_bind == "0.0.0.0":
        bitcoin_p2p = "public"
    else:
        raise ValueError("node configuration contains an invalid Bitcoin P2P bind address")
    arguments = [
        action,
        "--node-env",
        str(layout.node_env),
        "--ssh-port",
        str(effective_ssh_port),
        "--bitcoin-p2p",
        bitcoin_p2p,
    ]
    if confirm:
        arguments.append("--confirm")
    try:
        return run_helper(
            layout,
            "prepare_usdb_firewall.sh",
            arguments,
            output_to_stderr=output_to_stderr,
            **({"capture_output": True} if capture_output else {}),
        )
    except subprocess.CalledProcessError as error:
        import node_firewall
        if error.returncode != node_firewall.INSPECTION_REQUIRED:
            raise
        raise node_firewall.FirewallInspectionRequired(
            "FIREWALL_INSPECTION_REQUIRED: background UFW status inspection needs read-only sudo access. "
            "With the updated node kit, run usdb-node up from the original operator's terminal "
            "to prepare that permission; use usdb-node firewall check to inspect the policy."
        ) from error


def _pending_bootstrap_snapshot(layout: ReleaseLayout, env: dict[str, str]) -> bool:
    """Allow only an approved, not yet installed snapshot on an uninitialized node."""
    if env.get("SNAPSHOT_MODE") != "balance-history":
        return False
    status = _snapshot_lifecycle_status(layout, env)
    if status["state"] != "incomplete":
        return False
    database = Path(env.get("BH_DATA_HOST_DIR", "")) / "db"
    if database.is_symlink() or (database.exists() and (
        not database.is_dir() or any(database.iterdir())
    )):
        return False
    record = _approved_snapshot_record(layout)
    expected = _snapshot_env_updates(record, layout.snapshot["record"]["url"])
    # The installer selects these fields together; it must not silently repair
    # a mismatched selection after doctor has reported a valid configuration.
    if any(env.get(key, "") != value for key, value in expected.items()):
        return False
    _snapshot_trusted_keys(layout)
    return True


def doctor(
    layout: ReleaseLayout,
    *,
    output_to_stderr: bool = False,
    allow_pending_snapshot: bool = False,
    allow_pending_identity: bool = False,
    report: Any = None,
) -> None:
    """Check startup strictly; the CLI can collect a report and defer approved downloads."""
    def check(section: str, action: Any) -> Any:
        return report.check(section, action) if report is not None else action()

    def configuration() -> dict[str, str]:
        if not layout.node_env.is_file():
            raise ValueError("node is not configured; run usdb-node setup first")
        env = read_env(layout.node_env)
        if report is not None:
            report.identify(layout, env)
        validate_resource_environment(env, effective_memory_bytes())
        return env

    env = check("configuration", configuration)
    capture = {"capture_output": True} if report is not None else {}
    check("host", lambda: run_host_action(
        layout,
        "check",
        docker_user=default_docker_user(),
        output_to_stderr=output_to_stderr,
        **capture,
    ))

    def data() -> bool:
        pending = allow_pending_snapshot and _pending_bootstrap_snapshot(layout, env)
        _validate_node_config(
            layout,
            require_runtime=True,
            require_bitcoin_runtime=True,
            require_snapshot_artifacts=not pending,
        )
        import node_identity
        try:
            node_identity.require_ready(layout, sys.modules[__name__])
        except node_identity.InspectionPending as error:
            if not allow_pending_identity:
                raise
            print(f"PENDING P2P identity: {error}", file=sys.stderr if output_to_stderr else sys.stdout)
        return pending

    pending_snapshot = check("data", data)
    check("images", lambda: _validate_node_release_images(layout))
    import usdb_p2p
    check("network", lambda: usdb_p2p.check_host(env))
    check("runtime", lambda: run_helper(
        layout,
        "run_testnet_runtime.sh",
        ["validate-node"],
        output_to_stderr=output_to_stderr,
        **capture,
    ))
    registry = check("registry", lambda: _script_registry_doctor_status(layout, read_env(layout.node_env)))
    output = sys.stderr if output_to_stderr else sys.stdout
    if report is not None:
        if pending_snapshot:
            report.add("data", "PENDING", "Snapshot", "Release-approved snapshot is not installed yet; "
                       "usdb-node up to download/resume and verify it. Expected after setup.")
        if allow_pending_snapshot:
            report.add("images", "INFO", "Local cache", "usdb-node up pulls required images automatically; "
                       "local image availability is not required for this preflight.")
        if env.get("SNAPSHOT_MODE") == "assumeutxo":
            report.add("data", "INFO", "AssumeUTXO", "up prepares the UTXO file and Core baseline; "
                       "balance-history imports and replays while Core continues synchronization. "
                       "Observe with usdb-node status --watch.")
        report.add("network", "INFO", "Address family", env.get("USDB_P2P_IP_FAMILY", "ipv4") +
                   "; local checks do not prove public reachability or peer connections")
        report.add("registry", registry["state"].upper(), "Script registry", registry["summary"] +
                   (f"; next: {registry['action']}" if registry.get("action") else ""))
    elif pending_snapshot:
        print(
            "PENDING Snapshot: the release-approved balance-history snapshot is selected "
            "but not yet installed. Run usdb-node up to download/resume and verify it "
            "before startup. This is expected after setup.",
            file=output,
        )
    if report is None and allow_pending_snapshot:
        print(
            "INFO Docker images: release digests are valid; usdb-node up pulls required "
            "images automatically. Local image availability is not required for this preflight.",
            file=output,
        )
    if report is None and env.get("SNAPSHOT_MODE") == "assumeutxo":
        print("INFO AssumeUTXO: up downloads/verifies the UTXO file and activates Core's baseline; "
              "balance-history then imports and replays while Core continues synchronization. "
              "Observe both foreground and background with usdb-node status --watch.", file=output)
    if report is None:
        print(f"Script registry {registry['state'].upper()}: {registry['summary']}", file=output)
    def firewall() -> Any:
        if configured_firewall_mode(layout) == "managed":
            return run_firewall_action(layout, "check", output_to_stderr=output_to_stderr, **capture)
        if report is not None:
            report.add("firewall", "SKIP", "External firewall", "UFW inspection skipped; container bind addresses were validated.")
            report.add("firewall", "WARN", "Ingress rules", "External firewall mode: verify host/cloud rules yourself; "
                       "usdb-node doctor does not inspect them.")
        else:
            print(
                "Host firewall mode is external; skipped UFW inspection. "
                "Container bind-address validation still passed.",
                file=output,
            )
        return None

    check("firewall", firewall)


def print_doctor_report(load_layout: Any, *, args: Any = None) -> int:
    """Present standalone doctor, including release-loading errors, without raw log interleaving."""
    from node_doctor import CHECK_ERRORS, DoctorReport
    from node_controller_status import autostart_notice, command_prefix, inspect_controller
    report = DoctorReport()
    if sys.stdout.isatty():
        print("Checking USDB node prerequisites...", file=sys.stderr, flush=True)
    layout = None
    try:
        layout = report.check("release", load_layout)
        report.identify(layout)
        doctor(layout, allow_pending_snapshot=True, allow_pending_identity=True, report=report)
    except CHECK_ERRORS:
        # Continue independent boot-policy observations after a failed host/data check.
        pass
    if layout is not None and layout.node_env.is_file():
        try:
            controller = report.check("controller", lambda: inspect_controller(layout, node=sys.modules[__name__]))
            command = command_prefix(args, sys.modules[__name__]) if args is not None else ["usdb-node"]
            notice = autostart_notice(controller, command=command)
            report.add("controller", notice["severity"], "Autostart " + notice["state"], notice["summary"])
        except CHECK_ERRORS:
            pass  # The section retains the failure and its diagnostics.
    report.print(sys.stdout)
    return 1 if report.failed else 0


def _resource_containers(layout: ReleaseLayout) -> dict[str, dict[str, Any]]:
    """Inspect only this node's containers and return non-secret resource fields."""
    ids: list[str] = []
    for helper in ("run_testnet_bitcoin.sh", "run_testnet_runtime.sh"):
        result = run_helper(layout, helper, ["container-ids"], capture_output=True,
                            command_timeout_secs=remaining(15))
        for identifier in result.stdout.split():
            if re.fullmatch(r"[0-9a-f]{12,64}", identifier) is None:
                raise ValueError("invalid container ID returned during resource inspection")
            ids.append(identifier)
    if not ids:
        return {}
    return _inspect_resource_containers(ids)


def _inspect_resource_containers(ids: list[str]) -> dict[str, dict[str, Any]]:
    """Validate the full Docker response before projecting non-secret memory fields."""
    if len(set(ids)) != len(ids):
        raise ValueError("duplicate Docker container inventory")
    result = subprocess.run(["docker", "inspect", *ids], check=True, capture_output=True,
                            text=True, timeout=remaining(15))
    containers = {}
    inventory = json.loads(result.stdout)
    if not isinstance(inventory, list) or len(inventory) != len(ids):
        raise ValueError("incomplete Docker container inventory")
    for item in inventory:
        if (not isinstance(item, dict) or not isinstance(item.get("State"), dict)
                or not isinstance(item["State"].get("Status"), str) or "ExitCode" not in item["State"]
                or not isinstance(item.get("Config"), dict) or "Image" not in item["Config"]
                or not isinstance(item["Config"].get("Labels"), dict)
                or not isinstance(item.get("HostConfig"), dict) or "Memory" not in item["HostConfig"]):
            raise ValueError("invalid Docker container inventory")
        service = item["Config"]["Labels"].get("com.docker.compose.service")
        if not isinstance(service, str) or service not in SERVICE_MEMORY_KEYS:
            raise ValueError("unbudgeted service in node Compose project")
        if service in containers:
            raise ValueError(f"multiple containers for {service} are not covered by the resource plan")
        environment = item["Config"].get("Env", [])
        if not isinstance(environment, list) or not all(isinstance(entry, str) for entry in environment):
            raise ValueError("invalid Docker container inventory")
        values = dict(value.split("=", 1) for value in environment if "=" in value)
        containers[service] = {
            "state": item["State"]["Status"],
            "container_id": item.get("Id"),
            "compose_project": item["Config"]["Labels"].get("com.docker.compose.project"),
            "restart_policy": (item["HostConfig"].get("RestartPolicy") or {}).get("Name"),
            "container_error": item["State"].get("Error"),
            "health": (item["State"].get("Health") or {}).get("Status", ""),
            "exit_code": item["State"]["ExitCode"],
            "oom_killed": item["State"].get("OOMKilled"),
            "started_at": item["State"].get("StartedAt"),
            "finished_at": item["State"].get("FinishedAt"),
            "memory": item["HostConfig"]["Memory"],
            "swap": item["HostConfig"].get("MemorySwap"),
            "image": item["Config"]["Image"],
            "environment": {key: value for key, value in values.items()
                            if key in {"BTC_DBCACHE_MB", "BTC_RESOURCE_PROFILE",
                                       "BH_SYNC_UTXO_MAX_CACHE_BYTES",
                                       "BH_SYNC_BALANCE_MAX_CACHE_BYTES", "BH_SYNC_MAX_MEMORY_PERCENT",
                                       "ORD_STARTUP_DEFERRED", "ORD_INDEX_CACHE_BYTES",
                                       "ORD_STEADY_INDEX_CACHE_BYTES", "USDB_ORD_RESOURCE_POLICY"}},
        }
    return containers


def _resource_container_matches(container: dict[str, Any] | None,
                                env: dict[str, str], service: str) -> bool:
    """A configuration file alone never proves a running process adopted a plan."""
    if container is None or container["state"] != "running":
        return False
    if container["memory"] != int(env[SERVICE_MEMORY_KEYS[service]]):
        return False
    if service == "btc-node":
        keys = ("BTC_DBCACHE_MB",) if runtime_policy(env) else ("BTC_DBCACHE_MB", "BTC_RESOURCE_PROFILE")
        image_key, swap_key = "USDB_BITCOIN_IMAGE", "BTC_MEMORY_SWAP_LIMIT"
    elif service == "balance-history":
        keys = ("BH_SYNC_UTXO_MAX_CACHE_BYTES", "BH_SYNC_BALANCE_MAX_CACHE_BYTES", "BH_SYNC_MAX_MEMORY_PERCENT")
        image_key, swap_key = "USDB_SERVICES_IMAGE", "BH_MEMORY_SWAP_LIMIT"
    else:
        if service == "ord-server" and runtime_policy(env):
            keys = ("ORD_STARTUP_DEFERRED", "ORD_INDEX_CACHE_BYTES", "ORD_STEADY_INDEX_CACHE_BYTES", "USDB_ORD_RESOURCE_POLICY")
            return (container["image"] == env["USDB_SERVICES_IMAGE"]
                    and all(container.get("environment", {}).get(key) == env.get(key) for key in keys)
                    and container.get("swap") == int(env["ORD_MEMORY_LIMIT"]))
        return True
    return (container["image"] == env[image_key]
            and container["swap"] == int(env[swap_key])
            and all(container["environment"].get(key) == env[key] for key in keys))


def _check_running_resource_budget(env: dict[str, str], containers: dict[str, dict[str, Any]]) -> None:
    """Account for actual concurrent containers, including unfinished one-shot jobs."""
    plan = build_resource_plan(int(env["USDB_RESOURCE_HOST_MEMORY_BYTES"]), env["USDB_RESOURCE_PHASE"], env)
    check_concurrent_services(plan, containers)


def _resource_plan_id(env: dict[str, str], target: str) -> str:
    plan = build_resource_plan(int(env["USDB_RESOURCE_HOST_MEMORY_BYTES"]), target, env)
    values = {**plan.environment(), "bitcoin_image": env["USDB_BITCOIN_IMAGE"],
              "services_image": env["USDB_SERVICES_IMAGE"]}
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()


def _resource_jobs_active(containers: dict[str, dict[str, Any]]) -> bool:
    """Let one-shot imports/recovery finish before changing their service budgets."""
    from node_resource_lifecycle import ACTIVE, JOBS
    return any(containers.get(name, {}).get("state") in ACTIVE for name in JOBS)


def _transition_resources(layout: ReleaseLayout, target: str, *, output_to_stderr: bool) -> None:
    """Release old allocations before applying new ones; resume from observed state."""
    env = read_env(layout.node_env)
    if runtime_policy(env):
        from node_resource_lifecycle import apply_plan
        apply_plan(layout, sys.modules[__name__], target, output_to_stderr=output_to_stderr)
        return
    validate_resource_environment(env, effective_memory_bytes())
    current = env["USDB_RESOURCE_PHASE"]
    if RESOURCE_PHASES.index(target) < RESOURCE_PHASES.index(current):
        raise ValueError("automatic resource phases cannot move backwards")
    plan = build_resource_plan(int(env["USDB_RESOURCE_HOST_MEMORY_BYTES"]), target, env)
    desired = {**env, **plan.environment()}
    observed = _resource_containers(layout)
    if target == "bitcoin":
        # Reject unexpected concurrent jobs before changing config or starting
        # a boosted container, including when recovering an interrupted start.
        _check_running_resource_budget(desired, {
            **observed,
            "btc-node": {"state": "running", "memory": plan.limits["BTC_MEMORY_LIMIT"]},
        })
    state = _read_resource_state(layout)
    recovering = state.get("pending") is True
    plan_id = _resource_plan_id(env, target)
    if state.get("pending"):
        if state["phase"] != target or state.get("plan_id") != plan_id:
            raise ValueError("resource policy or release changed during a pending transition")
    else:
        state = {"schema_version": "usdb-resource-state:v1", "bundle_id": layout.bundle_id,
                 "phase": target, "plan_id": plan_id, "pending": True,
                 "recover_services": sorted(set(state.get("recover_services", [])) | {
                     service for service in ("balance-history", "usdb-indexer", "usdb-chain")
                     if observed.get(service, {}).get("state") in {"running", "restarting"}
                 })}
        # This intent must survive interruption before the first stop request.
        _write_resource_state(layout, state)
    import node_resource_monitor
    import uuid
    operation_id = uuid.uuid4().hex
    def record(code, *, error=None):
        node_resource_monitor.transition(layout, sys.modules[__name__], code, operation_id, current, target,
                                         error=error, observed=observed, desired=plan.environment(), plan_id=plan_id)
    record("RESOURCE_TRANSITION_RESUMED" if recovering else "RESOURCE_TRANSITION_STARTED")
    try:
        _print_startup_phase("resources", f"applying {current} -> {target}; "
                            f"Bitcoin={_human_bytes(plan.limits['BTC_MEMORY_LIMIT'])}, "
                            f"balance-history={_human_bytes(plan.limits['BH_MEMORY_LIMIT'])}",
                            output_to_stderr=output_to_stderr)
        bitcoin_matches = _resource_container_matches(observed.get("btc-node"), desired, "btc-node")
        bh = observed.get("balance-history")
        bh_matches = bh is None or bh["state"] not in {"running", "restarting"} or _resource_container_matches(bh, desired, "balance-history")
        if env.get("USDB_STORAGE_PROFILE") and env.get("USDB_MINTING_ENABLED") == "1":
            ord_container = observed.get("ord-server")
            if ord_container and ord_container["state"] in {"running", "restarting", "paused"} and (
                    ord_container["memory"] != plan.limits["ORD_MEMORY_LIMIT"] or
                    ord_container.get("environment", {}).get("ORD_STARTUP_DEFERRED") != desired["ORD_STARTUP_DEFERRED"]):
                run_helper(layout, "run_testnet_runtime.sh", ["quiesce-ord"], output_to_stderr=output_to_stderr)
        if not bitcoin_matches or not bh_matches:
            # Snapshot import is independent and is deliberately allowed to finish.
            run_helper(layout, "run_testnet_runtime.sh", ["quiesce-data"], output_to_stderr=output_to_stderr)
        if not bitcoin_matches and "btc-node" in observed:
            run_helper(layout, "run_testnet_bitcoin.sh", ["down"], output_to_stderr=output_to_stderr)
        if any(env.get(key) != value for key, value in plan.environment().items()):
            _atomic_write_private(layout.node_env, upsert_env(layout.node_env.read_text(encoding="utf-8"), plan.environment()))
        if not bitcoin_matches:
            run_helper(layout, "run_testnet_bitcoin.sh", ["start"], output_to_stderr=output_to_stderr)
        observed = _resource_containers(layout)
        if not _resource_container_matches(observed.get("btc-node"), desired, "btc-node"):
            raise ValueError("Bitcoin did not adopt the requested resource plan; downstream startup remains blocked")
        _check_running_resource_budget(desired, observed)
        state["pending"] = False
        _write_resource_state(layout, state)
    except Exception as error:
        record("RESOURCE_TRANSITION_FAILED", error=error)
        raise
    record("RESOURCE_TRANSITION_APPLIED")
    if env.get("USDB_STORAGE_PROFILE"):
        # The target budgets are durable and Core has adopted them before Ord
        # is allowed to graduate from its small waiting supervisor.
        _start_optional_ord(layout, output_to_stderr=output_to_stderr)


def _managed_data_ready(layout: ReleaseLayout, anchor: BitcoinDataStartAnchor) -> bool:
    """Keep failed observations closed and visible instead of silently waiting."""
    arguments = ["data-progress", str(anchor.minimum_tip_height)]
    if anchor.block_hash is not None:
        arguments.extend([str(anchor.stable_height), anchor.block_hash])
    try:
        result = run_helper(layout, "run_testnet_bitcoin.sh", arguments, check=False,
                            capture_output=True, command_timeout_secs=20)
        if result.returncode != 0:
            raise ValueError(f"data-progress helper exited with code {result.returncode}")
        report = json.loads(result.stdout)
        if (not isinstance(report, dict)
                or report.get("schema_version") != "usdb-bitcoin-data-start-readiness:v1"
                or not isinstance(report.get("ready"), bool)):
            raise ValueError("data-progress helper returned an invalid readiness document")
        return report["ready"]
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        _print_startup_phase(
            "bitcoin-data-start",
            f"readiness observation failed: minimum_tip_height={anchor.minimum_tip_height}, "
            f"anchor_height={anchor.stable_height}, error={exc}",
            output_to_stderr=True,
        )
        return False


def _start_managed_node(layout: ReleaseLayout, *, sync_timeout_secs: int,
                        output_to_stderr: bool, progress_monitor: NodeProgressMonitor) -> None:
    """Poll bounded readiness observations so long imports cannot hide resource transitions."""
    env = read_env(layout.node_env)
    state = _read_resource_state(layout)
    target = state["phase"] if state.get("pending") else env["USDB_RESOURCE_PHASE"]
    observed = _resource_containers(layout)
    if (state.get("pending") or not _resource_container_matches(observed.get("btc-node"), env, "btc-node")
            or (observed.get("balance-history", {}).get("state") == "running"
                and not _resource_container_matches(observed["balance-history"], env, "balance-history"))):
        _transition_resources(layout, target, output_to_stderr=output_to_stderr)
    deadline = time.monotonic() + sync_timeout_secs
    next_heartbeat = 0.0
    ready_observations = 0
    started: set[str] = set()
    origin = layout.network_identity["btc_index_origin_height"]
    while time.monotonic() < deadline:
        env = read_env(layout.node_env)
        phase = env["USDB_RESOURCE_PHASE"]
        progress_monitor.set_phase(f"resources-{phase}")
        containers = _resource_containers(layout)
        _check_running_resource_budget(env, containers)
        try:
            bitcoin = _bitcoin_startup_progress(layout, command_timeout_secs=20)
        except (OSError, subprocess.TimeoutExpired):
            bitcoin = None
        bitcoin_ready = isinstance(bitcoin, dict) and bitcoin.get("ready") is True
        ready_observations = ready_observations + 1 if bitcoin_ready else 0
        anchor = _bitcoin_data_start_anchor(layout, env)
        data_ready = _managed_data_ready(layout, anchor)
        target = phase
        if ready_observations >= 3:
            target = "catchup" if runtime_policy(env) else "steady"
        elif phase == "bitcoin" and data_ready and not bitcoin_ready:
            target = "overlap"
        if (RESOURCE_PHASES.index(target) > RESOURCE_PHASES.index(phase)
                and (not runtime_policy(env) or not _resource_jobs_active(containers))):
            _transition_resources(layout, target, output_to_stderr=output_to_stderr)
            ready_observations = 0
            started.clear()
            continue
        if data_ready and phase != "bitcoin":
            if not _resource_container_matches(containers.get("btc-node"), env, "btc-node"):
                raise ValueError("Bitcoin resource configuration drifted before downstream startup")
            arguments = [str(anchor.minimum_tip_height)]
            if anchor.block_hash is not None:
                arguments.extend([str(anchor.stable_height), anchor.block_hash])
            loader = containers.get("snapshot-loader")
            if loader is None or loader["state"] == "created":
                run_helper(layout, "run_testnet_runtime.sh", ["managed-start-snapshot", *arguments],
                           output_to_stderr=output_to_stderr)
                started.add("snapshot-loader")
            elif loader["state"] == "exited" and loader["exit_code"] != 0:
                raise ValueError("snapshot-loader failed; inspect its persistent installation log")
            elif loader["state"] == "exited":
                bh = containers.get("balance-history")
                if bh is None or bh["state"] in {"created", "exited"}:
                    if "balance-history" in started:
                        raise ValueError("balance-history exited after managed startup; inspect its persistent log")
                    run_helper(layout, "run_testnet_runtime.sh", ["managed-start-data", *arguments],
                               output_to_stderr=output_to_stderr)
                    _resource_service_started(layout, "balance-history")
                    started.add("balance-history")
                elif bh["state"] == "restarting":
                    raise ValueError("balance-history is restarting; inspect its persistent log")
                elif not _resource_container_matches(bh, env, "balance-history"):
                    raise ValueError("balance-history did not adopt the managed cache and memory limits")
                else:
                    origin_check = run_helper(layout, "run_testnet_runtime.sh", ["wait-data-origin", str(origin), "0"],
                                              check=False, capture_output=True, command_timeout_secs=15)
                    indexer = containers.get("usdb-indexer")
                    if origin_check.returncode == 0 and (indexer is None or indexer["state"] in {"created", "exited"}):
                        if "usdb-indexer" in started:
                            raise ValueError("usdb-indexer exited after managed startup")
                        run_helper(layout, "run_testnet_runtime.sh", ["up-indexer", str(origin)],
                                   sync_timeout_secs=0, output_to_stderr=output_to_stderr)
                        _resource_service_started(layout, "usdb-indexer")
                        started.add("usdb-indexer")
        if chain_resources_ready(env) and bitcoin_ready:
            bh_ready, _ = _read_service_readiness(layout, "run_testnet_runtime.sh", ["data-status"], "balance-history")
            indexer_ready, _ = _read_service_readiness(layout, "run_testnet_runtime.sh", ["indexer-status"], "usdb-indexer")
            if (bh_ready and bh_ready["consensus_ready"] and indexer_ready and indexer_ready["consensus_ready"]):
                if any(containers.get(service, {}).get("state") != "running"
                       for service in ("usdb-chain",)):
                    if "usdb-chain" in started:
                        raise ValueError("USDB chain exited after managed startup")
                    _resource_prepare_restart(layout, "usdb-chain")
                    run_helper(layout, "run_testnet_runtime.sh", ["up-chain"], sync_timeout_secs=0,
                               output_to_stderr=output_to_stderr)
                    _resource_service_started(layout, "usdb-chain")
                    started.add("usdb-chain")
                _check_running_resource_budget(env, _resource_containers(layout))
                if _runtime_lifecycle_status(layout)["state"] == "ready":
                    state = _read_resource_state(layout)
                    if state:
                        state["recover_services"] = ([name for name in state["recover_services"]
                            if name in {"ord-server", "usdb-control-plane"}] if runtime_policy(env) else [])
                        _write_resource_state(layout, state)
                    return
        if time.monotonic() >= next_heartbeat:
            _print_startup_phase(f"resources-{phase}",
                                f"Bitcoin ready={bitcoin_ready}, data anchor ready={data_ready}; "
                                "waiting for the next managed bootstrap boundary",
                                output_to_stderr=output_to_stderr)
            next_heartbeat = time.monotonic() + 60
        time.sleep(15)
    raise ValueError("managed bootstrap timed out; completed resource transitions remain durable")


def _print_startup_phase(
    phase: str,
    detail: str,
    *,
    output_to_stderr: bool,
) -> None:
    output = sys.stderr if output_to_stderr else sys.stdout
    timestamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    print(f"[{timestamp}] [usdb-node] phase={phase}: {detail}", file=output, flush=True)


def start_node(
    layout: ReleaseLayout,
    *,
    sync_timeout_secs: int,
    pull: bool,
    output_to_stderr: bool = False,
    progress_monitor: NodeProgressMonitor | None = None,
) -> None:
    owns_monitor = progress_monitor is None
    monitor = progress_monitor or NodeProgressMonitor(
        layout,
        enabled=(
            not output_to_stderr and sys.stdout.isatty() and sys.stderr.isatty()
        ),
    )
    context = monitor if owns_monitor else nullcontext(monitor)
    with context:
        _start_node(
            layout,
            sync_timeout_secs=sync_timeout_secs,
            pull=pull,
            output_to_stderr=output_to_stderr,
            progress_monitor=monitor,
        )


def _start_optional_ord(layout: ReleaseLayout, *, output_to_stderr: bool) -> None:
    """Retry the independent supervisor without restarting a healthy upstream node."""
    if not layout.node_env.is_file():
        return
    env = read_env(layout.node_env)
    if env.get("USDB_MINTING_ENABLED") != "1":
        return
    import usdb_minting
    try:
        usdb_minting.prepare(env)
        validate_resource_environment(env, effective_memory_bytes())
        if resource_mode(env) == "auto":
            containers = _resource_containers(layout)
            _check_running_resource_budget(env, containers)
        run_helper(layout, "run_testnet_runtime.sh", ["up-ord"], output_to_stderr=output_to_stderr)
    except usdb_minting.OrdCapacityError as error:
        print(f"WARNING: optional Ord could not start: {error} Core node startup continues.", file=sys.stderr)
    except (OSError, ValueError, subprocess.SubprocessError):
        print("WARNING: optional Ord could not start; check minting-status, resources and ord-server logs. Core node startup continues.", file=sys.stderr)


def _start_node(
    layout: ReleaseLayout,
    *,
    sync_timeout_secs: int,
    pull: bool,
    output_to_stderr: bool,
    progress_monitor: NodeProgressMonitor,
) -> None:
    progress_monitor.set_phase("preflight")
    _print_startup_phase(
        "preflight",
        "validating host, release, configuration, data identity and network policy",
        output_to_stderr=output_to_stderr,
    )
    doctor(layout, output_to_stderr=output_to_stderr, allow_pending_identity=pull)
    import control_plane_monitor
    control_plane_monitor.prepare(layout, sys.modules[__name__])
    if pull:
        progress_monitor.set_phase("images")
        _print_startup_phase(
            "images",
            "checking local release images and pulling missing images",
            output_to_stderr=output_to_stderr,
        )
        from node_image_progress import ImagePreparation, prepare_image_group
        with ImagePreparation(layout) as preparation:
            for group in ("runtime", "bitcoin"):
                prepare_image_group(layout, group, preparation, output_to_stderr=output_to_stderr,
                                    quiet_progress=progress_monitor.enabled)
                if group == "runtime":
                    # Image absence may defer the preflight probe, never startup.
                    import node_identity
                    node_identity.require_ready(layout, sys.modules[__name__])
                    run_helper(layout, "run_testnet_runtime.sh", ["up-console"], output_to_stderr=output_to_stderr)
    else:
        from node_image_progress import clear_failed_preparation
        clear_failed_preparation(layout)
        run_helper(layout, "run_testnet_runtime.sh", ["up-console"], output_to_stderr=output_to_stderr)
    _start_optional_ord(layout, output_to_stderr=output_to_stderr)
    if read_env(layout.node_env).get("SNAPSHOT_MODE") == "assumeutxo":
        from assumeutxo_node import start_native_node
        start_native_node(layout, sync_timeout_secs=sync_timeout_secs, output_to_stderr=output_to_stderr, progress_monitor=progress_monitor)
        return
    if resource_mode(read_env(layout.node_env)) == "auto":
        _start_managed_node(layout, sync_timeout_secs=sync_timeout_secs,
                            output_to_stderr=output_to_stderr,
                            progress_monitor=progress_monitor)
        return
    progress_monitor.set_phase("bitcoin-start")
    _print_startup_phase(
        "bitcoin-start",
        "starting Bitcoin Core without serializing downstream historical indexing behind full IBD",
        output_to_stderr=output_to_stderr,
    )
    run_helper(
        layout,
        "run_testnet_bitcoin.sh",
        ["start"],
        sync_timeout_secs=sync_timeout_secs,
        output_to_stderr=output_to_stderr,
        quiet_progress=progress_monitor.enabled,
    )
    env = read_env(layout.node_env)
    data_start = _bitcoin_data_start_anchor(layout, env)
    progress_monitor.set_phase("balance-history")
    _print_startup_phase(
        "balance-history",
        (
            "waiting for the Bitcoin data-start anchor, then starting snapshot loader "
            f"and balance-history at stable height {data_start.stable_height} "
            f"after Bitcoin tip reaches {data_start.minimum_tip_height}"
        ),
        output_to_stderr=output_to_stderr,
    )
    up_data_args = ["up-data", str(data_start.minimum_tip_height)]
    if data_start.block_hash is not None:
        up_data_args.extend([str(data_start.stable_height), data_start.block_hash])
    run_helper(
        layout,
        "run_testnet_runtime.sh",
        up_data_args,
        sync_timeout_secs=sync_timeout_secs,
        output_to_stderr=output_to_stderr,
        quiet_progress=progress_monitor.enabled,
    )
    origin_height = layout.network_identity["btc_index_origin_height"]
    progress_monitor.set_phase("balance-history-origin")
    _print_startup_phase(
        "balance-history-origin",
        f"waiting for query-ready balance-history state at USDB origin height {origin_height}",
        output_to_stderr=output_to_stderr,
    )
    run_helper(
        layout,
        "run_testnet_runtime.sh",
        ["wait-data-origin", str(origin_height), str(sync_timeout_secs)],
        output_to_stderr=output_to_stderr,
        quiet_progress=progress_monitor.enabled,
    )
    progress_monitor.set_phase("indexer")
    _print_startup_phase(
        "indexer",
        "starting usdb-indexer while balance-history continues catching up",
        output_to_stderr=output_to_stderr,
    )
    run_helper(
        layout,
        "run_testnet_runtime.sh",
        ["up-indexer", str(origin_height)],
        output_to_stderr=output_to_stderr,
        quiet_progress=progress_monitor.enabled,
    )
    progress_monitor.set_phase("final-readiness")
    _print_startup_phase(
        "final-readiness",
        "waiting for Bitcoin, balance-history and usdb-indexer consensus readiness",
        output_to_stderr=output_to_stderr,
    )
    run_helper(
        layout,
        "run_testnet_bitcoin.sh",
        ["wait"],
        sync_timeout_secs=sync_timeout_secs,
        output_to_stderr=output_to_stderr,
        quiet_progress=progress_monitor.enabled,
    )
    run_helper(
        layout,
        "run_testnet_runtime.sh",
        ["wait-data", str(sync_timeout_secs)],
        output_to_stderr=output_to_stderr,
        quiet_progress=progress_monitor.enabled,
    )
    run_helper(
        layout,
        "run_testnet_runtime.sh",
        ["wait-indexer", str(sync_timeout_secs)],
        output_to_stderr=output_to_stderr,
        quiet_progress=progress_monitor.enabled,
    )
    progress_monitor.set_phase("chain")
    _print_startup_phase(
        "chain",
        "rechecking final readiness gates and starting the USDB chain",
        output_to_stderr=output_to_stderr,
    )
    run_helper(
        layout,
        "run_testnet_runtime.sh",
        ["up-chain"],
        sync_timeout_secs=sync_timeout_secs,
        output_to_stderr=output_to_stderr,
        quiet_progress=progress_monitor.enabled,
    )
    progress_monitor.set_phase("ready")
    _print_startup_phase(
        "ready",
        "Bitcoin, balance-history, usdb-indexer and USDB chain startup gates passed",
        output_to_stderr=output_to_stderr,
    )


def _parse_compose_ps(output: str) -> list[dict[str, Any]]:
    text = output.strip()
    if not text:
        return []
    try:
        value = json.loads(text)
        if isinstance(value, dict):
            return [value]
        if isinstance(value, list) and all(isinstance(item, dict) for item in value):
            return value
    except json.JSONDecodeError:
        pass

    items: list[dict[str, Any]] = []
    for line in text.splitlines():
        try:
            value = json.loads(line)
        except json.JSONDecodeError as error:
            raise ValueError("Docker Compose returned invalid JSON status") from error
        if not isinstance(value, dict):
            raise ValueError("Docker Compose status entry must be an object")
        items.append(value)
    return items


def _normalize_compose_service(item: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    service = item.get("Service", item.get("service", ""))
    if not isinstance(service, str) or not service:
        raise ValueError("Docker Compose status entry is missing Service")
    state = item.get("State", item.get("state", "unknown"))
    health = item.get("Health", item.get("health", ""))
    exit_code = item.get("ExitCode", item.get("exit_code"))
    return service, {
        "state": str(state).lower(),
        "health": str(health).lower(),
        "exit_code": exit_code if isinstance(exit_code, int) else None,
    }


def _bitcoin_startup_progress(
    layout: ReleaseLayout,
    *,
    command_timeout_secs: float | None = None,
) -> dict[str, Any] | None:
    result = run_helper(
        layout,
        "run_testnet_bitcoin.sh",
        ["progress"],
        check=False,
        capture_output=True,
        command_timeout_secs=command_timeout_secs,
    )
    if result.returncode != 0:
        return None
    try:
        report = json.loads((result.stdout or "").strip())
    except json.JSONDecodeError:
        return None
    if (
        not isinstance(report, dict)
        or report.get("schema_version") != "usdb-bitcoin-readiness:v1"
        or not isinstance(report.get("ready"), bool)
        or not isinstance(report.get("blockers"), list)
    ):
        return None
    status = report.get("status")
    if status is not None and not isinstance(status, dict):
        return None
    return report


def _bitcoin_progress_summary(
    report: dict[str, Any],
    resource_profile: str | None = None,
) -> str:
    status = report.get("status")
    if not isinstance(status, dict):
        blockers = report.get("blockers", [])
        return f"readiness unavailable: {'; '.join(str(item) for item in blockers)}"
    blocks = status.get("blocks", "unknown")
    headers = status.get("headers", "unknown")
    verification = status.get("verification_progress")
    verification_text = (
        f"{verification * 100:.2f}%"
        if isinstance(verification, (int, float)) and not isinstance(verification, bool)
        else "unknown"
    )
    txindex_state = "synced" if status.get("txindex_synced") is True else "indexing"
    txindex_height = status.get("txindex_height", "unknown")
    connections = status.get("connections", "unknown")
    profile_text = f", profile={resource_profile}" if resource_profile else ""
    return (
        f"blocks={blocks}/{headers}, verification={verification_text}, "
        f"txindex={txindex_state}@{txindex_height}, peers={connections}{profile_text}"
    )


def _read_file_tail(path: Path, maximum_bytes: int) -> tuple[os.stat_result, str]:
    stat = path.stat()
    start = max(0, stat.st_size - maximum_bytes)
    with path.open("rb") as source:
        source.seek(start)
        if start > 0:
            source.readline()
        content = source.read()
    return stat, content.decode("utf-8", errors="replace")


def _parse_bitcoin_replay_segment(segment: str) -> dict[str, int | float] | None:
    replay_offset = segment.rfind("Replaying blocks")
    if replay_offset < 0:
        return None
    replay_segment = segment[replay_offset:]
    loaded_offset = replay_segment.rfind("Block index and chainstate loaded")
    rolling_matches = list(BITCOIN_REPLAY_HEIGHT_RE.finditer(replay_segment))
    if not rolling_matches:
        return None
    if loaded_offset > rolling_matches[-1].start():
        return None

    targets = list(BITCOIN_REPLAY_TARGET_RE.finditer(segment[:replay_offset]))
    if not targets:
        return None
    start_height = int(rolling_matches[0].group(1))
    current_height = int(rolling_matches[-1].group(1))
    target_height = int(targets[-1].group(1))
    if current_height < start_height or target_height < start_height:
        return None

    current_height = min(current_height, target_height)
    processed_blocks = current_height - start_height + 1
    total_blocks = target_height - start_height + 1
    return {
        "start_height": start_height,
        "current_height": current_height,
        "target_height": target_height,
        "processed_blocks": processed_blocks,
        "total_blocks": total_blocks,
        "progress_percent": processed_blocks * 100.0 / total_blocks,
    }


def _bitcoin_replay_log_progress(env: dict[str, str]) -> dict[str, int | float] | None:
    """Observe Bitcoin chainstate replay from debug.log while RPC is warming up."""
    data_dir = env.get("BTC_NODE_DATA_HOST_DIR", "")
    if not data_dir:
        return None
    path = Path(data_dir).expanduser() / "debug.log"
    try:
        stat, tail = _read_file_tail(path, BITCOIN_REPLAY_LOG_TAIL_BYTES)
    except OSError:
        return None

    cached = _BITCOIN_REPLAY_LOG_CACHE.get(path)
    latest_tail_start = BITCOIN_START_RE.findall(tail)
    cache_valid = (
        cached is not None
        and cached.get("device") == stat.st_dev
        and cached.get("inode") == stat.st_ino
        and stat.st_size >= cached.get("size", 0)
        and (
            not latest_tail_start
            or latest_tail_start[-1] == cached.get("startup_marker")
        )
    )
    if cache_valid:
        rolling_matches = list(BITCOIN_REPLAY_HEIGHT_RE.finditer(tail))
        if not rolling_matches:
            return None
        loaded_offset = tail.rfind("Block index and chainstate loaded")
        if loaded_offset > rolling_matches[-1].start():
            _BITCOIN_REPLAY_LOG_CACHE.pop(path, None)
            return None
        current_height = int(rolling_matches[-1].group(1))
        start_height = int(cached["start_height"])
        target_height = int(cached["target_height"])
        if not start_height <= current_height <= target_height:
            _BITCOIN_REPLAY_LOG_CACHE.pop(path, None)
        else:
            processed_blocks = current_height - start_height + 1
            total_blocks = target_height - start_height + 1
            cached["size"] = stat.st_size
            return {
                "start_height": start_height,
                "current_height": current_height,
                "target_height": target_height,
                "processed_blocks": processed_blocks,
                "total_blocks": total_blocks,
                "progress_percent": processed_blocks * 100.0 / total_blocks,
            }

    try:
        stat, scanned = _read_file_tail(path, BITCOIN_REPLAY_LOG_SCAN_BYTES)
    except OSError:
        return None
    starts = list(BITCOIN_START_RE.finditer(scanned))
    if not starts:
        return None
    startup_marker = starts[-1].group(0)
    progress = _parse_bitcoin_replay_segment(scanned[starts[-1].start() :])
    if progress is None:
        _BITCOIN_REPLAY_LOG_CACHE.pop(path, None)
        return None
    _BITCOIN_REPLAY_LOG_CACHE[path] = {
        "device": stat.st_dev,
        "inode": stat.st_ino,
        "size": stat.st_size,
        "startup_marker": startup_marker,
        "start_height": progress["start_height"],
        "target_height": progress["target_height"],
    }
    return progress


def _bitcoin_replay_component(
    progress: dict[str, int | float],
    resource_profile: str | None,
) -> dict[str, Any]:
    profile_text = f", profile={resource_profile}" if resource_profile else ""
    component = _component_progress(
        "bitcoin",
        "STARTING",
        (
            f"recovering chainstate replay at BTC height "
            f"{progress['current_height']}, block-file target={progress['target_height']}, "
            f"start={progress['start_height']}{profile_text}; readiness remains RPC-gated"
        ),
        current=int(progress["processed_blocks"]),
        total=int(progress["total_blocks"]),
        progress_percent=float(progress["progress_percent"]),
    )
    component.update(
        {
            "startup_phase": "chainstate_replay",
            "replay_start_height": int(progress["start_height"]),
            "block_height": int(progress["current_height"]),
            "target_height": int(progress["target_height"]),
            "target_source": "block_file_height_range",
            "progress_source": "bitcoin_debug_log",
        }
    )
    return component


def _snapshot_staging_bytes(staging: Path, files: list[dict[str, Any]]) -> int:
    completed_bytes = 0
    for item in files:
        expected_size = item["size"]
        final_path = staging / PurePosixPath(item["path"]).name
        if final_path.is_file() and not final_path.is_symlink():
            completed_bytes += min(final_path.stat().st_size, expected_size)
            continue

        part_path = final_path.with_name(final_path.name + ".part")
        if not part_path.is_file() or part_path.is_symlink():
            continue
        range_state_path = part_path.with_name(part_path.name + ".ranges.json")
        if not range_state_path.is_file() or range_state_path.is_symlink():
            completed_bytes += min(part_path.stat().st_size, expected_size)
            continue
        try:
            state = _load_json(range_state_path)
            chunk_size = state.get("chunk_size_bytes")
            completed_chunks = state.get("completed_chunks")
            if (
                not isinstance(chunk_size, int)
                or isinstance(chunk_size, bool)
                or chunk_size <= 0
                or not isinstance(completed_chunks, list)
            ):
                continue
            chunk_count = (expected_size + chunk_size - 1) // chunk_size
            indexes = {
                index
                for index in completed_chunks
                if isinstance(index, int)
                and not isinstance(index, bool)
                and 0 <= index < chunk_count
            }
            completed_bytes += sum(
                min(chunk_size, expected_size - index * chunk_size)
                for index in indexes
            )
        except (OSError, ValueError):
            continue
    return completed_bytes


def _snapshot_lifecycle_status(
    layout: ReleaseLayout,
    env: dict[str, str],
) -> dict[str, Any]:
    mode = env.get("SNAPSHOT_MODE", "none")
    if mode == "assumeutxo":
        return {"state": "native", "summary": "Core UTXO bootstrap is managed independently of legacy snapshots"}
    if mode == "none":
        return {
            "state": "not_selected",
            "summary": "no snapshot selected; full synchronization is configured",
            "mode": mode,
        }
    if mode != "balance-history":
        return {
            "state": "configured",
            "summary": f"{mode} snapshot is configured; deep validation remains in doctor",
            "mode": mode,
        }

    try:
        record = _approved_snapshot_record(layout)
    except (OSError, ValueError) as error:
        return {
            "state": "invalid",
            "summary": str(error),
            "mode": mode,
        }
    expected = _snapshot_env_updates(record, layout.snapshot["record"]["url"])
    core = record["components"]["core"]
    expected_bytes = sum(item["size"] for item in core["files"])
    for key in ("BH_SNAPSHOT_FILE", "BH_SNAPSHOT_MANIFEST"):
        if env.get(key) != expected[key]:
            return {
                "state": "invalid",
                "summary": f"{key} does not select the release-approved snapshot",
                "mode": mode,
                "snapshot_release_id": record["snapshot_release_id"],
            }

    root = Path(env.get("BH_SNAPSHOT_HOST_DIR", "")).expanduser().resolve()
    release_id = record["snapshot_release_id"]
    destination = root / release_id
    staging = root / f".{release_id}.core.installing"
    if destination.exists() or destination.is_symlink():
        if not destination.is_dir() or destination.is_symlink():
            return {
                "state": "invalid",
                "summary": "snapshot final path is not a regular directory",
                "mode": mode,
                "snapshot_release_id": release_id,
            }
        approved_record = layout.bundle_dir / layout.snapshot["record"]["path"]
        installed_record = destination / "snapshot-release-record.json"
        if (
            not installed_record.is_file()
            or installed_record.is_symlink()
            or installed_record.read_bytes() != approved_record.read_bytes()
        ):
            return {
                "state": "invalid",
                "summary": "snapshot installed record is missing or differs from the release record",
                "mode": mode,
                "snapshot_release_id": release_id,
            }
        for item in core["files"]:
            path = destination / PurePosixPath(item["path"]).name
            if not path.is_file() or path.is_symlink() or path.stat().st_size != item["size"]:
                return {
                    "state": "invalid",
                    "summary": f"snapshot file is missing or has the wrong size: {item['path']}",
                    "mode": mode,
                    "snapshot_release_id": release_id,
                }
        return {
            "state": "installed",
            "summary": f"release-approved snapshot is installed at BTC height {record['height']}",
            "mode": mode,
            "snapshot_release_id": release_id,
            "height": record["height"],
            "completed_bytes": expected_bytes,
            "expected_bytes": expected_bytes,
        }

    if staging.exists() or staging.is_symlink():
        if not staging.is_dir() or staging.is_symlink():
            return {
                "state": "invalid",
                "summary": "snapshot staging path is not a regular directory",
                "mode": mode,
                "snapshot_release_id": release_id,
            }
        present_files = sum(
            1
            for item in core["files"]
            if (staging / PurePosixPath(item["path"]).name).is_file()
        )
        completed_bytes = _snapshot_staging_bytes(staging, core["files"])
        return {
            "state": "incomplete",
            "summary": (
                "snapshot verification is in progress"
                if completed_bytes >= expected_bytes
                else "snapshot download is resumable"
            ),
            "mode": mode,
            "snapshot_release_id": release_id,
            "complete_file_count": present_files,
            "expected_file_count": len(core["files"]),
            "completed_bytes": completed_bytes,
            "expected_bytes": expected_bytes,
        }
    return {
        "state": "incomplete",
        "summary": "snapshot is selected but its local artifact is missing",
        "mode": mode,
        "snapshot_release_id": release_id,
        "complete_file_count": 0,
        "expected_file_count": len(core["files"]),
        "completed_bytes": 0,
        "expected_bytes": expected_bytes,
    }


def _script_registry_component(
    layout: ReleaseLayout,
    env: dict[str, str],
    service: dict[str, Any] | None,
    balance_readiness: dict[str, Any] | None = None,
    balance_error: str | None = None,
) -> dict[str, Any]:
    if env.get("BH_SCRIPT_REGISTRY_ENABLED", "0") != "1":
        return _component_progress(
            "script_registry",
            "SKIPPED",
            "optional historical script-registry sidecar is disabled",
        )
    try:
        record = _approved_snapshot_record(layout)
        registry = record["components"]["script_registry"]
        if not isinstance(registry, dict):
            raise ValueError("release record has no script-registry component")
        expected_id = registry["artifact_id"]
        if env.get("BH_SCRIPT_REGISTRY_ARTIFACT_ID") != expected_id:
            raise ValueError("selected script-registry artifact differs from the release record")
        expected_bytes = sum(item["size"] for item in registry["files"])
        root = Path(env["BH_DATA_HOST_DIR"]).expanduser().resolve()
        sidecar_root = root / "auxiliary/script-registry"
        state_path = sidecar_root / "state.json"
        attempt_path = sidecar_root / "attempt.json"
        state: dict[str, Any] = {}
        if state_path.is_symlink():
            raise ValueError("script-registry active state must not be a symlink")
        if state_path.is_file() and not state_path.is_symlink():
            state = _load_json(state_path)
            active = state.get("active")
            if (
                state.get("schema_version")
                == "balance-history-script-registry-activation:v1"
                and state.get("state") == "ready"
                and isinstance(active, dict)
                and active.get("registry_artifact_id") == expected_id
            ):
                local = _script_registry_doctor_status(layout, env)
                if local["state"] != "ok":
                    raise ValueError(local["summary"])
                runtime = (
                    balance_readiness.get("script_registry")
                    if balance_readiness is not None
                    else None
                )
                if not isinstance(runtime, dict):
                    return _component_progress(
                        "script_registry",
                        "WAITING",
                        "local sidecar checks passed; waiting for balance-history registry readiness"
                        + (f": {balance_error}" if balance_error else ""),
                    )
                if runtime.get("state") in {"failed", "conflict"}:
                    return _component_progress(
                        "script_registry",
                        "FAILED",
                        f"runtime registry {runtime['state']}: {runtime.get('last_error') or 'unknown error'}",
                    )
                if runtime.get("state") != "ready":
                    return _component_progress(
                        "script_registry",
                        "WAITING",
                        f"waiting for runtime sidecar activation: state={runtime.get('state')}",
                    )
                capabilities = runtime.get("capabilities")
                if (
                    runtime.get("registry_artifact_id") != expected_id
                    or runtime.get("core_snapshot_id") != record["core_snapshot_id"]
                    or runtime.get("base_height") != record["height"]
                    or runtime.get("base_block_hash") != record["btc_block_hash"]
                    or runtime.get("coverage_mode") != "snapshot_plus_sidecar"
                    or not isinstance(capabilities, dict)
                    or capabilities.get("script_registry_lookup") is not True
                    or capabilities.get("script_registry_complete_coverage") is not True
                    or runtime.get("last_error") is not None
                ):
                    raise ValueError("runtime registry identity or coverage differs from the selected sidecar")
                return _component_progress(
                    "script_registry",
                    "READY",
                    f"optional sidecar active at BTC height {record['height']}",
                    current=expected_bytes,
                    total=expected_bytes,
                    unit="bytes",
                )
        attempt: dict[str, Any] = {}
        if attempt_path.is_symlink():
            raise ValueError("script-registry attempt state must not be a symlink")
        if attempt_path.is_file() and not attempt_path.is_symlink():
            attempt = _load_json(attempt_path)
            if attempt.get("schema_version") != "balance-history-script-registry-attempt:v1":
                raise ValueError("script-registry attempt state has an unsupported schema")
            if attempt.get("artifact_id") not in {None, expected_id}:
                raise ValueError("script-registry attempt targets a different artifact")
        attempt_state = attempt.get("state")
        if attempt_state == "downloading":
            staging = (
                sidecar_root
                / "bases"
                / f".{expected_id}.script_registry.installing"
            )
            completed = _snapshot_staging_bytes(staging, registry["files"])
            return _component_progress(
                "script_registry",
                "INSTALLING",
                "downloading and hashing optional registry sidecar",
                current=completed,
                total=expected_bytes,
                unit="bytes",
            )
        if attempt_state == "verifying":
            return _component_progress(
                "script_registry",
                "VERIFYING",
                "verifying signature, SQLite integrity, identity and exact row count",
                current=expected_bytes,
                total=expected_bytes,
                unit="bytes",
            )
        if attempt_state == "failed":
            error = attempt.get("last_error")
            return _component_progress(
                "script_registry",
                "FAILED",
                f"optional sidecar install failed: {error or 'unknown error'}",
            )
        if state.get("state") in {"failed", "conflict"}:
            return _component_progress(
                "script_registry",
                "FAILED",
                f"optional sidecar activation failed: {state.get('last_error') or 'unknown error'}",
            )
        if service is not None and service.get("state") == "running":
            return _component_progress(
                "script_registry",
                "STARTING",
                "optional sidecar installer is starting",
            )
        return _component_progress(
            "script_registry",
            "WAITING",
            "optional sidecar is selected and waiting for the core snapshot gate",
        )
    except (KeyError, OSError, ValueError) as error:
        return _component_progress("script_registry", "BLOCKED", str(error))


def _script_registry_doctor_status(
    layout: ReleaseLayout,
    env: dict[str, str],
) -> dict[str, str]:
    if env.get("SNAPSHOT_MODE") == "assumeutxo":
        return {"state": "skipped", "summary": "external registry snapshot is disabled; balance-history maintains the native observed-script registry"}
    if env.get("BH_SCRIPT_REGISTRY_ENABLED", "0") != "1":
        return {
            "state": "skipped",
            "summary": "optional historical script-registry sidecar is disabled",
        }
    try:
        record = _approved_snapshot_record(layout)
        registry = record["components"]["script_registry"]
        if not isinstance(registry, dict):
            raise ValueError("release record has no script-registry component")
        expected_id = registry["artifact_id"]
        if env.get("BH_SCRIPT_REGISTRY_RECORD_URL") != layout.snapshot["record"]["url"]:
            raise ValueError("script-registry record URL differs from the release manifest")
        if env.get("BH_SCRIPT_REGISTRY_ARTIFACT_ID") != expected_id:
            raise ValueError("script-registry artifact ID differs from the release record")
        root = Path(env["BH_DATA_HOST_DIR"]).expanduser().resolve()
        sidecar_root = root / "auxiliary/script-registry"
        state_path = sidecar_root / "state.json"
        if not state_path.exists():
            attempt_path = sidecar_root / "attempt.json"
            if state_path.is_symlink():
                raise ValueError("script-registry active state must not be a symlink")
            if attempt_path.exists() or attempt_path.is_symlink():
                if not attempt_path.is_file() or attempt_path.is_symlink():
                    raise ValueError("script-registry attempt state is not a regular file")
                attempt = _load_json(attempt_path)
                if attempt.get("state") == "failed":
                    return {
                        "state": "warning",
                        "summary": "latest optional sidecar installation attempt failed",
                        "action": "usdb-node snapshot install-registry",
                    }
            return {
                "state": "pending",
                "summary": "optional sidecar is selected but has not been activated",
                "action": "usdb-node snapshot install-registry",
            }
        if not state_path.is_file() or state_path.is_symlink():
            raise ValueError("script-registry active state is not a regular file")
        state = _load_json(state_path)
        if set(state) != {
            "schema_version",
            "state",
            "active",
            "last_error",
            "updated_at",
        }:
            raise ValueError("script-registry active state fields are not canonical")
        if state["schema_version"] != "balance-history-script-registry-activation:v1":
            raise ValueError("script-registry active state has an unsupported schema")
        active = state.get("active")
        if state.get("state") != "ready" or not isinstance(active, dict):
            return {
                "state": "warning",
                "summary": f"optional sidecar is not active: state={state.get('state')}",
                "action": "usdb-node snapshot install-registry",
            }
        if set(active) != {
            "registry_artifact_id",
            "manifest_file",
            "manifest_sha256",
        }:
            raise ValueError("script-registry active pointer fields are not canonical")
        if state["last_error"] is not None:
            raise ValueError("ready script-registry state must not contain an error")
        if active["registry_artifact_id"] != expected_id:
            return {
                "state": "warning",
                "summary": "a previous verified sidecar remains active while the selected replacement is pending",
                "action": "usdb-node snapshot install-registry",
            }
        manifest_name = next(
            PurePosixPath(item["path"]).name
            for item in registry["files"] if item["role"] == "manifest"
        )
        if active["manifest_file"] != manifest_name:
            raise ValueError("active script-registry manifest differs from the release record")
        artifact_dir = sidecar_root / "bases" / expected_id
        if not artifact_dir.is_dir() or artifact_dir.is_symlink():
            raise ValueError("active script-registry artifact directory is missing or unsafe")
        approved_record = layout.bundle_dir / layout.snapshot["record"]["path"]
        installed_record = artifact_dir / "snapshot-release-record.json"
        if (
            not installed_record.is_file()
            or installed_record.is_symlink()
            or installed_record.read_bytes() != approved_record.read_bytes()
        ):
            raise ValueError("active script-registry release record is missing or differs")
        for item in registry["files"]:
            path = artifact_dir / PurePosixPath(item["path"]).name
            if not path.is_file() or path.is_symlink() or path.stat().st_size != item["size"]:
                raise ValueError(
                    f"active script-registry file is missing or has the wrong size: {path.name}"
                )
        manifest = artifact_dir / active["manifest_file"]
        if _sha256(manifest) != active["manifest_sha256"]:
            raise ValueError("active script-registry manifest digest differs from its pointer")
        return {
            "state": "ok",
            "summary": f"verified optional sidecar is active: {expected_id}",
        }
    except (KeyError, OSError, ValueError) as error:
        return {"state": "warning", "summary": str(error)}


def _collect_compose_services(
    layout: ReleaseLayout,
    *,
    command_timeout_secs: float | None = None,
    include_started_at: bool = False,
) -> dict[str, dict[str, Any]]:
    commands = (
        ("run_testnet_bitcoin.sh", ["ps", "--all", "--format", "json"]),
        ("run_testnet_runtime.sh", ["ps", "--all", "--format", "json"]),
    )
    services: dict[str, dict[str, Any]] = {}
    inspect_ids: dict[str, str] = {}
    timing_ids: dict[str, str] = {}
    for helper, arguments in commands:
        result = run_helper(
            layout,
            helper,
            arguments,
            check=False,
            capture_output=True,
            command_timeout_secs=command_timeout_secs,
        )
        if result.returncode != 0:
            raise ValueError("Docker Compose service state could not be read")
        for item in _parse_compose_ps(result.stdout or ""):
            service, status = _normalize_compose_service(item)
            if service in services:
                raise ValueError("duplicate Compose service in node inventory")
            services[service] = status
            # Compose can report Created/ExitCode=0 after an OCI exec failure.
            # Startup diagnostics inspect stopped/starting containers; the progress
            # view can separately request start times without reading environment.
            identifier = item.get("ID")
            if (include_started_at and isinstance(identifier, str)
                    and re.fullmatch(r"[0-9a-f]{12,64}", identifier)):
                timing_ids[identifier] = service
                status.update(container_id=identifier, details_available=False, container_error="")
            if status["state"] in {"created", "exited", "dead", "restarting"} and identifier:
                if not isinstance(identifier, str) or not re.fullmatch(r"[0-9a-f]{12,64}", identifier):
                    raise ValueError("Docker Compose returned an invalid container ID")
                inspect_ids[identifier] = service
    if inspect_ids:
        try:
            result = subprocess.run(
                ["docker", "inspect", "--format", "{{json .State}}", *inspect_ids],
                check=True, capture_output=True, text=True,
                timeout=remaining(command_timeout_secs if command_timeout_secs is not None else 8),
            )
            states = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
            if len(states) != len(inspect_ids):
                raise ValueError("Docker inspect returned an incomplete container state observation")
            for (identifier, service), state in zip(inspect_ids.items(), states):
                if not isinstance(state, dict) or not isinstance(state.get("Status"), str):
                    raise ValueError("Docker inspect returned an invalid container state")
                services[service].update(
                    state=state["Status"].lower(),
                    exit_code=state.get("ExitCode"),
                    container_error=state.get("Error"),
                    container_id=identifier,
                    oom_killed=state.get("OOMKilled"),
                    started_at=state.get("StartedAt"),
                    finished_at=state.get("FinishedAt"),
                )
        except subprocess.CalledProcessError as error:
            raise ValueError("Docker container startup state could not be read") from error
    if timing_ids:
        # Bounded runtime evidence survives rapid restart cycles between polls.
        # Never inspect credentials; missing evidence must not become zero/False.
        try:
            result = subprocess.run(
                ["docker", "inspect", "--format",
                 '{"started_at":{{json .State.StartedAt}},"finished_at":{{json .State.FinishedAt}},'
                 '"restart_count":{{json .RestartCount}},"oom_killed":{{json .State.OOMKilled}},'
                 '"memory_limit_bytes":{{json .HostConfig.Memory}}}', *timing_ids],
                check=True, capture_output=True, text=True,
                timeout=remaining(command_timeout_secs if command_timeout_secs is not None else 8),
            )
            observations = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
            if len(observations) == len(timing_ids):
                for service, observation in zip(timing_ids.values(), observations):
                    if isinstance(observation, dict):
                        evidence = node_observation.runtime(observation)
                        if service in inspect_ids.values():
                            # Do not splice observations from two process generations.
                            previous = node_observation.runtime(services[service])
                            if any(previous[k] != evidence[k] for k in ("started_at", "finished_at", "oom_killed")):
                                services[service]["container_error"] = "Docker state changed during inspection"
                                continue
                        services[service].update({key: evidence[key] for key in
                            ("started_at", "finished_at", "restart_count", "oom_killed")})
                        services[service]["memory_limit_bytes"] = node_observation.quantity(observation.get("memory_limit_bytes"))
                        if evidence["started_at"] is not None:
                            services[service]["started_at"] = observation["started_at"]
                        services[service]["details_available"] = (
                            type(observation.get("oom_killed")) is bool
                            and node_observation.quantity(observation.get("restart_count")) is not None)
        except (OSError, ValueError, subprocess.SubprocessError):
            pass
    return services


def _runtime_lifecycle_status(layout: ReleaseLayout, *, native_results=None) -> dict[str, Any]:
    try:
        services = _collect_compose_services(layout, include_started_at=native_results is not None)
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {
            "state": "unavailable",
            "summary": "Docker Compose service state could not be read",
            "services": {},
        }

    present_core = [name for name in CORE_RUNTIME_SERVICES if name in services]
    if not present_core:
        return {
            "state": "stopped",
            "summary": "USDB services have not been started",
            "services": services,
        }

    problem_states = {"dead", "exited", "removing", "restarting"}
    failed_processes = [
        name
        for name in CORE_RUNTIME_SERVICES
        if name in services
        and services[name]["state"] in problem_states
    ]
    if (native_results is not None and len(failed_processes) == len(CORE_RUNTIME_SERVICES)
            and all(services[name]["state"] == "exited" for name in CORE_RUNTIME_SERVICES)):
        try:
            evidence, _ = node_restart.inspect(layout, sys.modules[__name__], services)
        except (KeyError, OSError, ValueError, subprocess.SubprocessError) as error:
            return dict(state="degraded", services=services, restart_blocked=True,
                        summary=f"Stopped node requires review before restart: {error}")
        detail = ("orderly shutdown" if evidence["kind"] == "clean_shutdown" else "interrupted host")
        return dict(state="stopped", services=services, restart=evidence,
                    summary=f"Verified {detail} on a previous boot. Resume through normal startup checks.")
    if native_results is not None and "balance-history" in failed_processes:
        # Only a clean, cooperative interruption before publication is resumable.
        # Still run normal startup, resource, identity and readiness checks on up.
        from assumeutxo_node import interrupted_bootstrap, read_progress
        root = read_env(layout.node_env).get("BH_DATA_HOST_DIR")
        if (root and not services.get("usdb-chain") and set(failed_processes) <= {"balance-history", "usdb-indexer"}
                and interrupted_bootstrap(services["balance-history"], read_progress(Path(root) / "bootstrap-progress.json"))
                and all(services[s].get("state") == "exited" and services[s].get("exit_code") == 0
                        and services[s].get("oom_killed") is False and not services[s].get("container_error")
                        for s in failed_processes)):
            return {"state": "starting", "summary": "Native bootstrap interrupted; resume the retained checkpoint with up",
                    "services": services}
    if failed_processes:
        return {
            "state": "degraded",
            "summary": f"core service processes failed: {', '.join(failed_processes)}",
            "services": services,
        }

    missing = [name for name in CORE_RUNTIME_SERVICES if name not in services]
    not_running = [
        name
        for name in CORE_RUNTIME_SERVICES
        if name in services and services[name]["state"] != "running"
    ]
    health_starting = [
        name
        for name in CORE_RUNTIME_SERVICES
        if name in services and services[name]["health"] == "starting"
    ]
    unhealthy = [
        name
        for name in CORE_RUNTIME_SERVICES
        if name in services and services[name]["health"] == "unhealthy"
    ]
    if missing or not_running or health_starting:
        pending = [*missing, *not_running, *health_starting, *unhealthy]
        result: dict[str, Any] = {
            "state": "starting",
            "summary": f"waiting for core services: {', '.join(dict.fromkeys(pending))}",
            "services": services,
        }
        bitcoin = services.get("btc-node")
        if (
            native_results is None
            and bitcoin is not None
            and bitcoin["state"] == "running"
            and bitcoin["health"] == "unhealthy"
        ):
            progress = _bitcoin_startup_progress(layout)
            if progress is not None:
                result["bitcoin_progress"] = progress
        return result
    if unhealthy:
        return {
            "state": "degraded",
            "summary": f"core services are unhealthy: {', '.join(unhealthy)}",
            "services": services,
        }

    readiness_commands = (
        ("btc-node", "run_testnet_bitcoin.sh", ["status"]),
        ("balance-history", "run_testnet_runtime.sh", ["data-status"]),
        ("usdb-indexer", "run_testnet_runtime.sh", ["indexer-status"]),
    )
    readiness: dict[str, str] = {}
    bitcoin_wait = None
    if native_results is not None:
        from assumeutxo_node import parse_lifecycle_probe
        # Complete the independent local observations before the potentially
        # slow Core probe. Startup gates outside a status read keep their order.
        readiness_commands = (*readiness_commands[1:], readiness_commands[0])
    for service, helper, arguments in readiness_commands:
        timeout = (22 if service == "btc-node" else 8) if native_results is not None else None
        try:
            result = run_helper(layout, helper, arguments, check=False, capture_output=True,
                                command_timeout_secs=timeout)
        except subprocess.TimeoutExpired:
            if native_results is None:
                raise
            readiness[service] = "timeout"
            native_results[service] = parse_lifecycle_probe(service, None)
            continue
        ready = result.returncode == 0
        if native_results is not None:
            parsed = native_results[service] = parse_lifecycle_probe(service, result)
            if service != "btc-node" and parsed[0] is not None:
                # Preserve the actual sample time across a potentially slow Core probe.
                parsed[0]["observed_at"] = node_observation.now()
            if service == "btc-node":
                failure = parsed.get("rpc_failure")
                if (parsed.get("error_kind") == "rpc_unavailable" and isinstance(failure, dict)
                        and failure.get("kind") == "warmup" and failure.get("code") == -28):
                    bitcoin_wait = "initializing"
                elif (parsed.get("rpc_available") is True and parsed.get("tip_ready") is False
                        and type(parsed.get("active_height")) is int and type(parsed.get("headers")) is int
                        and 0 <= parsed["active_height"] < parsed["headers"]):
                    bitcoin_wait = "catching_up"
            ready = ready and (parsed.get("tip_ready") is True if service == "btc-node" else parsed[1] is None)
        readiness[service] = "ready" if ready else "not_ready"
    failed = [service for service, state in readiness.items() if state != "ready"]
    if failed:
        return {
            "state": "degraded",
            "summary": f"service readiness checks failed: {', '.join(failed)}",
            "services": services,
            "readiness": readiness,
            **({"bitcoin_wait": bitcoin_wait} if bitcoin_wait else {}),
        }
    return {
        "state": "ready",
        "summary": "all core services are running and ready",
        "services": services,
        "readiness": readiness,
    }


def _component_progress(
    component_id: str,
    state: str,
    detail: str,
    *,
    current: int | None = None,
    total: int | None = None,
    progress_percent: float | None = None,
    unit: str = "blocks",
) -> dict[str, Any]:
    label = dict(PROGRESS_COMPONENTS)[component_id]
    if progress_percent is None and current is not None and total is not None and total > 0:
        progress_percent = min(100.0, max(0.0, current * 100.0 / total))
    return {
        "id": component_id,
        "label": label,
        "state": state,
        "detail": detail,
        "current": current,
        "total": total,
        "progress_percent": progress_percent,
        "unit": unit,
    }


def _directory_has_entries(path: Path) -> bool:
    try:
        return path.is_dir() and next(path.iterdir(), None) is not None
    except OSError:
        return False


def _snapshot_import_state(env: dict[str, str]) -> dict[str, Any]:
    root_value = env.get("BH_DATA_HOST_DIR", "")
    if not root_value:
        return {"state": "invalid", "summary": "BH_DATA_HOST_DIR is not configured"}
    root = Path(root_value).expanduser().resolve()
    marker_path = root / "bootstrap/snapshot-loader.done.json"
    db_has_entries = _directory_has_entries(root / "db")
    if not marker_path.exists():
        return {
            "state": "unmarked",
            "summary": "live RocksDB snapshot import marker is absent",
            "db_has_entries": db_has_entries,
        }
    if not marker_path.is_file() or marker_path.is_symlink():
        return {
            "state": "invalid",
            "summary": "snapshot import marker is not a regular file",
            "db_has_entries": db_has_entries,
        }
    try:
        marker = _load_json(marker_path)
    except (OSError, ValueError) as error:
        return {
            "state": "invalid",
            "summary": f"snapshot import marker is invalid: {error}",
            "db_has_entries": db_has_entries,
        }
    expected = {
        "schema_version": SNAPSHOT_IMPORT_MARKER_SCHEMA_VERSION,
        "snapshot_mode": env.get("SNAPSHOT_MODE", "none"),
        "snapshot_file": env.get("BH_SNAPSHOT_FILE", ""),
        "snapshot_manifest": env.get("BH_SNAPSHOT_MANIFEST", ""),
    }
    for key, value in expected.items():
        if marker.get(key) != value:
            return {
                "state": "invalid",
                "summary": f"snapshot import marker {key} does not match node configuration",
                "db_has_entries": db_has_entries,
            }
    if not isinstance(marker.get("snapshot_manifest_sha256"), str) or not SHA256_RE.fullmatch(
        marker["snapshot_manifest_sha256"]
    ):
        return {
            "state": "invalid",
            "summary": "snapshot import marker has no valid core manifest digest",
            "db_has_entries": db_has_entries,
        }
    if not db_has_entries:
        return {
            "state": "invalid",
            "summary": "snapshot import marker exists but live RocksDB is empty",
            "db_has_entries": False,
        }
    return {
        "state": "installed",
        "summary": "core snapshot is imported into live balance-history RocksDB",
        "db_has_entries": True,
        "installed_at": marker.get("installed_at"),
    }


def _read_snapshot_import_progress(env: dict[str, str]) -> dict[str, Any]:
    root_value = env.get("BH_DATA_HOST_DIR", "")
    if not root_value:
        raise ValueError("BH_DATA_HOST_DIR is not configured")
    progress_path = (
        Path(root_value).expanduser().resolve()
        / "bootstrap/snapshot-loader.progress.json"
    )
    if not progress_path.is_file() or progress_path.is_symlink():
        raise ValueError("snapshot import progress is not available yet")
    progress = _load_json(progress_path)
    if progress.get("schema_version") != SNAPSHOT_IMPORT_PROGRESS_SCHEMA_VERSION:
        raise ValueError("snapshot import progress has an unsupported schema")
    if progress.get("snapshot_file") != env.get("BH_SNAPSHOT_FILE", ""):
        raise ValueError("snapshot import progress does not match the selected artifact")
    if progress.get("state") not in {"running", "complete"}:
        raise ValueError("snapshot import progress has an invalid state")
    if not isinstance(progress.get("stage"), str) or not progress["stage"]:
        raise ValueError("snapshot import progress has no stage")
    for key in (
        "stage_index",
        "stage_count",
        "current",
        "total",
        "stage_current",
        "stage_total",
        "attempt_started_at_unix",
        "stage_started_at_unix",
        "updated_at_unix",
    ):
        value = progress.get(key)
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            raise ValueError(f"snapshot import progress has invalid {key}")
    if (
        progress["stage_index"] == 0
        or progress["stage_count"] == 0
        or progress["stage_index"] > progress["stage_count"]
    ):
        raise ValueError("snapshot import progress has an invalid stage range")
    if progress["total"] > 0 and progress["current"] > progress["total"]:
        raise ValueError("snapshot import progress exceeds its aggregate total")
    if (
        progress["stage_total"] > 0
        and progress["stage_current"] > progress["stage_total"]
    ):
        raise ValueError("snapshot import progress exceeds its stage total")
    if progress.get("unit") not in {"bytes", "entries"}:
        raise ValueError("snapshot import progress has an invalid unit")
    if not isinstance(progress.get("message"), str):
        raise ValueError("snapshot import progress has an invalid message")
    if not (
        progress["attempt_started_at_unix"]
        <= progress["stage_started_at_unix"]
        <= progress["updated_at_unix"]
    ):
        raise ValueError("snapshot import progress has invalid timing order")
    return progress


def _snapshot_progress_metrics(
    progress: dict[str, Any],
    *,
    now_unix: int | None = None,
) -> dict[str, Any]:
    """Derive display-only timing without making wall-clock data an install input."""
    now = int(time.time()) if now_unix is None else now_unix
    attempt_elapsed = max(0, now - progress["attempt_started_at_unix"])
    stage_elapsed = max(0, now - progress["stage_started_at_unix"])
    update_age = max(0, now - progress["updated_at_unix"])
    measured_stage_elapsed = max(
        0,
        progress["updated_at_unix"] - progress["stage_started_at_unix"],
    )
    stage_rate: float | None = None
    stage_eta: int | None = None
    if progress["stage_current"] > 0 and measured_stage_elapsed > 0:
        stage_rate = progress["stage_current"] / measured_stage_elapsed
        if progress["stage_total"] >= progress["stage_current"]:
            remaining = progress["stage_total"] - progress["stage_current"]
            stage_eta = int(remaining / stage_rate) if stage_rate > 0 else None
    return {
        "attempt_elapsed_secs": attempt_elapsed,
        "stage_elapsed_secs": stage_elapsed,
        "last_update_age_secs": update_age,
        "stage_rate_per_sec": stage_rate,
        "stage_eta_secs": stage_eta,
        "progress_stale": update_age > MAX_STALE_SNAPSHOT_PROGRESS_AGE_SECS,
    }


def _progress_rate_text(rate: float, unit: str) -> str:
    if unit == "bytes":
        return f"{_human_size(max(0, int(rate)))}/s"
    if rate >= 100:
        return f"{rate:,.0f} entries/s"
    return f"{rate:,.1f} entries/s"


def _snapshot_component(
    snapshot: dict[str, Any],
    env: dict[str, str],
    loader_service: dict[str, Any] | None,
) -> dict[str, Any]:
    state = snapshot["state"]
    if state == "not_selected":
        return _component_progress("snapshot", "SKIPPED", snapshot["summary"])
    if state == "invalid":
        return _component_progress("snapshot", "BLOCKED", snapshot["summary"])
    if state == "incomplete":
        current = snapshot.get("completed_bytes")
        total = snapshot.get("expected_bytes")
        progress_state = (
            "VERIFYING"
            if isinstance(current, int)
            and isinstance(total, int)
            and total > 0
            and current >= total
            else "INSTALLING"
        )
        return _component_progress(
            "snapshot",
            progress_state,
            snapshot["summary"],
            current=current if isinstance(current, int) else None,
            total=total if isinstance(total, int) else None,
            unit="bytes",
        )
    if state not in {"installed", "configured"}:
        return _component_progress("snapshot", "WAITING", snapshot["summary"])

    import_state = _snapshot_import_state(env)
    if import_state["state"] == "installed":
        return _component_progress(
            "snapshot",
            "READY",
            import_state["summary"],
            current=snapshot.get("completed_bytes"),
            total=snapshot.get("expected_bytes"),
            unit="bytes",
        )
    if import_state["state"] == "invalid":
        return _component_progress("snapshot", "BLOCKED", import_state["summary"])

    loader_state = loader_service.get("state") if loader_service is not None else None
    if loader_state == "running":
        try:
            progress = _read_snapshot_import_progress(env)
        except (OSError, ValueError) as error:
            return _component_progress(
                "snapshot",
                "IMPORTING",
                f"artifact verified; RocksDB import started; {error}",
            )
        metrics = _snapshot_progress_metrics(progress)
        stage = progress["stage"].replace("_", " ")
        timing = [
            f"stage={stage} ({progress['stage_index']}/{progress['stage_count']})",
            f"elapsed={_duration_text(metrics['attempt_elapsed_secs'])}",
            f"stage_elapsed={_duration_text(metrics['stage_elapsed_secs'])}",
        ]
        if metrics["stage_rate_per_sec"] is not None:
            timing.append(
                f"rate={_progress_rate_text(metrics['stage_rate_per_sec'], progress['unit'])}"
            )
        if metrics["stage_eta_secs"] is not None:
            timing.append(f"stage_eta={_duration_text(metrics['stage_eta_secs'])}")
        updated = f"updated={_duration_text(metrics['last_update_age_secs'])} ago"
        timing.append(f"STALE {updated}" if metrics["progress_stale"] else updated)
        detail = ", ".join(timing) + f"; {progress['message']}"
        component = _component_progress(
            "snapshot",
            "IMPORTING",
            detail,
            current=progress["stage_current"],
            total=progress["stage_total"],
            unit=progress["unit"],
        )
        component["label"] = "Core snapshot import"
        component["progress_scope"] = "stage"
        component["stage"] = progress["stage"]
        component["stage_index"] = progress["stage_index"]
        component["stage_count"] = progress["stage_count"]
        component["stage_current"] = progress["stage_current"]
        component["stage_total"] = progress["stage_total"]
        component["aggregate_current"] = progress["current"]
        component["aggregate_total"] = progress["total"]
        component["attempt_started_at_unix"] = progress["attempt_started_at_unix"]
        component["stage_started_at_unix"] = progress["stage_started_at_unix"]
        component["updated_at_unix"] = progress["updated_at_unix"]
        component.update(metrics)
        return component
    if loader_state in {"dead", "exited", "removing", "restarting"}:
        exit_code = loader_service.get("exit_code") if loader_service is not None else None
        error_log = (
            Path(env["BH_DATA_HOST_DIR"]).expanduser().resolve()
            / "logs/balance-history_install_snapshot_rCURRENT.log"
        )
        try:
            last_progress = _read_snapshot_import_progress(env)
            last_stage = f"; last_stage={last_progress['stage']}"
        except (OSError, ValueError):
            last_stage = ""
        if loader_state == "exited" and exit_code == 0:
            return _component_progress(
                "snapshot",
                "BLOCKED",
                "snapshot-loader exited successfully but the live RocksDB marker is absent"
                + last_stage,
            )
        suffix = f", exit_code={exit_code}" if exit_code is not None else ""
        component = _component_progress(
            "snapshot",
            "FAILED",
            f"snapshot-loader state={loader_state}{suffix}; "
            f"live RocksDB import is incomplete{last_stage}; inspect {error_log}",
        )
        component["error_log"] = str(error_log)
        return component
    if import_state.get("db_has_entries") is True:
        return _component_progress(
            "snapshot",
            "BLOCKED",
            "live balance-history RocksDB exists without a matching snapshot import marker",
        )
    return _component_progress(
        "snapshot",
        "WAITING",
        "artifact verified; RocksDB import runs after Bitcoin reaches the signed data-start anchor",
        current=snapshot.get("completed_bytes"),
        total=snapshot.get("expected_bytes"),
        unit="bytes",
    )


def _failed_container_component(
    component_id: str,
    service: dict[str, Any] | None,
    waiting_detail: str,
) -> dict[str, Any] | None:
    if service is None:
        return _component_progress(component_id, "WAITING", waiting_detail)
    state = service["state"]
    if state in {"dead", "exited", "removing", "restarting"} or _container_start_failed(service):
        exit_code = service.get("exit_code")
        suffix = f", exit_code={exit_code}" if exit_code is not None else ""
        if service.get("container_error"):
            suffix += f"; {service['container_error']}"
        return _component_progress(
            component_id,
            "FAILED",
            f"container state={state}{suffix}",
        )
    if state != "running":
        return _component_progress(component_id, "STARTING", f"container state={state}")
    return None


def _container_start_failed(service: dict[str, Any] | None) -> bool:
    """Distinguish failed starts from clean stops recorded for a managed restart."""
    return bool(service and service.get("state") != "running" and (
        service.get("container_error")
        or service.get("exit_code") not in {None, 0}
        or service.get("state") in {"dead", "restarting"}
    ))


def _minting_startup_progress(services, *, observation_available=True):
    """Record proven pre-start waits from the existing inventory, not readiness."""
    result = {}
    for key, name in (("bitcoin_not_started", "btc-node"), ("ord_not_started", "ord-server")):
        service = services.get(name)
        # Missing inventory or inspect details cannot prove a clean pending start.
        result[key] = observation_available and (service is None or (
            service.get("state") == "created" and service.get("details_available") is True
            and not _container_start_failed(service) and service.get("oom_killed") is False
            and service.get("restart_count") == 0 and service.get("started_at") is None))
    return result


def _control_plane_progress(services, *, observation_available=True):
    """Report the private console independently from chain consensus readiness."""
    if not observation_available:
        return dict(id="control_plane", state="UNAVAILABLE", observation_unavailable=True)
    service = services.get("usdb-control-plane", {})
    if _container_start_failed(service) or service.get("state") in {"exited", "dead", "paused", "restarting"}:
        state = "FAILED"
    elif service.get("state") == "running":
        state = "READY" if service.get("health") == "healthy" else "FAILED" if service.get("health") == "unhealthy" else "STARTING"
    else:
        state = "WAITING"
    return dict(id="control_plane", state=state)


def _chain_startup_gate_component(services: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    """Expose one-shot gate failures before interpreting a missing chain as waiting."""
    if services.get("usdb-chain", {}).get("state") == "running":
        jobs = ()
    else:
        jobs = ("usdb-chain-init", "paired-checkpoint-recovery")
    for name in jobs:
        service = services.get(name)
        if _container_start_failed(service):
            component = _failed_container_component("usdb_chain", service, "")
            assert component is not None
            component["detail"] = f"chain startup failed: {name}; {component['detail']}"
            return component
    for name in jobs:
        if name != "usdb-control-plane" and services.get(name, {}).get("state") in {"created", "running"}:
            return _component_progress(
                "usdb_chain", "STARTING", f"chain startup gate {name}: {services[name]['state']}",
            )
    return None


def _read_service_readiness(
    layout: ReleaseLayout,
    helper: str,
    arguments: list[str],
    expected_service: str,
) -> tuple[dict[str, Any] | None, str | None]:
    try:
        result = run_helper(
            layout,
            helper,
            arguments,
            check=False,
            capture_output=True,
            command_timeout_secs=8,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        return None, str(error)
    return _parse_service_readiness(result, expected_service)


def _parse_service_readiness(result, expected_service):
    """Apply the same service and type checks to a same-round lifecycle response."""
    if result.returncode != 0:
        detail = (result.stderr or "").strip().splitlines()
        return None, detail[-1] if detail else "readiness RPC is unavailable"
    try:
        readiness = json.loads((result.stdout or "").strip())
    except json.JSONDecodeError:
        return None, "readiness RPC returned invalid JSON"
    if not isinstance(readiness, dict):
        return None, "readiness RPC result is not an object"
    if readiness.get("service") != expected_service:
        return None, "readiness RPC returned the wrong service identity"
    if not isinstance(readiness.get("consensus_ready"), bool):
        return None, "readiness RPC omitted consensus_ready"
    return readiness, None


def _indexed_service_component(
    component_id: str,
    service: dict[str, Any] | None,
    readiness: dict[str, Any] | None,
    error: str | None,
    waiting_detail: str,
) -> dict[str, Any]:
    component = _indexed_service_progress(component_id, service, readiness, error, waiting_detail)
    component["readiness"] = node_observation.readiness(readiness)
    component["runtime"] = node_observation.runtime(service)
    return component


def _indexed_service_progress(
    component_id: str,
    service: dict[str, Any] | None,
    readiness: dict[str, Any] | None,
    error: str | None,
    waiting_detail: str,
) -> dict[str, Any]:
    """Keep display phases separate from the structured service evidence."""
    container_state = _failed_container_component(component_id, service, waiting_detail)
    if container_state is not None:
        return container_state
    if readiness is None:
        return _component_progress(
            component_id,
            "STARTING",
            error or "waiting for readiness RPC",
        )

    current = readiness.get("current")
    total = readiness.get("total")
    current_value = current if isinstance(current, int) and not isinstance(current, bool) else None
    total_value = total if isinstance(total, int) and not isinstance(total, bool) else None
    detail_parts: list[str] = []
    if component_id == "usdb_indexer":
        # The scan target can stay frozen during snapshot-history backfill while
        # upstream advances. Display the heights used by the readiness gate.
        synced_height = readiness.get("synced_block_height")
        upstream_height = readiness.get("balance_history_stable_height")
        if all(isinstance(value, int) and not isinstance(value, bool) and value >= 0
               for value in (synced_height, upstream_height)):
            current_value, total_value = synced_height, upstream_height
            detail_parts.append(f"remaining_blocks={max(0, upstream_height - synced_height)}")
    phase = readiness.get("phase")
    if isinstance(phase, str) and phase:
        detail_parts.append(f"phase={phase}")
    message = readiness.get("message")
    if isinstance(message, str) and message:
        detail_parts.append(message)
    blockers = readiness.get("blockers")
    if (component_id == "usdb_indexer" and not readiness["consensus_ready"]
            and readiness.get("synced_block_height") is None and current_value in (None, 0) and total_value in (None, 0)
            and readiness.get("block_processing_pending_height") is None and isinstance(blockers, list)
            and any(value in blockers for value in ("UpstreamReadinessUnknown", "UpstreamSnapshotMissing"))):
        component = _component_progress(component_id, "WAITING", "Waiting for balance-history queryable baseline; indexing has not started")
        component.update(progress_phase="waiting_for_upstream", blockers=blockers)
        return component
    if isinstance(blockers, list) and blockers:
        detail_parts.append("blockers=" + ",".join(str(item) for item in blockers))
    state = "READY" if readiness["consensus_ready"] else "SYNCING"
    component = _component_progress(
        component_id,
        state,
        "; ".join(detail_parts) or "readiness state received",
        current=current_value,
        total=total_value,
    )
    component["progress_phase"] = phase
    if component_id == "usdb_indexer" and all(
        isinstance(value, int) and not isinstance(value, bool) and value >= 0
        for value in (readiness.get("synced_block_height"), readiness.get("balance_history_stable_height"))
    ):
        component["sync_target_source"] = "balance_history_stable_height"
    return component


def _balance_history_component(
    snapshot_component: dict[str, Any],
    service: dict[str, Any] | None,
    readiness: dict[str, Any] | None,
    error: str | None,
    waiting_detail: str,
) -> dict[str, Any]:
    service_state = service.get("state") if service is not None else None
    if snapshot_component["state"] == "IMPORTING" and service_state in {None, "created"}:
        stage = snapshot_component.get("stage")
        stage_index = snapshot_component.get("stage_index")
        stage_count = snapshot_component.get("stage_count")
        if isinstance(stage, str) and isinstance(stage_index, int) and isinstance(stage_count, int):
            snapshot_detail = (
                f"waiting for independent Core snapshot import stage "
                f"{stage.replace('_', ' ')} ({stage_index}/{stage_count})"
            )
        else:
            snapshot_detail = "waiting for independent Core snapshot import to complete"
        return _component_progress("balance_history", "WAITING", snapshot_detail)
    if snapshot_component["state"] in {"BLOCKED", "FAILED"} and service_state in {
        None,
        "created",
    }:
        return _component_progress(
            "balance_history",
            "BLOCKED",
            "not started because Core snapshot import did not complete; "
            + snapshot_component["detail"],
        )
    return _indexed_service_component(
        "balance_history",
        service,
        readiness,
        error,
        waiting_detail,
    )


def _host_rpc_url(env: dict[str, str], address_key: str, port_key: str, default_port: int) -> str:
    address = env.get(address_key, "127.0.0.1") or "127.0.0.1"
    if address == "0.0.0.0":
        address = "127.0.0.1"
    elif address == "::":
        address = "::1"
    if ":" in address and not address.startswith("["):
        address = f"[{address}]"
    port = env.get(port_key, str(default_port)) or str(default_port)
    return f"http://{address}:{port}"


@trace_chain_rpc
def _json_rpc_batch(
    url: str,
    calls: tuple[tuple[str, list[Any]], ...],
    *,
    timeout_secs: float = 3,
) -> dict[str, Any]:
    payload = [
        {"jsonrpc": "2.0", "id": index, "method": method, "params": params}
        for index, (method, params) in enumerate(calls, start=1)
    ]
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout_secs) as response:
            values = json.load(response)
    except (OSError, urllib.error.URLError, json.JSONDecodeError) as error:
        raise ValueError(f"USDB chain RPC is unavailable: {error}") from error
    if not isinstance(values, list):
        raise ValueError("USDB chain RPC batch response must be a list")
    by_id: dict[int, Any] = {}
    for value in values:
        if not isinstance(value, dict) or type(value.get("id")) is not int:
            raise ValueError("USDB chain RPC returned an invalid batch item")
        if value["id"] in by_id:
            raise ValueError("USDB chain RPC returned a duplicate batch ID")
        if value.get("error") is not None:
            raise ValueError(f"USDB chain RPC returned an error: {value['error']}")
        by_id[value["id"]] = value.get("result")
    if set(by_id) != set(range(1, len(calls) + 1)):
        raise ValueError("USDB chain RPC returned an incomplete batch")
    return {method: by_id[index] for index, (method, _params) in enumerate(calls, start=1)}


def _hex_quantity(value: Any, label: str) -> int:
    if not isinstance(value, str) or re.fullmatch(r"0x(?:0|[1-9a-fA-F][0-9a-fA-F]*)", value) is None:
        raise ValueError(f"{label} is not a canonical hex quantity")
    return int(value, 16)


def _chain_component(
    layout: ReleaseLayout,
    env: dict[str, str],
    service: dict[str, Any] | None,
    *,
    chain_view=None,
) -> dict[str, Any]:
    import usdb_peers
    try:
        operation = usdb_peers.read_state(layout)
    except (OSError, ValueError) as error:
        return _component_progress("usdb_chain", "BLOCKED", f"Cannot read peer operation: {error}")
    if operation and operation["phase"] != "APPLIED":
        return _component_progress("usdb_chain", "BLOCKED" if operation.get("error") else "STARTING",
            operation.get("error", f"applying seed configuration; phase={operation['phase']}"))
    container_state = _failed_container_component(
        "usdb_chain",
        service,
        "waiting for upstream readiness checks",
    )
    if container_state is not None:
        return container_state
    try:
        # The mining observer already validated the genesis, network and node ID.
        # A new latest block is still required for a matching height and hash.
        if chain_view is not None:
            syncing, peer_count = chain_view["syncing"], chain_view["peers"]
        else:
            syncing, peer_count = _chain_sync_view(layout, env)
        if peer_count is None:
            return _component_progress("usdb_chain", "BLOCKED", "chain identity differs from the release manifest")
        latest = _json_rpc_batch(
            _host_rpc_url(env, "USDB_HTTP_BIND_ADDRESS", "USDB_HTTP_BIND_PORT", 8545),
            (("eth_getBlockByNumber", ["latest", False]),),
        )["eth_getBlockByNumber"]
        if not isinstance(latest, dict) or re.fullmatch(r"0x[0-9a-fA-F]{64}", str(latest.get("hash"))) is None:
            raise ValueError("USDB chain latest block is unavailable or has an invalid hash")
        block_number = _hex_quantity(latest.get("number"), "latest block number")
        head = {"number": block_number, "hash": latest["hash"].lower()}
        if "timestamp" in latest:
            head["timestamp"] = _hex_quantity(latest["timestamp"], "latest block timestamp")
        if syncing is False:
            state, reason, detail = usdb_peers.membership(layout, env, syncing=syncing, peer_count=peer_count,
                                                        node_id=chain_view.get("node_id") if chain_view else None)
            return {**_component_progress(
                "usdb_chain",
                state,
                f"block={block_number}, peers={peer_count}; {reason}: {detail}",
                current=block_number,
            ), "head": head, "peer_count": peer_count, "membership": reason}
        if not isinstance(syncing, dict):
            raise ValueError("eth_syncing returned an invalid result")
        current = _hex_quantity(syncing.get("currentBlock"), "eth_syncing.currentBlock")
        highest = _hex_quantity(syncing.get("highestBlock"), "eth_syncing.highestBlock")
        return {**_component_progress(
            "usdb_chain",
            "SYNCING",
            f"peers={peer_count}",
            current=current,
            total=highest,
        ), "head": head, "peer_count": peer_count}
    except ValueError as error:
        return {**_component_progress("usdb_chain", "STARTING", str(error)), "observation_unavailable": True}


def _chain_sync_view(layout, env):
    results = _json_rpc_batch(
        _host_rpc_url(env, "USDB_HTTP_BIND_ADDRESS", "USDB_HTTP_BIND_PORT", 8545),
        (("eth_chainId", []), ("eth_getBlockByNumber", ["0x0", False]), ("eth_syncing", []), ("net_peerCount", [])),
    )
    chain_id = _hex_quantity(results["eth_chainId"], "eth_chainId")
    peer_count = _hex_quantity(results["net_peerCount"], "net_peerCount")
    genesis = results["eth_getBlockByNumber"]
    if not isinstance(genesis, dict) or not isinstance(genesis.get("hash"), str):
        raise ValueError("USDB chain genesis block is unavailable")
    if (chain_id != layout.network_identity["chain_id"] or
            genesis["hash"].lower() != layout.network_identity["genesis_block_hash"].lower()):
        return None, None
    return results["eth_syncing"], peer_count


def _overall_progress_state(components: list[dict[str, Any]]) -> str:
    states = {
        component["state"]
        for component in components
        if component["id"] != "script_registry"
    }
    for state in (
        "FAILED",
        "BLOCKED",
        "VERIFYING",
        "INSTALLING",
        "IMPORTING",
        "SYNCING",
        "STARTING",
    ):
        if state in states:
            return state
    if states <= {"READY", "SKIPPED"}:
        return "READY"
    return "WAITING"


def _resource_progress(layout, env, services, components) -> tuple[dict[str, Any], bool]:
    """Share planned-stop display and actual budget checks across bootstrap modes."""
    resources: dict[str, Any] = {}
    resource_waiting = False
    try:
        resources["mode"] = resource_mode(env)
        if resources["mode"] == "auto":
            import node_resource_lifecycle as lifecycle
            memory = effective_memory_bytes()
            if lifecycle.capacity_changed(env, memory):
                recovery, _ = lifecycle.assess_recovery(env, memory, _read_resource_state(layout), services)
                if recovery:
                    resources.update(recovery=recovery, error=lifecycle.recovery_summary(recovery))
                    return resources, True
            services = services or {}
            validate_resource_environment(env, memory)
            resources["phase"] = env["USDB_RESOURCE_PHASE"]
            resources["bootstrap_schedule"] = env.get("USDB_BOOTSTRAP_SCHEDULE", "auto")
            resources["policy_version"] = env.get(POLICY_VERSION_KEY, "1")
            resources["runtime_budget"] = env.get("USDB_RESOURCE_RUNTIME_BUDGET")
            resources["storage_profile"] = env.get("USDB_STORAGE_PROFILE", "legacy")
            resources["memory_percent"] = env.get("USDB_RESOURCE_MEMORY_PERCENT")
            plan = build_resource_plan(int(env["USDB_RESOURCE_HOST_MEMORY_BYTES"]), resources["phase"], env)
            resources["memory_limits"] = plan.limits
            resources["system_reserve_bytes"] = plan.reserve_bytes
            resources["unallocated_bytes"] = max(0, plan.host_memory_bytes - plan.total_bytes)
            state = _read_resource_state(layout)
            resources["transition_pending"] = bool(state.get("pending"))
            resources["target_phase"] = state.get("phase")
            resources["recover_services"] = state.get("recover_services", [])
            resource_waiting = bool(not chain_resources_ready(env)
                                    or state.get("pending") or state.get("recover_services"))
            waiting = set(state.get("recover_services", []))
            if state.get("pending"):
                waiting.add("btc-node")
            service_names = {"bitcoin": "btc-node", "balance_history": "balance-history",
                             "usdb_indexer": "usdb-indexer", "usdb_chain": "usdb-chain"}
            for component in components:
                service = service_names.get(component["id"])
                if (service in waiting
                        and services.get(service, {}).get("state") in {None, "exited", "created"}
                        and not _container_start_failed(services.get(service))
                        and component["state"] != "BLOCKED"):
                    detail = (f"planned resource transition to {state['phase']}; waiting for managed restart"
                              if state.get("pending") else "waiting for managed service startup")
                    component.update(state="STARTING", detail=detail)
            if not resource_waiting and _overall_progress_state(components) == "READY":
                observed = _resource_containers(layout)
                resources["runtime_adopted"] = all(
                    _resource_container_matches(observed.get(service), env, service)
                    for service in ("btc-node", "balance-history")
                )
                resource_waiting = not resources["runtime_adopted"]
                if not resource_waiting:
                    _check_running_resource_budget(env, observed)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        resources["error"] = str(error)
    return resources, resource_waiting


def _mining_progress(layout, services, chain_component, components, overall, *, native_sample=None):
    """Retain miner role and drift observations for both native and legacy nodes."""
    mining = None
    if services.get("usdb-chain", {}).get("state") == "running" or (layout.node_env.parent / "node.mining.json").exists():
        mining = _mining_status(layout, native_sample=native_sample)
        if mining.get("state") == "SWITCHING" and chain_component["state"] not in {"FAILED", "BLOCKED"}:
            chain_component.update(state="STARTING", detail=mining.get("detail", "Applying mining configuration"))
            overall = _overall_progress_state(components)
        elif mining.get("drift") and overall == "READY":
            overall = "STARTING"
        elif mining.get("state") == "FAILED":
            overall = "FAILED"
        elif mining.get("state") == "BLOCKED" and not mining.get("drift") and overall != "FAILED":
            overall = "BLOCKED"
        elif mining.get("observation_unavailable") and overall == "READY":
            overall = "WAITING"
        from node_mining_activity import OBSERVER
        activity = OBSERVER.observe(layout, mining, chain_component, services.get("usdb-chain", {}))
        if activity is not None:
            mining["activity"] = activity
    return mining, overall


def collect_node_progress(layout: ReleaseLayout) -> dict[str, Any]:
    """Combine service observations with a live startup image-preparation stage."""
    from node_image_progress import add_image_preparation
    from node_controller_status import inspect_controller, apply_controller_guidance
    controller = inspect_controller(layout, node=sys.modules[__name__])
    # Share one bounded systemd observation between progress and diagnostic details.
    controller_state = (controller["runtime_state"] if controller.get("observation_available") else
                        "uninstalled" if controller["state"] == "missing" else "unavailable")
    report = add_image_preparation(layout, _collect_node_progress(layout, controller_state=controller_state))
    report["network"] = _status_network_identity(layout)
    import usdb_minting
    report["minting"] = usdb_minting.progress(read_env(layout.node_env)) if layout.node_env.is_file() else usdb_minting.progress({})
    try:
        report["node_role"] = read_env(layout.node_env).get("USDB_NODE_ROLE", "unknown")
    except (OSError, ValueError):
        report["node_role"] = "unconfigured"
    guidance = dict(overall_state=report["overall_state"],
                    checks={"controller": controller, "resources": report.get("resources", {})},
                    next_actions=[], operator_guidance=[])
    # Progress and lifecycle use different overall states. Reuse fresh chain
    # membership evidence so WAITING can still explain a missing seed.
    chain = next((item for item in report["components"] if item["id"] == "usdb_chain"), {})
    if (chain.get("state") in {"WAITING", "SYNCING"} and not chain.get("observation_unavailable")
            and not chain.get("last_observed_at")):
        guidance["checks"]["network_membership"] = {
            "state": chain["state"], "reason": chain.get("membership"),
        }
    report["controller"] = controller
    node_observation.attach(report, layout, sys.modules[__name__])
    if report["observations"]["incidents"]["events"]:
        guidance["overall_state"] = report["overall_state"] = "BLOCKED"
        if guidance["checks"]["resources"].pop("recovery", None):
            report["resources"]["error"] = "Review the durable incident before resource recovery."
    apply_controller_guidance(guidance)
    return report


def _status_network_identity(layout: ReleaseLayout) -> dict[str, Any]:
    """Expose the configured public identity even before chain RPC becomes available."""
    identity = getattr(layout, "network_identity", {})
    return {"name": layout.bundle_id, "source": "release_bundle",
            "chain_id": identity.get("chain_id"), "network_id": identity.get("network_id"),
            "genesis_hash": identity.get("genesis_block_hash"),
            "bitcoin_network": identity.get("btc_network_id")}


def _collect_node_progress(layout: ReleaseLayout, *, controller_state: str | None = None) -> dict[str, Any]:
    if layout.node_env.is_file() and read_env(layout.node_env).get("SNAPSHOT_MODE") == "assumeutxo":
        from assumeutxo_node import collect_native_progress
        return collect_native_progress(layout, controller_state=controller_state)
    observed_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    if controller_state is None:
        controller_state = controller_observed_state(layout)
    if not layout.node_env.is_file():
        components = [
            _component_progress(component_id, "WAITING", "node configuration is missing")
            for component_id, _label in PROGRESS_COMPONENTS
        ]
        return {
            "schema_version": NODE_PROGRESS_SCHEMA_VERSION,
            "release_id": layout.release_id,
            "network_bundle_id": layout.bundle_id,
            "observed_at": observed_at,
            "controller_state": controller_state,
            "overall_state": "WAITING",
            "auxiliary_state": "PARTIAL",
            "components": components,
            "control_plane": _control_plane_progress({}, observation_available=False),
        }
    try:
        env = read_env(layout.node_env)
        snapshot_lifecycle = _snapshot_lifecycle_status(layout, env)
    except (OSError, ValueError) as error:
        env = {}
        snapshot_lifecycle = {
            "state": "invalid",
            "summary": str(error),
        }

    try:
        services = _collect_compose_services(layout, command_timeout_secs=8, include_started_at=True)
    except (OSError, ValueError, subprocess.TimeoutExpired) as error:
        snapshot_component = _snapshot_component(snapshot_lifecycle, env, None)
        registry_component = _script_registry_component(layout, env, None)
        components = [snapshot_component, registry_component]
        components.extend(
            {**_component_progress(component_id, "BLOCKED", str(error)),
             "runtime": node_observation.runtime({"status": "unavailable"})}
            for component_id in ("bitcoin", "balance_history", "usdb_indexer", "usdb_chain")
        )
        resources, _ = _resource_progress(layout, env, None, components)
        return {
            "schema_version": NODE_PROGRESS_SCHEMA_VERSION,
            "release_id": layout.release_id,
            "network_bundle_id": layout.bundle_id,
            "observed_at": observed_at,
            "controller_state": controller_state,
            "resources": resources,
            "overall_state": _overall_progress_state(components),
            "auxiliary_state": (
                "READY"
                if registry_component["state"] in {"READY", "SKIPPED"}
                else "PARTIAL"
            ),
            "components": components,
            "control_plane": _control_plane_progress({}, observation_available=False),
        }

    snapshot_component = _snapshot_component(
        snapshot_lifecycle,
        env,
        services.get("snapshot-loader"),
    )
    bitcoin_service = services.get("btc-node")
    bitcoin: dict[str, Any] | None = None
    bitcoin_component = _failed_container_component(
        "bitcoin",
        bitcoin_service,
        "waiting for Bitcoin Core startup",
    )
    if bitcoin_component is None:
        try:
            bitcoin = _bitcoin_startup_progress(layout, command_timeout_secs=8)
        except (OSError, subprocess.TimeoutExpired):
            bitcoin = None
        status = bitcoin.get("status") if isinstance(bitcoin, dict) else None
        replay_progress = (
            _bitcoin_replay_log_progress(env) if not isinstance(status, dict) else None
        )
        if replay_progress is not None:
            bitcoin_component = _bitcoin_replay_component(
                replay_progress,
                env.get("BTC_RESOURCE_PROFILE", DEFAULT_BITCOIN_RESOURCE_PROFILE),
            )
        elif bitcoin is None:
            bitcoin_component = _component_progress(
                "bitcoin",
                "STARTING",
                "container is running; height is unavailable until the Bitcoin readiness RPC responds",
            )
        else:
            if not isinstance(status, dict):
                bitcoin_component = _component_progress(
                    "bitcoin",
                    "STARTING",
                    _bitcoin_progress_summary(
                        bitcoin,
                        env.get("BTC_RESOURCE_PROFILE", DEFAULT_BITCOIN_RESOURCE_PROFILE),
                    ),
                )
            else:
                verification = status.get("verification_progress")
                bitcoin_component = _component_progress(
                    "bitcoin",
                    "READY" if bitcoin["ready"] else "SYNCING",
                    _bitcoin_progress_summary(
                        bitcoin,
                        env.get("BTC_RESOURCE_PROFILE", DEFAULT_BITCOIN_RESOURCE_PROFILE),
                    ),
                    current=status.get("blocks") if isinstance(status.get("blocks"), int) else None,
                    total=status.get("headers") if isinstance(status.get("headers"), int) else None,
                    progress_percent=(
                        verification * 100
                        if isinstance(verification, (int, float))
                        and not isinstance(verification, bool)
                        else None
                    ),
                )
                bitcoin_component["verification_progress"] = verification

    balance_service = services.get("balance-history")
    balance_readiness: dict[str, Any] | None = None
    balance_error: str | None = None
    if balance_service is not None and balance_service["state"] == "running":
        balance_readiness, balance_error = _read_service_readiness(
            layout,
            "run_testnet_runtime.sh",
            ["data-status"],
            "balance-history",
        )
    # Reuse the same RPC observation for core and optional registry progress.
    registry_component = _script_registry_component(
        layout,
        env,
        services.get("script-registry-installer"),
        balance_readiness,
        balance_error,
    )
    try:
        data_start = _bitcoin_data_start_anchor(layout, env)
        data_start_detail = (
            f"waiting for Bitcoin tip {data_start.minimum_tip_height}; stable anchor "
            f"{data_start.stable_height} uses lag {data_start.stable_lag_blocks}"
        )
        if data_start.block_hash is not None:
            data_start_detail += " with the signed snapshot block-hash match"
    except ValueError as error:
        data_start_detail = f"Bitcoin data-start gate is invalid: {error}"
    balance_component = _balance_history_component(
        snapshot_component,
        balance_service,
        balance_readiness,
        balance_error,
        data_start_detail,
    )

    indexer_service = services.get("usdb-indexer")
    indexer_readiness: dict[str, Any] | None = None
    indexer_error: str | None = None
    if indexer_service is not None and indexer_service["state"] == "running":
        indexer_readiness, indexer_error = _read_service_readiness(
            layout,
            "run_testnet_runtime.sh",
            ["indexer-status"],
            "usdb-indexer",
        )
    origin_height = layout.network_identity.get("btc_index_origin_height")
    indexer_wait_detail = (
        "waiting for query-ready balance-history state at USDB origin height "
        f"{origin_height if isinstance(origin_height, int) else 'unknown'}"
    )
    indexer_component = _indexed_service_component(
        "usdb_indexer",
        indexer_service,
        indexer_readiness,
        indexer_error,
        indexer_wait_detail,
    )
    chain_component = _chain_component(layout, env, services.get("usdb-chain"))
    components = [
        snapshot_component,
        registry_component,
        bitcoin_component,
        balance_component,
        indexer_component,
        chain_component,
    ]
    resources, resource_waiting = _resource_progress(layout, env, services, components)
    # Startup failures take precedence over the durable restart intent, which
    # intentionally remains present until the controller completes the attempt.
    gate_component = _chain_startup_gate_component(services)
    if gate_component is not None and (
        gate_component["state"] == "FAILED" or chain_component["state"] not in {"FAILED", "BLOCKED"}
    ):
        chain_component.update(gate_component)
    overall = _overall_progress_state(components)
    # The watch client must not detach before the controller finishes the handoff.
    if overall == "READY" and resource_waiting:
        overall = "STARTING"
    mining, overall = _mining_progress(layout, services, chain_component, components, overall)
    for component in components:
        service_name = {"bitcoin": "btc-node", "balance_history": "balance-history",
                        "usdb_indexer": "usdb-indexer", "usdb_chain": "usdb-chain"}.get(component["id"])
        service = services.get(service_name, {})
        started_at = service.get("started_at")
        elapsed = service_elapsed(started_at, observed_at)
        component["runtime"] = node_observation.runtime(service)
        if service.get("state") == "running" and elapsed is not None:
            component.update(service_started_at=started_at, service_elapsed_secs=elapsed)
    return {
        "schema_version": NODE_PROGRESS_SCHEMA_VERSION,
        "release_id": layout.release_id,
        "network_bundle_id": layout.bundle_id,
        "observed_at": observed_at,
        "controller_state": controller_state,
        "overall_state": "BLOCKED" if "error" in resources else overall,
        "resources": resources,
        "mining": mining,
        "auxiliary_state": (
            "READY"
            if registry_component["state"] in {"READY", "SKIPPED"}
            else "PARTIAL"
        ),
        "components": components,
        "control_plane": _control_plane_progress(services),
        "minting_startup": _minting_startup_progress(services),
    }


def _terminal_refresh_supported(output: Any) -> bool:
    try:
        is_tty = output.isatty()
    except (AttributeError, OSError):
        return False
    terminal = os.environ.get("TERM", "").strip().lower()
    return bool(is_tty and terminal not in {"", "dumb", "unknown"})


def _progress_unicode_supported(output: Any) -> bool:
    """Choose symbols at the terminal boundary, never in the pure renderer."""
    if not _terminal_refresh_supported(output):
        return False
    try:
        "◆✓↻…✗└─├".encode(output.encoding or "ascii")
    except (AttributeError, LookupError, UnicodeEncodeError):
        return False
    return True


class TerminalProgressDisplay:
    """Render a live dashboard in an alternate screen when the TTY supports it."""

    def __init__(self, output: Any, *, enabled: bool = True) -> None:
        self.output = output
        self.live = enabled and _terminal_refresh_supported(output)
        self._active = False

    def start(self) -> None:
        if not self.live or self._active:
            return
        self.output.write(ALT_SCREEN_ENTER + CURSOR_HIDE)
        self.output.flush()
        self._active = True

    def render(self, content: str) -> None:
        prefix = SCREEN_CLEAR if self._active else ""
        self.output.write(prefix + content.rstrip() + "\n")
        self.output.flush()

    def close(self) -> None:
        if not self._active:
            return
        self.output.write(CURSOR_SHOW + ALT_SCREEN_EXIT)
        self.output.flush()
        self._active = False


class NodeProgressHistory:
    """Retain bounded last-good values for transient display-only RPC failures."""

    _COMPONENT_IDS = frozenset(
        {"snapshot", "bitcoin", "balance_history", "usdb_indexer", "usdb_chain"}
    )

    def __init__(self, max_stale_age_secs: float = MAX_STALE_PROGRESS_AGE_SECS) -> None:
        if max_stale_age_secs <= 0:
            raise ValueError("maximum stale progress age must be positive")
        self.max_stale_age_secs = max_stale_age_secs
        self._last_good: dict[str, tuple[float, str, dict[str, Any]]] = {}
        self._timing = ProgressTiming()

    @staticmethod
    def _has_progress(component: dict[str, Any]) -> bool:
        return any(
            isinstance(component.get(key), (int, float))
            and not isinstance(component.get(key), bool)
            for key in ("current", "total", "progress_percent")
        )

    def apply(
        self,
        report: dict[str, Any],
        *,
        observed_monotonic: float | None = None,
    ) -> dict[str, Any]:
        """Return a display copy with recent progress retained during STARTING probes."""
        now = time.monotonic() if observed_monotonic is None else observed_monotonic
        observed_at = str(report.get("observed_at", "unknown"))
        components: list[dict[str, Any]] = []
        for original in report["components"]:
            component = dict(original)
            component_id = component.get("id")
            if component_id not in self._COMPONENT_IDS:
                components.append(component)
                continue

            state = component.get("state")
            if component_id in {"snapshot", "bitcoin"}:
                cached = self._last_good.get(component_id)
                if ((component_id == "snapshot" and not component.get("observation_unavailable") and state != "READY")
                        or (cached is not None and cached[2].get("observation_identity") != component.get("observation_identity"))):
                    self._last_good.pop(component_id, None)
            if state in {"SYNCING", "READY"} and self._has_progress(component):
                self._last_good[component_id] = (now, observed_at, dict(component))
            elif state in {"WAITING", "BLOCKED", "FAILED"}:
                self._last_good.pop(component_id, None)
            elif state == "STARTING" and not self._has_progress(component):
                cached = self._last_good.get(component_id)
                if cached is not None:
                    cached_at, cached_observed_at, cached_component = cached
                    if now - cached_at <= self.max_stale_age_secs:
                        for key in ("current", "total", "progress_percent", "unit"):
                            if cached_component.get(key) is not None:
                                component[key] = cached_component[key]
                        if component_id in {"balance_history", "usdb_indexer"} and "sync_target_source" in cached_component:
                            component["sync_target_source"] = cached_component["sync_target_source"]
                        if component_id == "balance_history" and cached_component.get("genesis_milestone", {}).get("state") == "available":
                            component["genesis_milestone"] = {**cached_component["genesis_milestone"], "state": "last observed available; RPC unavailable"}
                            # Container startup observations omit the native range; keep its
                            # context with the cached milestone without replacing fresh fields.
                            for key in ("sync_start_height", "stable_lag_blocks", "sync_max_height"):
                                if key in cached_component:
                                    component.setdefault(key, cached_component[key])
                        component["detail"] = (
                            f"STALE from {cached_observed_at}: {cached_component['detail']}; "
                            f"latest probe: {component['detail']}"
                        )
                        if component_id in {"snapshot", "bitcoin"} and component.get("observation_unavailable"):
                            component.update(display_state="STALE", last_observed_at=cached_observed_at,
                                             stale_age_secs=int(max(0, now - cached_at)),
                                             last_observed_state=cached_component["state"],
                                             latest_probe_detail=original["detail"], detail=cached_component["detail"])
                            background = cached_component.get("background_validation")
                            if isinstance(background, dict) and background.get("available"):
                                # Foreground and background must describe the same last-good probe.
                                component["background_validation"] = {**background, "available": False,
                                    "stale": True, "observed_at": cached_observed_at}
                    else:
                        self._last_good.pop(component_id, None)
            components.append(component)

        merged = dict(report)
        merged["components"] = components
        return self._timing.apply(merged, now)


class NodeProgressMonitor:
    """Render read-only node progress without participating in startup decisions."""

    def __init__(
        self,
        layout: ReleaseLayout,
        *,
        enabled: bool,
        refresh_secs: float = DEFAULT_PROGRESS_REFRESH_SECS,
        output: Any | None = None,
    ) -> None:
        self.layout = layout
        self.refresh_secs = refresh_secs
        self.output = sys.stderr if output is None else output
        self._display = TerminalProgressDisplay(self.output, enabled=enabled)
        self.enabled = self._display.live
        self._phase = "startup"
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._refresh = threading.Event()
        self._thread: threading.Thread | None = None
        self._latest: dict[str, Any] | None = None
        self._history = NodeProgressHistory()

    def __enter__(self) -> NodeProgressMonitor:
        if self.enabled:
            self._display.start()
            try:
                self._thread = threading.Thread(
                    target=self._run,
                    name="usdb-node-progress",
                    daemon=False,
                )
                self._thread.start()
            except Exception:
                self._display.close()
                raise
        return self

    def __exit__(self, _type: Any, _value: Any, _traceback: Any) -> None:
        self.stop()

    def set_phase(self, phase: str) -> None:
        with self._lock:
            self._phase = phase
        self._refresh.set()

    def _render(self, report: dict[str, Any]) -> None:
        with self._lock:
            phase = self._phase
        width = shutil.get_terminal_size(fallback=(120, 24)).columns
        self._display.render(render_node_progress(report, phase=phase, width=width,
                                                 unicode=_progress_unicode_supported(self.output)))

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                report = self._history.apply(collect_node_progress(self.layout))
                self._latest = report
                self._render(report)
            except Exception as error:  # Display failures must never change node control flow.
                self.output.write(f"[usdb-node] progress observation failed: {error}\n")
                self.output.flush()
            self._refresh.wait(self.refresh_secs)
            self._refresh.clear()

    def stop(self) -> None:
        if not self.enabled or self._thread is None:
            return
        self._stop.set()
        self._refresh.set()
        # A native Bitcoin helper can now run for 22s before the remaining
        # components are sampled. Allow one normal collection window to drain.
        self._thread.join(timeout=25)
        if self._thread.is_alive():
            self.output.write("[usdb-node] progress observer did not stop within 25 seconds\n")
        elif self._latest is not None:
            self._render(self._latest)
        self._display.close()
        self.output.write("\n")
        self.output.flush()
        self._thread = None


def print_progress_status(
    layout: ReleaseLayout,
    *,
    json_output: bool,
    watch: bool,
    refresh_secs: float,
    details: bool = False,
) -> int:
    if refresh_secs <= 0:
        raise ValueError("progress refresh interval must be positive")
    if json_output and watch:
        raise ValueError("--progress-json and --watch cannot be combined")
    if not watch:
        report = _bounded_status(layout, progress_only=True) if json_output else collect_node_progress(layout)
        if json_output:
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            print(render_node_progress(report, width=shutil.get_terminal_size().columns, details=details,
                                       unicode=_progress_unicode_supported(sys.stdout)))
        return 0 if report["overall_state"] == "READY" else 1

    output = sys.stderr
    display = TerminalProgressDisplay(output)
    history = NodeProgressHistory()
    display.start()
    try:
        while True:
            report = history.apply(collect_node_progress(layout))
            rendered = render_node_progress(
                report,
                phase="observe",
                width=shutil.get_terminal_size(fallback=(120, 24)).columns,
                details=details,
                unicode=_progress_unicode_supported(output),
            )
            if display.live:
                display.render(rendered)
            else:
                output.write(f"\n[{report['observed_at']}]\n")
                output.write(rendered + "\n")
                output.flush()
            time.sleep(refresh_secs)
    except KeyboardInterrupt:
        output.write("\n")
        output.flush()
        return 0
    finally:
        display.close()


STATUS_RECOVERY: dict[str, dict[str, Any]] = {
    "AWAITING_PEERS": {
        "next_actions": ["usdb-node peers status", "usdb-node peers add ENODE"],
        "up_mode": "manual",
        "up_summary": "Data services are running; network membership still needs a seed or peer connection.",
        "guidance": ["Keep the full node running and configure a reachable same-network seed. "
                     "Only the network founder uses mining enable --first-node."],
    },
    "UNCONFIGURED": {
        "up_mode": "manual",
        "up_summary": "up cannot invent operator-owned node configuration",
        "next_actions": ["usdb-node setup"],
        "guidance": [
            "Run interactive setup to choose the data root, node role and network exposure.",
            "No existing node.env will be created or overwritten by up.",
        ],
    },
    "ACTIVATION_REQUIRED": {
        "up_mode": "explicit",
        "up_summary": "release activation requires explicit operator approval",
        "next_actions": [
            "usdb-node up --activate-release",
            "usdb-node activate-release",
        ],
        "guidance": [
            "Review the installed release ID and image digests before activation.",
            "Activation is allowed only when the runtime compatibility contract still matches.",
        ],
    },
    "SNAPSHOT_INCOMPLETE": {
        "up_mode": "automatic",
        "up_summary": "up can continue the approved snapshot installation",
        "next_actions": ["usdb-node up", "usdb-node snapshot install"],
        "guidance": [
            "Keep the .installing, .part and .ranges.json files; they contain resumable state.",
            "The immutable final directory will be published only after full verification.",
        ],
    },
    "READY_TO_START": {
        "up_mode": "automatic",
        "up_summary": "up can enter the readiness-ordered startup path",
        "next_actions": ["usdb-node up"],
        "guidance": [
            "Configuration and local data contracts passed; services may be started safely.",
        ],
    },
    "PREPARATION_REQUIRED": {
        "up_mode": "automatic",
        "up_summary": "up can pull the identity inspection image and validate the identity before startup",
        "next_actions": ["usdb-node up"],
        "guidance": [
            "The P2P identity is not verified yet; image preparation is expected after an upgrade.",
            "No services will start if the subsequent identity check fails.",
        ],
    },
    "STARTING": {
        "up_mode": "automatic",
        "up_summary": "up can reconcile containers and continue readiness waits",
        "next_actions": ["usdb-node up", "usdb-node logs"],
        "guidance": [
            "If another usdb-node operation is still active, up will refuse to run concurrently.",
            "Use logs when synchronization or readiness is making no visible progress.",
        ],
    },
    "READY": {
        "up_mode": "noop",
        "up_summary": "the node is already ready",
        "next_actions": [],
        "guidance": [],
    },
    "DEGRADED": {
        "up_mode": "manual",
        "up_summary": "usdb-node will not initiate recovery for unhealthy services",
        "next_actions": ["usdb-node logs", "usdb-node doctor"],
        "guidance": [
            "Inspect service logs before restarting; the Docker restart policy may already be retrying a failed container.",
            "Run doctor to recheck release identity, configuration, data contracts and safe bindings.",
            "Preserve node.env and persistent data until the failing service is understood.",
        ],
    },
    "BLOCKED": {
        "up_mode": "manual",
        "up_summary": "automatic changes are disabled because local state could not be trusted",
        "next_actions": ["usdb-node doctor"],
        "guidance": [
            "Read the first INVALID or UNAVAILABLE check above and run doctor for full diagnostics.",
            "Do not overwrite node.env, delete artifacts or reuse another data directory as a shortcut.",
            "Preserve the failing files and logs for operator review before any recovery action.",
        ],
    },
}


def _finish_node_status(
    report: dict[str, Any],
    overall_state: str,
    *,
    additional_guidance: tuple[str, ...] = (),
) -> dict[str, Any]:
    recovery = STATUS_RECOVERY[overall_state]
    report["overall_state"] = overall_state
    report["next_actions"] = list(recovery["next_actions"])
    report["up"] = {
        "mode": recovery["up_mode"],
        "summary": recovery["up_summary"],
    }
    report["operator_guidance"] = [*recovery["guidance"], *additional_guidance]
    completed = _startup_completed_outcome(report)
    if completed == "awaiting_seed":
        report["up"] = {"mode": "manual", "summary": "Startup completed; add a seed to join the network."}
    elif completed == "awaiting_peers":
        report["up"] = {"mode": "observe", "summary": "Services are running; the chain will continue connecting and synchronizing."}
        report["next_actions"] = ["usdb-node peers status", "usdb-node status --watch"]
        report["operator_guidance"] = ["Observe peer connections and chain height; no repeated up or service restart is needed.",
                                       *additional_guidance]
    registry = report["checks"].get("script_registry")
    if isinstance(registry, dict):
        report["auxiliary_state"] = (
            "READY" if registry.get("state") in {"ok", "skipped"} else "PARTIAL"
        )
        action = registry.get("action")
        if overall_state == "READY" and isinstance(action, str) and action:
            report["next_actions"].append(action)
    else:
        report["auxiliary_state"] = "UNKNOWN"
    from node_controller_status import apply_controller_guidance
    apply_controller_guidance(report)
    return report


def _mining_status(layout: ReleaseLayout, *, native_sample=None) -> dict[str, Any]:
    """Keep mining observations separate from lifecycle and resource gates."""
    import usdb_mining
    return usdb_mining.observe(layout, native_sample=native_sample, status_only=True)


def collect_node_status(layout: ReleaseLayout, *, include_progress=False) -> dict[str, Any]:
    """Keep durable incidents visible even when ordinary lifecycle probes stop early."""
    results = {} if include_progress else None
    report = _collect_node_status(layout, results=results)
    node_observation.attach(report, layout, sys.modules[__name__])
    if (report["checks"].get("runtime", {}).get("restart")
            and report["observations"]["incidents"]["status"] != "available"):
        _finish_node_status(report, "BLOCKED", additional_guidance=(
            "Cannot verify durable incident records. Inspect node storage before restart.",))
    if report["observations"]["incidents"]["events"]:
        resources = report["checks"].get("resources", {})
        if resources.pop("recovery", None):
            resources["summary"] = "Review the durable incident before resource recovery."
        _finish_node_status(report, "BLOCKED", additional_guidance=(
            "A durable deep BTC reorg incident requires operator review; preserve the recovery record.",))
    if (include_progress and report["overall_state"] in {"READY", "AWAITING_PEERS", "DEGRADED", "STARTING"}
            and report["checks"].get("snapshot", {}).get("state") == "native"
            and "services" in report["checks"].get("runtime", {})):
        # Keep raw helper output in this process. Export the monitor allowlist only.
        from assumeutxo_node import collect_native_progress
        import control_plane_monitor
        progress = collect_native_progress(layout, controller_state="observed", lifecycle=report, results=results)
        progress["network"] = report["network"]
        node_observation.attach(progress, layout, sys.modules[__name__], read_incidents=False)
        progress["observations"]["incidents"] = report["observations"]["incidents"]
        report["progress"] = control_plane_monitor.project(progress, int(time.time() * 1000))
    return report


def _collect_node_status(layout: ReleaseLayout, *, results=None) -> dict[str, Any]:
    checks: dict[str, dict[str, Any]] = {
        "release": {
            "state": "ok",
            "summary": f"immutable node kit {layout.release_id} is valid",
        }
    }
    report: dict[str, Any] = {
        "schema_version": NODE_STATUS_SCHEMA_VERSION,
        "release_id": layout.release_id,
        "network_bundle_id": layout.bundle_id,
        "network": _status_network_identity(layout),
        "node_role": "unconfigured",
        "overall_state": "BLOCKED",
        "checks": checks,
        "next_actions": [],
        "up": {},
        "operator_guidance": [],
    }
    if not layout.node_env.is_file():
        checks["configuration"] = {
            "state": "missing",
            "summary": f"node configuration is missing: {layout.node_env}",
        }
        return _finish_node_status(report, "UNCONFIGURED")

    try:
        env = read_env(layout.node_env)
    except (OSError, ValueError) as error:
        checks["configuration"] = {"state": "invalid", "summary": str(error)}
        return _finish_node_status(
            report,
            "BLOCKED",
            additional_guidance=(
                "Inspect node.env syntax and permissions; do not rerun setup over the existing file.",
            ),
        )

    report["node_role"] = env.get("USDB_NODE_ROLE", "unknown")
    checks["configuration"] = {
        "state": "ok",
        "summary": "private node configuration is present and parseable",
        "firewall_mode": env.get("USDB_FIREWALL_MODE", "managed"),
    }
    from node_controller_status import inspect_controller
    checks["controller"] = inspect_controller(layout, node=sys.modules[__name__])
    mismatched_images = [key for key, expected in layout.images.items() if env.get(key) != expected]
    activation_required = bool(mismatched_images)
    checks["activation"] = {
        "state": "required" if activation_required else "active",
        "summary": (
            f"release activation is required for: {', '.join(mismatched_images)}"
            if activation_required
            else "private configuration uses this release's image digests"
        ),
    }

    import node_identity
    identity_pending = None
    try:
        _validate_node_config(
            layout,
            require_runtime=False,
            require_bitcoin_runtime=True,
        )
        try:
            node_identity.require_ready(layout, sys.modules[__name__])
        except node_identity.InspectionPending as error:
            identity_pending = str(error)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        checks["data"] = {"state": "invalid", "summary": str(error)}
        return _finish_node_status(
            report,
            "BLOCKED",
            additional_guidance=(
                "A data path, credential or dataset identity check failed; do not move "
                "or adopt data automatically.",
            ),
        )
    checks["data"] = {
        "state": "pending" if identity_pending else "ok",
        "summary": identity_pending or "local paths, credentials and dataset contracts are valid",
    }

    snapshot = _snapshot_lifecycle_status(layout, env)
    checks["snapshot"] = snapshot
    if snapshot["state"] == "invalid":
        return _finish_node_status(
            report,
            "BLOCKED",
            additional_guidance=(
                "The selected snapshot is not a valid resumable staging state; compare it "
                "with the release-approved record.",
            ),
        )
    checks["script_registry"] = _script_registry_doctor_status(layout, env)

    if activation_required:
        return _finish_node_status(report, "ACTIVATION_REQUIRED")
    if snapshot["state"] == "incomplete":
        return _finish_node_status(report, "SNAPSHOT_INCOMPLETE")

    resource_pending = False
    resource_state: dict[str, Any] = {}
    if resource_mode(env) == "auto":
        try:
            import node_resource_lifecycle as lifecycle
            memory = effective_memory_bytes()
            recovery = None
            if not identity_pending:
                recovery, _ = lifecycle.inspect_recovery(layout, sys.modules[__name__], env, memory)
            if recovery:
                state = "unavailable" if recovery["reason"] == "RESOURCE_INVENTORY_UNAVAILABLE" else "invalid"
                checks["resources"] = dict(state=state, recovery=recovery,
                                           summary=lifecycle.recovery_summary(recovery, include_guidance=False))
                return _finish_node_status(report, "BLOCKED")
            validate_resource_environment(env, memory)
            resource_state = _read_resource_state(layout)
            resource_pending = bool(resource_state.get("pending") or resource_state.get("recover_services"))
            checks["resources"] = {"state": "transitioning" if resource_pending else env["USDB_RESOURCE_PHASE"],
                                   "summary": f"automatic resource phase={env['USDB_RESOURCE_PHASE']}"}
            recorded = int(env["USDB_RESOURCE_HOST_MEMORY_BYTES"])
            if recorded != memory:
                checks["resources"].update(recorded_bytes=recorded, current_bytes=memory)
        except (OSError, ValueError) as error:
            checks["resources"] = {"state": "invalid", "summary": str(error)}
            return _finish_node_status(report, "BLOCKED")
    native_results = (results if results is not None else {}) if env.get("SNAPSHOT_MODE") == "assumeutxo" else None
    try:
        runtime = _runtime_lifecycle_status(layout, native_results=native_results)
    except (OSError, ValueError) as error:
        checks["runtime"] = {"state": "unavailable", "summary": str(error)}
        return _finish_node_status(
            report,
            "BLOCKED",
            additional_guidance=(
                "Verify that Docker is running and that the current operator can access its daemon.",
            ),
        )
    checks["runtime"] = runtime
    if runtime.get("restart_blocked") or (runtime.get("restart") and identity_pending):
        return _finish_node_status(report, "BLOCKED", additional_guidance=(
            identity_pending or runtime["summary"], "Preserve the exit evidence and review logs before manual recovery."))
    import usdb_peers
    if usdb_peers.pending(layout):
        operation = usdb_peers.read_state(layout)
        checks["peers"] = {"state": operation["phase"],
                           "summary": operation.get("error", "Applying persistent seed configuration")}
        return _finish_node_status(report, "BLOCKED" if operation.get("error") else "STARTING")
    sample = (native_results["btc-node"], native_results["balance-history"]) if native_results else None
    mining = _mining_status(layout, native_sample=sample) if runtime["state"] == "ready" else None
    if mining is not None:
        checks["mining"] = {**mining, "summary": mining.get("detail", "Runtime mining configuration observed")}
        if mining.get("drift") or mining.get("state") == "SWITCHING":
            return _finish_node_status(report, "STARTING")
        if mining.get("state") in {"BLOCKED", "FAILED"} or mining.get("observation_unavailable"):
            return _finish_node_status(report, "BLOCKED")
    runtime_state = runtime["state"]
    if identity_pending and runtime_state in {"stopped", "starting", "ready"}:
        return _finish_node_status(report, "PREPARATION_REQUIRED")
    if resource_pending and not resource_state.get("pending") and runtime_state == "degraded":
        unexpected_failures = [name for name, service in runtime.get("services", {}).items()
                               if name in CORE_RUNTIME_SERVICES
                               and service.get("state") in {"dead", "exited", "removing", "restarting"}
                               and name not in resource_state["recover_services"]]
        if unexpected_failures:
            resource_pending = False
    if resource_pending and runtime_state in {"stopped", "starting", "degraded", "ready"}:
        return _finish_node_status(report, "STARTING")
    if runtime_state == "stopped":
        return _finish_node_status(report, "READY_TO_START")
    elif runtime_state == "starting":
        return _finish_node_status(report, "STARTING")
    elif runtime_state == "ready":
        if resource_mode(env) == "auto":
            try:
                observed = _resource_containers(layout)
                if (not chain_resources_ready(env)
                        or not _resource_container_matches(observed.get("btc-node"), env, "btc-node")
                        or not _resource_container_matches(observed.get("balance-history"), env, "balance-history")):
                    return _finish_node_status(report, "STARTING")
                _check_running_resource_budget(env, observed)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                checks["resources"] = {"state": "unavailable", "summary": str(error)}
                return _finish_node_status(report, "BLOCKED")
        if mining is not None and isinstance(mining.get("chain"), dict):
            chain = mining["chain"]
            try:
                state, reason, detail = usdb_peers.membership(layout, env, syncing=chain["syncing"],
                    peer_count=chain["peers"], node_id=chain["node_id"])
                checks["network_membership"] = {"state": state, "reason": reason, "summary": detail}
                if state != "READY":
                    return _finish_node_status(report, "AWAITING_PEERS")
            except (OSError, ValueError) as error:
                checks["network_membership"] = {"state": "unknown", "summary": str(error)}
                return _finish_node_status(report, "AWAITING_PEERS")
        return _finish_node_status(report, "READY")
    elif runtime_state == "degraded":
        return _finish_node_status(report, "DEGRADED")
    elif runtime_state == "unavailable":
        return _finish_node_status(
            report,
            "BLOCKED",
            additional_guidance=(
                "Docker Compose state could not be read; verify the daemon, Compose plugin "
                "and operator permissions.",
            ),
        )
    return _finish_node_status(
        report,
        "BLOCKED",
        additional_guidance=(
            "Docker Compose state could not be classified; retain its raw service state for review.",
        ),
    )


def _print_node_status_report(report: dict[str, Any]) -> None:
    print(f"USDB node lifecycle status: {report['release_id']}")
    for line in _network_status_lines(report):
        print(line)
    incidents = report.get("observations", {}).get("incidents", {})
    if incidents.get("status") == "unavailable":
        print("Incidents: UNKNOWN (durable incident records could not be observed)")
    for event in incidents.get("events", []):
        print(f"Incident: {event['code']} | critical | manual intervention | id={event['event_id'] or 'unknown'}")
    labels = {
        "release": "Release kit",
        "configuration": "Node config",
        "activation": "Activation",
        "controller": "Controller",
        "data": "Local data",
        "snapshot": "Snapshot",
        "script_registry": "Script registry",
        "resources": "Resources",
        "runtime": "Runtime",
        "mining": "Mining",
        "network_membership": "Network peers",
    }
    for key, label in labels.items():
        check = report["checks"].get(key)
        if check is not None:
            print(f"{label:<14} {check.get('display_state', check['state']).upper():<12} {check['summary']}")
            if key == "runtime" and isinstance(check.get("bitcoin_progress"), dict):
                print(
                    f"{'Bitcoin sync':<14} {'WAITING':<12} "
                    f"{_bitcoin_progress_summary(check['bitcoin_progress'])}"
                )
    print(f"Overall        {report['overall_state']}")
    print(f"Up             {report['up']['mode'].upper():<12} {report['up']['summary']}")
    if report["next_actions"]:
        print("Next actions:")
        for index, action in enumerate(report["next_actions"], start=1):
            print(f"  {index}. {action}")
    if report["operator_guidance"]:
        print("Operator guidance:")
        for item in report["operator_guidance"]:
            print(f"  - {item}")


def _bounded_status(layout, *, progress_only=False):
    """Budget only read-only JSON commands. Never accept an external observation for a gate."""
    start, observed = time.monotonic(), int(time.time() * 1000)
    budget_ms = int(os.environ.get("USDB_STATUS_BUDGET_MS", "25000"))
    if not 1 <= budget_ms <= 25000:
        raise ValueError("USDB_STATUS_BUDGET_MS must be between 1 and 25000")
    deadline = start + budget_ms / 1000
    with capture_probes(deadline=deadline) as probes:
        report = (collect_node_progress(layout) if progress_only else
                  collect_node_status(layout, include_progress=os.environ.get("USDB_STATUS_INLINE_PROGRESS") == "1"))
    end = time.monotonic()
    exhausted = end >= deadline - SERIALIZE_RESERVE_SECS
    report["collection"] = dict(started_at_ms=observed, duration_ms=round((end - start) * 1000),
                                budget_ms=budget_ms, outcome="timeout" if exhausted else "completed")
    report["probes"] = probes
    if "progress" in report:
        report["progress"].update(observed_at_ms=observed, probes=probes)
    if exhausted and report["overall_state"] == "READY":
        if progress_only:
            report["overall_state"] = "UNAVAILABLE"
        else:
            _finish_node_status(report, "DEGRADED", additional_guidance=(
                "The status sample exceeded its time budget. Retry before taking corrective action.",))
    return report


def print_status(layout: ReleaseLayout, *, json_output: bool = False) -> int:
    report = _bounded_status(layout) if json_output else collect_node_status(layout)
    if json_output:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        _print_node_status_report(report)
    return 0 if report["overall_state"] == "READY" else 1


def _up_action(report: dict[str, Any], allow_activation: bool) -> str | None:
    state = report["overall_state"]
    if state == "ACTIVATION_REQUIRED" and allow_activation:
        return "activate-release"
    if state == "SNAPSHOT_INCOMPLETE":
        return "snapshot-install"
    if state in {"READY_TO_START", "STARTING", "PREPARATION_REQUIRED"}:
        return "up"
    return None


def _startup_completed_outcome(report: dict[str, Any]) -> str | None:
    """Service startup can succeed before network membership is configured or ready."""
    if report["overall_state"] == "READY":
        return "ready"
    checks = report.get("checks", {})
    if report["overall_state"] == "AWAITING_PEERS" and checks.get("runtime", {}).get("state") == "ready":
        reason = checks.get("network_membership", {}).get("reason")
        if reason == "SEED_REQUIRED":
            return "awaiting_seed"
        if reason in {"WAITING_FOR_PEERS", "SYNCING"}:
            return "awaiting_peers"
    return None


def up_node(
    layout: ReleaseLayout,
    *,
    dry_run: bool,
    allow_activation: bool,
    sync_timeout_secs: int,
    pull: bool,
    json_output: bool,
    enable_progress: bool = False,
) -> tuple[dict[str, Any], int]:
    import usdb_mining
    import usdb_peers
    if not dry_run and usdb_peers.pending(layout) and not usdb_mining.pending(layout):
        with node_operation_lock(layout, "peers"):
            code = usdb_peers.run_operation(layout)
        if code:
            return {"schema_version": NODE_UP_SCHEMA_VERSION, "release_id": layout.release_id,
                    "network_bundle_id": layout.bundle_id, "initial_state": "STARTING",
                    "outcome": "peers_pending_or_blocked", "completed_actions": ["peers"],
                    "status": collect_node_status(layout)}, code
    if not dry_run and usdb_mining.pending(layout):
        with node_operation_lock(layout, "mining"):
            code = usdb_mining.run_operation(layout)
        report = collect_node_status(layout)
        return {"schema_version": NODE_UP_SCHEMA_VERSION, "release_id": layout.release_id,
                "network_bundle_id": layout.bundle_id, "initial_state": "STARTING",
                "outcome": "ready" if code == 0 else "mining_pending_or_failed",
                "completed_actions": ["mining"], "status": report}, code
    if not dry_run:
        from node_resource_lifecycle import prepare_for_up
        prepare_for_up(layout, sys.modules[__name__])
    initial = collect_node_status(layout)
    action = _up_action(initial, allow_activation)
    result: dict[str, Any] = {
        "schema_version": NODE_UP_SCHEMA_VERSION,
        "release_id": layout.release_id,
        "network_bundle_id": layout.bundle_id,
        "initial_state": initial["overall_state"],
        "completed_actions": [],
        "status": initial,
    }
    if dry_run:
        result["outcome"] = "dry_run"
        result["planned_actions"] = [action] if action is not None else []
        return result, 0
    if completed_outcome := _startup_completed_outcome(initial):
        with node_operation_lock(layout, "up"):
            node_restart.adopt_controller(layout, sys.modules[__name__])
            _start_optional_ord(layout, output_to_stderr=json_output)
            services = initial.get("checks", {}).get("runtime", {}).get("services")
            node_restart.remember(layout, sys.modules[__name__], services)
        result["outcome"] = completed_outcome
        return result, 0
    if action is None:
        result["outcome"] = "manual_action_required"
        return result, 1

    completed: list[str] = []
    output_context = redirect_stdout(sys.stderr) if json_output else nullcontext()
    progress_monitor = NodeProgressMonitor(
        layout,
        enabled=enable_progress and not json_output,
    )
    with progress_monitor, node_operation_lock(layout, "up"):
        report = collect_node_status(layout)
        with output_context:
            for _transition in range(MAX_UP_TRANSITIONS):
                if completed_outcome := _startup_completed_outcome(report):
                    services = report.get("checks", {}).get("runtime", {}).get("services")
                    node_restart.remember(layout, sys.modules[__name__], services)
                    result["outcome"] = completed_outcome
                    result["completed_actions"] = completed
                    result["status"] = report
                    return result, 0

                action = _up_action(report, allow_activation)
                if action is None:
                    result["outcome"] = "manual_action_required"
                    result["completed_actions"] = completed
                    result["status"] = report
                    return result, 1
                if action in completed:
                    result["outcome"] = "no_forward_progress"
                    result["completed_actions"] = completed
                    result["status"] = report
                    result["operator_guidance"] = [
                        "The same resumable action completed without changing lifecycle state.",
                        "Inspect status and logs before another attempt; automatic retry stopped.",
                    ]
                    return result, 1

                if action == "activate-release":
                    progress_monitor.set_phase("activate-release")
                    activate_release(layout)
                elif action == "snapshot-install":
                    progress_monitor.set_phase("snapshot-install")
                    install_snapshot_release(layout)
                elif action == "up":
                    if report.get("checks", {}).get("mining", {}).get("drift"):
                        code = usdb_mining.reconcile_config(layout)
                        if code:
                            result.update(outcome="mining_pending_or_failed", status=collect_node_status(layout))
                            return result, code
                        completed.append("mining")
                        report = collect_node_status(layout)
                        continue
                    startup_options: dict[str, Any] = {
                        "sync_timeout_secs": sync_timeout_secs,
                        "pull": pull,
                        "output_to_stderr": json_output,
                    }
                    if progress_monitor.enabled:
                        startup_options["progress_monitor"] = progress_monitor
                    node_restart.begin(layout, sys.modules[__name__], report.get("checks", {}).get("runtime", {}))
                    start_node(layout, **startup_options)
                else:
                    raise AssertionError(f"unsupported internal up action: {action}")
                completed.append(action)
                report = collect_node_status(layout)

    result["outcome"] = "transition_limit_reached"
    result["completed_actions"] = completed
    result["status"] = report
    result["operator_guidance"] = [
        "Up reached its bounded transition limit and stopped without forcing another action.",
        "Inspect status and logs before continuing manually.",
    ]
    return result, 1


def run_bootstrap_controller(
    layout: ReleaseLayout,
    *,
    sync_timeout_secs: int,
    pull: bool,
) -> int:
    """Run the non-interactive, non-activating up state machine for systemd."""
    import usdb_mining
    import usdb_peers
    from node_resource_lifecycle import run as manage_runtime_resources
    if usdb_mining.pending(layout):
        with node_operation_lock(layout, "mining"):
            code = usdb_mining.run_operation(layout)
        if code or usdb_peers.pending(layout):
            return code or 1
        return manage_runtime_resources(layout, sys.modules[__name__])
    if usdb_peers.pending(layout):
        with node_operation_lock(layout, "peers"):
            code = usdb_peers.run_operation(layout)
        if code or not usdb_peers.read_state(layout).get("resume_bootstrap"):
            return code or manage_runtime_resources(layout, sys.modules[__name__])
    result, return_code = up_node(
        layout,
        dry_run=False,
        allow_activation=False,
        sync_timeout_secs=sync_timeout_secs,
        pull=pull,
        json_output=False,
        enable_progress=False,
    )
    print_up_result(result, json_output=False)
    # An operator can enqueue seed edits while the long bootstrap owns the lock.
    if usdb_peers.pending(layout):
        return 1
    if return_code == 0:
        return manage_runtime_resources(layout, sys.modules[__name__])
    if result["outcome"] in {
        "manual_action_required",
        "no_forward_progress",
        "transition_limit_reached",
    }:
        return CONTROLLER_MANUAL_EXIT_CODE
    return return_code


def submit_up_to_controller(
    layout: ReleaseLayout,
    *,
    dry_run: bool,
    allow_activation: bool,
) -> tuple[dict[str, Any], int]:
    """Apply explicit activation when allowed, then submit safe up work to systemd."""
    if dry_run:
        return up_node(
            layout,
            dry_run=True,
            allow_activation=allow_activation,
            sync_timeout_secs=1,
            pull=True,
            json_output=False,
        )

    import usdb_mining
    import usdb_peers
    if usdb_peers.pending(layout):
        usdb_peers.request_bootstrap(layout)
    if usdb_mining.pending(layout) or usdb_peers.pending(layout):
        background = ensure_background_services(layout)
        unit = start_controller_unit(layout)
        return {"schema_version": NODE_UP_SCHEMA_VERSION, "release_id": layout.release_id,
                "network_bundle_id": layout.bundle_id, "initial_state": "STARTING",
                "outcome": "controller_started", "completed_actions": [],
                "controller_unit": unit, "background_services": background,
                "status": collect_node_status(layout)}, 0

    from node_resource_lifecycle import prepare_for_up
    prepare_for_up(layout, sys.modules[__name__])
    initial = collect_node_status(layout)
    result: dict[str, Any] = {
        "schema_version": NODE_UP_SCHEMA_VERSION,
        "release_id": layout.release_id,
        "network_bundle_id": layout.bundle_id,
        "initial_state": initial["overall_state"],
        "completed_actions": [],
        "status": initial,
    }
    report = initial
    if report["overall_state"] == "ACTIVATION_REQUIRED":
        if not allow_activation:
            result["outcome"] = "manual_action_required"
            return result, 1
        _require_controller_unit(layout)
        with node_operation_lock(layout, "activate-release"):
            report = collect_node_status(layout)
            if report["overall_state"] == "ACTIVATION_REQUIRED":
                activate_release(layout)
                result["completed_actions"].append("activate-release")
            report = collect_node_status(layout)

    completed_outcome = _startup_completed_outcome(report)
    if not completed_outcome and _up_action(report, False) is None:
        result["outcome"] = "manual_action_required"
        result["status"] = report
        return result, 1

    background = ensure_background_services(layout)
    result["background_services"] = background
    if completed_outcome:
        # Core readiness does not imply that the independent console/observer is
        # running. Compose up for the console is idempotent and has no dependencies.
        with node_operation_lock(layout, "up"):
            run_helper(layout, "run_testnet_runtime.sh", ["up-console"], output_to_stderr=True)
            _start_optional_ord(layout, output_to_stderr=True)
        result["outcome"] = completed_outcome
        configured = read_env(layout.node_env) if layout.node_env.is_file() else {}
        if runtime_policy(configured) and resource_mode(configured) == "auto":
            result["controller_unit"] = start_controller_unit(layout)
        result["status"] = collect_node_status(layout)
        return result, 0

    _require_controller_unit(layout)
    unit = start_controller_unit(layout)
    result["outcome"] = "controller_started"
    result["controller_unit"] = unit
    result["status"] = collect_node_status(layout)
    result["operator_guidance"] = [
        "Bootstrap continues under systemd if this terminal disconnects.",
        "Ctrl+C detaches only this progress view; use usdb-node status --watch to reattach.",
    ]
    return result, 0


def follow_submitted_controller(
    layout: ReleaseLayout,
    result: dict[str, Any],
    *,
    refresh_secs: float = DEFAULT_PROGRESS_REFRESH_SECS,
) -> tuple[dict[str, Any], int]:
    """Use the same persistent observer as status --watch; Ctrl+C only detaches."""
    code = print_progress_status(layout, json_output=False, watch=True, refresh_secs=refresh_secs)
    result["outcome"] = "controller_detached"
    result["status"] = collect_node_status(layout)
    result["operator_guidance"] = [
        "Closing this view does not stop node services or the bootstrap controller.",
        "Use usdb-node status --watch to reattach.",
    ]
    return result, code


def print_up_result(result: dict[str, Any], *, json_output: bool) -> None:
    if json_output:
        print(json.dumps(result, indent=2, sort_keys=True))
        return
    print(f"USDB node up outcome: {result['outcome']}")
    print(f"Initial state: {result['initial_state']}")
    if background := result.get("background_services"):
        print(f"Background services: {background['state']}; node monitor: {background['monitor']}")
        for action in background.get("actions", []):
            print(f"  {action}")
    completed = result.get("completed_actions", [])
    if completed:
        print(f"Completed actions: {', '.join(completed)}")
    planned = result.get("planned_actions", [])
    if planned:
        print(f"Planned actions: {', '.join(planned)}")
    _print_node_status_report(result["status"])
    for item in result.get("operator_guidance", []):
        print(f"  - {item}")


def _add_resource_cap_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--bootstrap-schedule", dest="USDB_BOOTSTRAP_SCHEDULE", choices=tuple(bootstrap.SCHEDULES),
                        help="auto (default, 32 GB) or experimental staged (24 GB net, native full node only)")
    parser.add_argument("--storage-profile", dest="USDB_STORAGE_PROFILE", choices=("auto", *STORAGE_PROFILES),
                        help="whole-node disk policy; auto resolves the data disk hint at configuration time")
    parser.add_argument("--memory-percent", dest="USDB_RESOURCE_MEMORY_PERCENT", choices=tuple(str(n) for n in range(80, 91)),
                        help="aggregate node share after external reservation; default 90, system reserve at least 4 GiB")
    parser.add_argument("--external-memory-budget", dest="USDB_EXTERNAL_MEMORY_BUDGET", default=None,
                        metavar="BYTES", help="reserve RAM for the other host services in every phase (default 0)")
    for flag, key in (("bh-memory-cap", "USDB_BH_MEMORY_CAP"),
                      ("bitcoin-ibd-memory-cap", "USDB_BTC_IBD_MEMORY_CAP"),
                      ("bitcoin-overlap-memory-cap", "USDB_BTC_OVERLAP_MEMORY_CAP"),
                      ("bitcoin-steady-memory-cap", "USDB_BTC_STEADY_MEMORY_CAP"),
                      ("ord-memory-cap", "USDB_ORD_MEMORY_CAP")):
        default = {"USDB_BTC_IBD_MEMORY_CAP": "32g balanced, 64g slow-disk",
                   "USDB_BTC_OVERLAP_MEMORY_CAP": "16g balanced, 32g slow-disk",
                   "USDB_BTC_STEADY_MEMORY_CAP": "16g native balanced, 8g legacy, 32g slow-disk",
                   "USDB_ORD_MEMORY_CAP": "32g for new adaptive policies; retain existing cap on recalculation"}.get(key, CAP_DEFAULTS[key])
        parser.add_argument(f"--{flag}", dest=key, default=None, metavar="BYTES",
                            help=f"automatic proportional allocation ceiling (default {default})")


def _resource_caps_from_args(args: argparse.Namespace) -> dict[str, str]:
    result = {key: getattr(args, key) for key in (*CAP_DEFAULTS, *POLICY_KEYS, "USDB_BOOTSTRAP_SCHEDULE") if getattr(args, key, None) is not None}
    if args.command == "configure" and args.resource_mode == "auto":
        result.setdefault("USDB_STORAGE_PROFILE", "auto")
    if getattr(args, "resource_mode", None) == "manual" and any(key in result for key in POLICY_KEYS):
        raise ValueError("--storage-profile and --memory-percent require automatic resource mode")
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__, epilog=(
        "Configuration: setup = interactive create/edit; configure = scripted first-time creation; "
        "config = read-only saved settings (redacted). Use COMMAND --help for options."))
    parser.add_argument("--kit-root", type=Path, default=KIT_ROOT, help=argparse.SUPPRESS)
    parser.add_argument(
        "--node-env",
        type=Path,
        help="override the bundle-scoped private node.env path",
    )
    parser.add_argument("--version", "-V", action="store_true", dest="show_version",
                        help="show installed tool release and configured image agreement, then exit")
    subparsers = parser.add_subparsers(dest="command")
    version = subparsers.add_parser(
        "version", help="Show installed release information without contacting services",
        description="Read installed package metadata and configured image selection. Works before setup and while services are stopped.",
    )
    version.add_argument("--json", action="store_true", help="print machine-readable version information")
    config = subparsers.add_parser("config", help="Show all saved node settings, grouped and redacted; no Docker/RPC required",
        description="Read node.env, bundled network.env, release default seeds and monitor policy without changing files or contacting services. "
                    "USDB chain settings are grouped separately, with saved seeds distinguished from release suggestions. "
                    "Secrets and unclassified values are hidden in both text and JSON. This does not prove running services adopted the configuration.")
    config.add_argument("--json", action="store_true", help="print the same redacted saved configuration as JSON")
    import usdb_mining
    usdb_mining.add_parser(subparsers)
    import usdb_peers
    usdb_peers.add_parser(subparsers)
    import usdb_sourcedao
    usdb_sourcedao.add_parser(subparsers)
    import node_uninstall
    node_uninstall.add_parser(subparsers)
    import node_identity
    node_identity.add_parser(subparsers)
    import node_upgrade
    node_upgrade.add_parser(subparsers)
    import node_upgrade_archives
    node_upgrade_archives.add_parser(subparsers)

    prepare_host_parser = subparsers.add_parser(
        "prepare-host",
        help="Check host prerequisites and offer explicit installation when needed",
    )
    prepare_host_parser.add_argument("--docker-user", help="Docker account (default: usdb for new installations, existing node operator for upgrades)")
    prepare_host_parser.add_argument(
        "--docker-mirror", choices=("auto", "official", "tuna"), default="auto",
        help="Docker CE source: auto retries official then falls back to Tsinghua; explicit sources disable fallback",
    )

    host = subparsers.add_parser("host", help="Check or install host prerequisites")
    host_actions = host.add_subparsers(dest="host_action", required=True)
    for action in ("check", "install"):
        host_action = host_actions.add_parser(action, help="Read-only prerequisite checks" if action == "check" else "Install supported host prerequisites")
        host_action.add_argument("--docker-user", help="Docker account (check uses the effective account, new installs use usdb)")
        if action == "install":
            host_action.add_argument(
                "--docker-mirror", choices=("auto", "official", "tuna"), default="auto",
                help="Docker CE source: auto retries official then falls back to Tsinghua; explicit sources disable fallback",
            )

    setup = subparsers.add_parser(
        "setup",
        help="Create or edit node configuration; install the controller on first setup only",
        description=("Create a new node, or edit current settings after usdb-node down. "
                     "First setup previews data-disk capacity and requires a qualifying directory; "
                     "compatible retained Bitcoin stores reduce the required free space. "
                     "Edits preserve identity, data, release images and controller units. "
                     "First setup sharing data with a stopped older network retires its supported controller/monitor autostart (sudo may be needed). "
                     "P2P flags apply to first setup; use peers configure for existing nodes. "
                     "To inspect settings without editing, use usdb-node config."),
    )
    setup.add_argument(
        "--no-controller",
        action="store_true",
        help="first setup only: skip installing the default systemd controller; edits preserve it",
    )
    setup.add_argument(
        "--bitcoin-profile",
        choices=(AUTO_BITCOIN_RESOURCE_PROFILE, *BITCOIN_RESOURCE_PROFILES),
        default=None,
        help=(
            "manual resource mode only: select a fixed Bitcoin memory profile"
        ),
    )
    setup.add_argument("--resource-mode", choices=("auto", "manual"), default=None,
                       help="resource mode: auto on first setup; retain current mode when editing")
    _add_resource_cap_arguments(setup)
    import usdb_p2p
    usdb_p2p.add_options(setup, setup=True)
    # Omitted options must not replace existing values during an edit.
    setup.set_defaults(p2p_ip_family=None, advertise_ipv4=None, advertise_ipv6=None,
                       advertise_port=None, advertise_discovery_port=None)

    configure = subparsers.add_parser("configure", help="Non-interactive first-time configuration for scripts; use setup for the wizard",
        description="Create private node configuration and Bitcoin RPC credentials from command-line options. "
                    "Refuses to overwrite an existing node and does not install the controller. "
                    "Shared data requires stopped old services; supported old autostart is retired (sudo may be needed). "
                    "Ordinary installs should use setup; view saved settings with config. "
                    "Mining is enabled later with mining enable after readiness checks.")
    configure.add_argument("--monitor", choices=("on", "off"), default="on", help="Enable local node monitoring (default: on)")
    configure.add_argument("--minting", choices=("on", "off"), default="off", help="Enable optional private Ord and early Bitcoin txindex")
    configure.add_argument("--data-root", type=Path, default=Path.home() / ".usdb", help="host directory for databases and snapshots (default: ~/.usdb); capacity is checked")
    configure.add_argument("--role", choices=("bootnode", "full"), default="full", help="initial node role: full for normal synchronization, bootnode for a network entry node (default: full)")
    configure.add_argument("--miner-address", default="", help="compatibility option; leave empty for full/bootnode, then use mining enable --address after startup")
    configure.add_argument("--miner-threads", type=int, default=1, help="saved CPU worker count (default: 1); does not enable mining")
    configure.add_argument("--bootnodes", default=None,
                           help="Comma-separated seed enodes; omitted uses release defaults, '' explicitly disables seeds")
    configure.add_argument("--nat", default="", help="advanced Geth NAT setting, e.g. extip:IPv4; normally use the advertise address options")
    usdb_p2p.add_options(configure, setup=True)
    configure.add_argument(
        "--bitcoin-rpc-user",
        help="advanced override; defaults to a bundle- and host-scoped username",
    )
    configure.add_argument("--bitcoin-p2p", choices=("private", "public"), default="private", help="Bitcoin inbound P2P exposure (default: private/loopback); public listens on all host interfaces")
    configure.add_argument(
        "--bitcoin-profile",
        choices=tuple(BITCOIN_RESOURCE_PROFILES),
        default=None,
        help="fixed Bitcoin memory profile for --resource-mode manual; auto mode manages it",
    )
    configure.add_argument("--resource-mode", choices=("auto", "manual"), default="auto", help="whole-node memory management (default: auto); manual retains explicit service budgets")
    _add_resource_cap_arguments(configure)
    resource_policy = subparsers.add_parser("set-resource-policy", help="Recalculate resource policy while all node containers are stopped")
    resource_policy.add_argument("--mode", choices=("auto", "manual"), required=True, help="auto computes capped service budgets; manual preserves operator-controlled limits")
    _add_resource_cap_arguments(resource_policy)
    resource_preview = subparsers.add_parser("resources", help="Preview proportional resource budgets and caps for every phase")
    resource_preview.add_argument("--bootstrap-schedule", choices=tuple(bootstrap.SCHEDULES),
                                  help="simulate a fresh native install only: auto (released) or staged (experimental)")
    resource_preview.add_argument("--host-memory-gb", type=int, help="simulate decimal GB before external reserves; requires --bootstrap-schedule")
    resource_preview.add_argument("--json", action="store_true", help="print resource budgets as JSON; these are ceilings, not live usage")
    minting_parser = subparsers.add_parser("set-minting", help="Enable or disable local Ord while stopped; retain index data")
    minting_parser.add_argument("--enabled", choices=("on", "off"), required=True, help="on enables Ord/txindex for local minting; off retains Ord data; requires a stopped node")
    minting_status = subparsers.add_parser("minting-status", help="Check optional txindex/Ord capabilities independently of node readiness")
    minting_status.add_argument("--json", action="store_true", help="print optional minting backend observations as JSON")
    query_mode = subparsers.add_parser("set-query-mode", help="Change history retention and private HTTP tracing while the node is stopped")
    query_mode.add_argument("--state-mode", choices=("full", "archive"), help="full permits pruning; archive retains future historical states (does not restore pruned data)")
    query_mode.add_argument("--tracing", choices=("on", "off"), help="enable or disable private HTTP tracing for Explorer queries")
    query_preview = subparsers.add_parser("query-mode", help="Show configured query policy; does not verify historical coverage")
    query_preview.add_argument("--json", action="store_true", help="print saved query policy as JSON")
    configure.add_argument(
        "--firewall-mode",
        choices=FIREWALL_MODES,
        default="external",
        help="external leaves host policy untouched; managed enables bundled UFW checks",
    )
    configure.add_argument(
        "--ssh-port",
        type=int,
        default=detect_ssh_server_port(),
        help="host SSH server port preserved by the managed firewall profile",
    )

    role = subparsers.add_parser("set-role", help="Update only the local full/bootnode/miner role")
    role.add_argument("--role", choices=("bootnode", "full", "miner"), required=True, help="target role; miner transitions require the managed mining enable/disable workflow")
    role.add_argument("--miner-address", default="", help="compatibility option; use mining enable --address for a checked miner transition")
    role.add_argument("--miner-threads", type=int, default=1, help="saved CPU worker count (default: 1); does not enable mining")

    firewall_mode = subparsers.add_parser(
        "set-firewall-mode",
        help="Select externally managed firewall policy or bundled UFW management",
    )
    firewall_mode.add_argument("--mode", choices=FIREWALL_MODES, required=True, help="external delegates firewall management; managed uses the bundled UFW policy")

    bitcoin_profile = subparsers.add_parser(
        "set-bitcoin-profile",
        help=(
            "Update Bitcoin memory tuning after stopping all node services; "
            "ibd-64g is temporary and explicit-only"
        ),
        description=(
            "Select the Bitcoin Core container memory and dbcache profile. "
            "All node containers must be stopped first; changing profiles preserves "
            "the existing Bitcoin data directory."
        ),
        epilog="""profiles:
  auto             Select a host-appropriate steady-state profile: performance-64g
                   with at least 56 GiB physical memory, otherwise balanced-32g.
                   Never selects the temporary ibd-64g profile.
  balanced-32g     Co-located baseline: 5 GiB memory, 6 GiB memory+swap,
                   3072 MiB dbcache.
  performance-64g  Steady-state 64 GiB host profile: 24 GiB memory,
                   26 GiB memory+swap, 12288 MiB dbcache. Requires 56 GiB.
  ibd-64g          Temporary initial Bitcoin IBD/txindex profile: 32 GiB memory,
                   34 GiB memory+swap, 20480 MiB dbcache. Requires 56 GiB;
                   switch to performance-64g after initial sync.

workflow:
  usdb-node down
  usdb-node set-bitcoin-profile --profile auto
  usdb-node up""",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    bitcoin_profile.add_argument(
        "--profile",
        choices=(AUTO_BITCOIN_RESOURCE_PROFILE, *BITCOIN_RESOURCE_PROFILES),
        required=True,
        help="profile to persist; use auto to restore host-appropriate steady-state tuning",
    )

    subparsers.add_parser(
        "activate-release",
        help="Update release-owned images after verifying source and target data/consensus compatibility",
    ).add_argument("--from-kit", type=Path, help="exact old kit when automatic source matching is unavailable")

    subparsers.add_parser(
        "doctor",
        help="Read-only host, release identity, config and selected firewall preflight",
        description="Show issues first, followed by grouped preflight checks and next steps. "
        "Stops at the first blocker and marks remaining checks as not checked. "
        "A passing preflight does not confirm live service readiness or synchronization.",
    )

    snapshot = subparsers.add_parser("snapshot", help="Install an immutable signed snapshot release")
    snapshot_actions = snapshot.add_subparsers(dest="snapshot_action", required=True)
    snapshot_install = snapshot_actions.add_parser(
        "install",
        help="Continue download, verify, atomically stage, and select one snapshot",
    )
    snapshot_install.add_argument(
        "--download-concurrency",
        type=int,
        default=DEFAULT_DOWNLOAD_CONCURRENCY,
        help="advanced HTTP Range worker override",
    )
    snapshot_install.add_argument(
        "--download-chunk-size-mib",
        type=int,
        default=DEFAULT_DOWNLOAD_CHUNK_SIZE_MIB,
        help="advanced HTTP Range chunk size override",
    )
    snapshot_gc = snapshot_actions.add_parser(
        "gc",
        help="List or explicitly delete unreferenced immutable snapshot artifacts",
    )
    snapshot_gc.add_argument(
        "--confirm",
        action="store_true",
        help="delete the listed candidates; without this flag the command is read-only",
    )
    snapshot_actions.add_parser(
        "install-registry",
        help="Start or retry the release-approved optional script-registry installer",
    )

    import control_plane_monitor
    control_plane_monitor.add_parser(subparsers)
    import node_monitor
    node_monitor.add_parser(subparsers)

    firewall = subparsers.add_parser("firewall", help="Check or apply the host UFW profile")
    firewall_actions = firewall.add_subparsers(dest="firewall_action", required=True)
    firewall_check = firewall_actions.add_parser("check", help="Read-only check of configured UFW rules")
    firewall_check.add_argument("--ssh-port", type=int, help="operator SSH port to check; defaults to the saved node setting")
    firewall_apply = firewall_actions.add_parser("apply", help="Apply bundled UFW rules while preserving operator SSH access")
    firewall_apply.add_argument("--ssh-port", type=int, help="operator SSH port to retain; defaults to the saved node setting")
    firewall_apply.add_argument("--confirm", action="store_true", help="confirm applying the selected UFW rules")

    up = subparsers.add_parser(
        "up",
        help="Idempotently bring a configured node to READY and attach progress",
        description=("Start or observe the node. Background mode checks managed controller and node monitor "
                     "services, repairs recognized older units and starts the observer even when the node "
                     "is READY. Custom units require review; disabled autostart remains disabled. "
                     "Foreground mode and dry runs do not install systemd services."),
    )
    up.add_argument(
        "--dry-run",
        action="store_true",
        help="report the allowed next transition without changing local state",
    )
    up.add_argument(
        "--json",
        action="store_true",
        help="emit one machine-readable up result on stdout",
    )
    up.add_argument(
        "--activate-release",
        action="store_true",
        help="explicitly allow same-contract release image activation",
    )
    up.add_argument(
        "--foreground",
        action="store_true",
        help="run bootstrap in this terminal instead of submitting the installed controller",
    )
    up.add_argument("--sync-timeout-secs", type=int, default=DEFAULT_SYNC_TIMEOUT_SECS, help=f"startup readiness wait timeout in seconds (default: {DEFAULT_SYNC_TIMEOUT_SECS})")
    up.add_argument("--skip-pull", action="store_true", help="skip explicit image preparation; required images should already be cached locally")
    up.add_argument("--no-watch", action="store_true",
                    help="return after submitting startup; interactive up otherwise watches until Ctrl+C")
    status = subparsers.add_parser(
        "status",
        help="Show node installation, activation, snapshot and runtime lifecycle state",
    )
    status_output = status.add_mutually_exclusive_group()
    status_output.add_argument("--json", action="store_true", help="emit lifecycle JSON")
    status_output.add_argument(
        "--progress-json",
        action="store_true",
        help="emit one machine-readable startup and service progress observation",
    )
    status_output.add_argument(
        "--watch",
        action="store_true",
        help="continuously render image preparation, snapshot and service progress",
    )
    status.add_argument(
        "--details",
        action="store_true",
        help="expand progress diagnostics and full network identity; use alone or with --watch",
    )
    status.add_argument(
        "--refresh-secs",
        type=float,
        default=DEFAULT_PROGRESS_REFRESH_SECS,
        help="dashboard refresh interval (default: 5 seconds)",
    )

    top = subparsers.add_parser("top", help="Show Docker and systemd processes without starting services",
        description="Inspect this node's processes independently of configuration, resource and RPC readiness checks. "
                    "Exit 0 means process observations completed, not that the node is ready; exit 1 means an observation is incomplete.")
    top_output = top.add_mutually_exclusive_group()
    top_output.add_argument("--watch", action="store_true", help="refresh until Ctrl+C; never start or repair services")
    top_output.add_argument("--json", action="store_true", help="emit one machine-readable process inventory")
    top.add_argument("--all", action="store_true", dest="include_all", help="also show inactive auxiliary jobs")
    top.add_argument("--refresh-secs", type=float, default=5, help="watch refresh interval (default: 5 seconds)")

    controller = subparsers.add_parser(
        "controller",
        help="Install and operate the systemd-supervised bootstrap controller",
    )
    controller_actions = controller.add_subparsers(dest="controller_action", required=True)
    controller_install = controller_actions.add_parser(
        "install",
        help="install and enable the bundle-scoped systemd controller",
    )
    controller_install.add_argument(
        "--launcher",
        type=Path,
        help="stable usdb-node launcher path; defaults to the launcher found in PATH",
    )
    controller_install.add_argument(
        "--sync-timeout-secs",
        type=int,
        default=DEFAULT_SYNC_TIMEOUT_SECS,
        help=f"startup readiness wait timeout saved in the controller (default: {DEFAULT_SYNC_TIMEOUT_SECS} seconds)",
    )
    controller_install.add_argument("--skip-pull", action="store_true", help="configure the controller to skip explicit image preparation")
    controller_actions.add_parser(
        "stop",
        help="stop bootstrap orchestration without stopping Docker services",
    )
    controller_actions.add_parser(
        "disable",
        help="stop the controller and disable controller and monitor autostart",
    )
    controller_actions.add_parser("status", help="show the systemd controller status")
    controller_logs = controller_actions.add_parser("logs", help="show controller journal logs")
    controller_logs.add_argument("--follow", action="store_true", help="stream new controller journal entries until Ctrl+C")
    controller_run = controller_actions.add_parser(
        "run",
        help=argparse.SUPPRESS,
    )
    controller_run.add_argument(
        "--sync-timeout-secs",
        type=int,
        default=DEFAULT_SYNC_TIMEOUT_SECS,
        help=f"startup readiness wait timeout in seconds (default: {DEFAULT_SYNC_TIMEOUT_SECS})",
    )
    controller_run.add_argument("--skip-pull", action="store_true", help="skip explicit image preparation")

    logs = subparsers.add_parser("logs", help="Follow Bitcoin or runtime service logs")
    logs.add_argument("--bitcoin", action="store_true", help="follow the Bitcoin project (btc-node / btc-snapshot-bootstrap) instead of USDB services")
    logs.add_argument("service", nargs="*", help="optional Compose service names; omit to follow all services in the selected project")

    down = subparsers.add_parser(
        "down",
        help="Stop the bootstrap controller and all node services without deleting data",
    )
    down.add_argument(
        "--keep-bitcoin",
        action="store_true",
        help="stop USDB runtime but leave Bitcoin Core running",
    )
    return parser


def _operation_name(args: argparse.Namespace) -> str | None:
    if args.command == "up":
        return None
    if args.command == "controller":
        return "controller-install" if args.controller_action == "install" else None
    if args.command == "firewall" and args.firewall_action != "apply":
        return None
    if args.command in {
        "setup",
        "configure",
        "set-role",
        "set-firewall-mode",
        "set-bitcoin-profile",
        "set-resource-policy",
        "set-query-mode",
        "set-minting",
        "activate-release",
        "snapshot",
        "firewall",
    }:
        return args.command
    return None


def _execute_command(layout: ReleaseLayout, args: argparse.Namespace) -> int:
    import node_network_switch
    if args.command == "identity":
        node_network_switch.require_selected_network(layout)
        import node_identity
        return node_identity.dispatch(args, layout, sys.modules[__name__])
    if args.command in {"setup", "configure", "up"} or (
            args.command == "controller" and args.controller_action in {"run", "install"}) or (
            args.command == "monitor" and args.monitor_action == "run") or (
            args.command == "console" and args.console_action == "monitor"):
        node_network_switch.require_selected_network(layout)
    if args.command in {"upgrade-status", "upgrade-cleanup"}:
        import node_upgrade_archives
        return node_upgrade_archives.dispatch(args, layout, sys.modules[__name__])
    if args.command in {"upgrade-plan", "upgrade-release"}:
        import node_upgrade
        return node_upgrade.dispatch(args, layout, sys.modules[__name__])
    read_only_actions = {"monitor": {"status", "report"}, "sourcedao": {"status", "check"},
                         "peers": {"status", "check", "list", "enode", "network"}, "mining": {"status", "check"}}
    if args.command == "uninstall" or (args.command in read_only_actions and
            getattr(args, args.command + "_action", None) not in read_only_actions[args.command]):
        import node_upgrade
        # These modules also have their own locks; do not let them mutate isolated state.
        node_upgrade.ensure_no_pending(layout)
    if args.command == "uninstall":
        import node_uninstall
        return node_uninstall.dispatch(args, layout, sys.modules[__name__])
    if args.command == "monitor":
        import node_monitor
        import sqlite3
        try:
            node_monitor.dispatch(args, layout, sys.modules[__name__])
        except sqlite3.Error as error:
            raise ValueError(f"Monitor database operation failed ({type(error).__name__}); preserve the database and inspect monitor status") from None
        return 0
    if args.command == "peers":
        import usdb_peers
        return usdb_peers.execute(layout, args)
    if args.command == "sourcedao":
        import usdb_sourcedao
        return usdb_sourcedao.execute(layout, args)
    if args.command == "mining":
        import usdb_mining
        return usdb_mining.execute(layout, args)
    if args.command in {"set-role", "set-query-mode", "set-minting", "set-resource-policy", "set-bitcoin-profile", "set-firewall-mode", "activate-release", "snapshot"}:
        import usdb_mining
        import usdb_peers
        if usdb_peers.pending(layout):
            raise ValueError("A peer operation is pending; finish it with usdb-node peers apply before changing node configuration")
        if usdb_mining.pending(layout):
            raise ValueError("A mining operation is pending; finish it or use mining disable before changing node configuration")
    if args.command in {"setup", "configure"}:
        editing = args.command == "setup" and (layout.node_env.exists() or layout.node_env.is_symlink())
        if not editing and (args.resource_mode or "auto") == "auto" and args.bitcoin_profile is not None:
            raise ValueError("--bitcoin-profile requires --resource-mode manual; automatic mode manages all Bitcoin phases")
    if args.command in {"prepare-host", "host"} and args.docker_user is None:
        import node_operator
        current = default_docker_user()
        checking = getattr(args, "host_action", None) == "check"
        existing = layout.node_env.is_file() or node_operator.configured(Path.home())
        args.docker_user = current if existing or checking else node_operator.OPERATOR
        if args.docker_user != current and args.command == "prepare-host":
            raise ValueError("Fresh installations use usdb. Run the release installer from an administrator "
                             "login, then sudo -iu usdb. For a manual installation specify --docker-user explicitly.")
    if args.command == "prepare-host":
        prepare_host(layout, docker_user=args.docker_user, docker_mirror=args.docker_mirror)
        if _warn_pending_docker_session():
            print("USDB host packages are ready; refresh this session for Docker access.")
        else:
            print("USDB host software prerequisites are ready; review the P2P checks above before setup.")
    elif args.command == "host":
        run_host_action(
            layout, args.host_action, docker_user=args.docker_user,
            docker_mirror=getattr(args, "docker_mirror", "auto"),
        )
        import usdb_p2p
        print(usdb_p2p.host_preflight_report())
    elif args.command == "setup":
        if not sys.stdin.isatty() or not sys.stdout.isatty():
            raise ValueError("setup requires an interactive terminal; use configure for automation")
        if not editing and not args.no_controller:
            _controller_install_context()
        import usdb_p2p
        result = setup_node(
            layout,
            bitcoin_resource_profile=args.bitcoin_profile if editing else args.bitcoin_profile or AUTO_BITCOIN_RESOURCE_PROFILE,
            resource_management=args.resource_mode if editing else args.resource_mode or "auto",
            resource_caps=_resource_caps_from_args(args), p2p_options=usdb_p2p.options(args),
        )
        print("View saved settings: usdb-node config (or usdb-node config --json).")
        if result.edited:
            return 0
        print(f"Configured {layout.release_id} node: {result.node_env}")
        if result.apply_firewall:
            print(
                "Applying the UFW firewall profile; sudo may request the operator password.",
                flush=True,
            )
            run_firewall_action(layout, "apply", confirm=True)
            print("Applied and verified the host UFW firewall profile.")
        else:
            print("Host firewall mode is external; UFW was not installed, inspected, or modified.")
        if result.install_snapshot:
            if args.no_controller:
                print(
                    "Selected the release-approved balance-history snapshot; "
                    "up --foreground or a later controller installation will download and verify it."
                )
            else:
                print(
                    "Selected the release-approved balance-history snapshot; "
                    "the bootstrap controller will download and verify it."
                )
        if args.no_controller:
            print(
                "Skipped the bootstrap controller by explicit request; "
                "use usdb-node up --foreground or install the controller later."
            )
            print("Confirm P2P identity with usdb-node identity status/create/restore, then run usdb-node doctor and usdb-node up --foreground.")
        else:
            try:
                path = install_controller_unit(layout)
            except (OSError, ValueError, subprocess.CalledProcessError):
                print(
                    f"Node configuration was preserved at {result.node_env}; "
                    "fix the reported host issue, then run usdb-node controller install.",
                    file=sys.stderr,
                )
                raise
            print(f"Installed and enabled USDB bootstrap controller: {path.name}")
            print("Confirm P2P identity with usdb-node identity status/create/restore, then run usdb-node doctor and usdb-node up.")
        _warn_pending_docker_session()
    elif args.command == "configure":
        import usdb_p2p
        path = configure_node(
            layout,
            data_root=args.data_root,
            role=args.role,
            miner_address=args.miner_address,
            miner_threads=args.miner_threads,
            bootnodes=args.bootnodes,
            p2p_options=usdb_p2p.options(args),
            nat=args.nat,
            bitcoin_rpc_user=args.bitcoin_rpc_user,
            minting=args.minting == "on",
            monitor=args.monitor == "on",
            bitcoin_p2p=args.bitcoin_p2p,
            ssh_port=args.ssh_port,
            firewall_mode=args.firewall_mode,
            bitcoin_resource_profile=args.bitcoin_profile or DEFAULT_BITCOIN_RESOURCE_PROFILE,
            resource_management=args.resource_mode,
            resource_caps=_resource_caps_from_args(args),
        )
        print(f"Configured {layout.release_id} node: {path}")
        print("Bitcoin RPC credentials were generated locally and were not printed.")
        import node_identity
        node_identity.guidance(layout, sys.modules[__name__])
        print("View saved settings: usdb-node config (or usdb-node config --json).")
        print(
            "Run usdb-node controller install before background up, "
            "or use usdb-node up --foreground for explicit foreground operation."
        )
    elif args.command == "set-resource-policy":
        set_resource_policy(layout, args.mode, _resource_caps_from_args(args))
        print_resource_plan(layout, json_output=False)
    elif args.command == "resources":
        if args.bootstrap_schedule:
            print_bootstrap_preview(layout, args)
        elif args.host_memory_gb is not None:
            raise ValueError("--host-memory-gb requires --bootstrap-schedule")
        else:
            print_resource_plan(layout, json_output=args.json)
    elif args.command == "set-query-mode":
        set_query_mode(layout, state_mode=args.state_mode, tracing=args.tracing)
        print_query_mode(layout, json_output=False)
        print("Run usdb-node up to apply the configuration. Full history requires genesis replay or a complete archive backup.")
    elif args.command in {"set-minting", "minting-status"}:
        import usdb_minting
        if args.command == "set-minting":
            usdb_minting.configure(layout, args.enabled == "on", sys.modules[__name__])
            print("Minting backend configuration saved; run usdb-node up. Index data was preserved.")
        report = usdb_minting.progress(read_env(layout.node_env))
        if getattr(args, "json", False):
            print(json.dumps(report, indent=2))
        else:
            print(f"Local minting backend: {report['state']}")
            print(report['guidance'])
            for key in ("core_height", "history_height", "txindex_height", "ord_height", "ord_gap",
                        "index_phase", "processing_height", "commit_target_height", "commit_elapsed_secs",
                        "sample_read_bytes", "sample_write_bytes", "sample_elapsed_secs", "shutdown_elapsed_secs",
                        "shutdown_started_at_ms", "resource_profile", "restart_reason",
                        "index_cache_bytes", "commit_interval", "disk_free_bytes", "index_file_bytes"):
                if key in report:
                    print(f"  {key}: {report[key]}")
    elif args.command == "query-mode":
        print_query_mode(layout, json_output=args.json)
    elif args.command == "set-role":
        set_role(
            layout,
            role=args.role,
            miner_address=args.miner_address,
            miner_threads=args.miner_threads,
        )
        print(f"Updated node role to {args.role}; run usdb-node up to reconcile containers.")
    elif args.command == "set-firewall-mode":
        set_firewall_mode(layout, args.mode)
        if args.mode == "managed":
            print(
                "Host firewall mode is managed; run "
                "'usdb-node firewall apply --confirm' before startup."
            )
        else:
            print("Host firewall mode is external; usdb-node will not inspect or modify UFW.")
    elif args.command == "set-bitcoin-profile":
        selected_profile, resources = set_bitcoin_resource_profile(
            layout,
            args.profile,
        )
        print(
            f"Updated Bitcoin resource profile to {selected_profile}: "
            f"memory={resources['memory_limit']}, "
            f"memory+swap={resources['memory_swap_limit']}, "
            f"dbcache={resources['dbcache_mb']} MiB."
        )
        if selected_profile == IBD_BITCOIN_RESOURCE_PROFILE:
            print(
                "ibd-64g is temporary; switch to performance-64g after IBD and txindex complete."
            )
        print("Run usdb-node up to start the node and resume the existing Bitcoin data directory.")
    elif args.command == "activate-release":
        activate_release(layout, from_kit=args.from_kit)
        print(f"Activated release images in private node config: {layout.release_id}")
    elif args.command == "console":
        import control_plane_monitor
        control_plane_monitor.dispatch(args, layout, sys.modules[__name__])
    elif args.command == "doctor":
        return print_doctor_report(lambda: layout, args=args)
    elif args.command == "snapshot":
        if args.snapshot_action == "install":
            release_dir = install_snapshot_release(
                layout,
                download_concurrency=args.download_concurrency,
                download_chunk_size_mib=args.download_chunk_size_mib,
            )
            print(f"Installed and selected signed balance-history snapshot: {release_dir}")
        elif args.snapshot_action == "gc":
            report = gc_snapshot_artifacts(layout, confirm=args.confirm)
            print(json.dumps(report, indent=2, sort_keys=True))
        else:
            install_script_registry_release(layout)
            print("Started the release-approved optional script-registry installer")
    elif args.command == "firewall":
        if args.firewall_action == "apply" and not args.confirm:
            raise ValueError("firewall apply requires --confirm")
        run_firewall_action(
            layout,
            args.firewall_action,
            confirm=getattr(args, "confirm", False),
            ssh_port=args.ssh_port,
        )
    elif args.command == "up":
        if args.sync_timeout_secs <= 0:
            raise ValueError("sync timeout must be positive")
        if not args.foreground and (args.sync_timeout_secs != DEFAULT_SYNC_TIMEOUT_SECS or args.skip_pull):
            raise ValueError("background controller settings are frozen by controller install; "
                             "reinstall it with the desired options or use up --foreground")
        node_network_switch.reconcile(layout, sys.modules[__name__], mode="preview" if args.dry_run else "apply")
        if args.foreground:
            result, return_code = up_node(
                layout,
                dry_run=args.dry_run,
                allow_activation=args.activate_release,
                sync_timeout_secs=args.sync_timeout_secs,
                pull=not args.skip_pull,
                json_output=args.json,
                enable_progress=(
                    not args.json and sys.stdout.isatty() and sys.stderr.isatty()
                ),
            )
        else:
            result, return_code = submit_up_to_controller(
                layout,
                dry_run=args.dry_run,
                allow_activation=args.activate_release,
            )
        if (
            return_code == 0
            and result["outcome"] in {"controller_started", "ready", "awaiting_peers", "awaiting_seed"}
            and not args.json and not args.dry_run and not args.no_watch
            and sys.stdout.isatty()
            and _terminal_refresh_supported(sys.stderr)
        ):
            result, return_code = follow_submitted_controller(layout, result)
        print_up_result(result, json_output=args.json)
        return return_code
    elif args.command == "status":
        if args.details and (args.json or args.progress_json):
            raise ValueError("--details is a text display option; cannot combine with JSON output")
        if args.progress_json or args.watch or args.details:
            return print_progress_status(
                layout,
                json_output=args.progress_json,
                watch=args.watch,
                refresh_secs=args.refresh_secs,
                details=args.details,
            )
        return print_status(layout, json_output=args.json)
    elif args.command == "controller":
        if args.controller_action == "install":
            if args.sync_timeout_secs <= 0:
                raise ValueError("sync timeout must be positive")
            path = install_controller_unit(
                layout,
                launcher=args.launcher,
                sync_timeout_secs=args.sync_timeout_secs,
                pull=not args.skip_pull,
            )
            print(f"Installed and enabled USDB bootstrap controller: {path.name}")
            print("Run usdb-node up to start it and attach the progress view.")
        elif args.controller_action == "stop":
            stop_controller_unit(layout)
            print("Stopped bootstrap orchestration; Docker services were left running.")
        elif args.controller_action == "disable":
            disable_controller_unit(layout)
            print(
                "Disabled bootstrap and monitor autostart; use usdb-node down to stop running node services."
            )
        elif args.controller_action == "status":
            return show_controller_unit(layout)
        elif args.controller_action == "logs":
            return follow_controller_logs(layout, follow=args.follow)
        elif args.controller_action == "run":
            if args.sync_timeout_secs <= 0:
                raise ValueError("sync timeout must be positive")
            node_network_switch.reconcile(layout, sys.modules[__name__], mode="check")
            return run_bootstrap_controller(
                layout,
                sync_timeout_secs=args.sync_timeout_secs,
                pull=not args.skip_pull,
            )
        else:
            raise AssertionError(f"unsupported controller action: {args.controller_action}")
    elif args.command == "logs":
        helper = "run_testnet_bitcoin.sh" if args.bitcoin else "run_testnet_runtime.sh"
        arguments = ["logs", *args.service]
        run_helper(layout, helper, arguments)
    elif args.command == "down":
        down_node(layout, keep_bitcoin=args.keep_bitcoin)
        if args.keep_bitcoin:
            print("Stopped bootstrap orchestration and USDB runtime; Bitcoin Core was left running.")
        else:
            print("Stopped bootstrap orchestration, USDB runtime, and Bitcoin Core.")
    return 0


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    if args.show_version:
        if args.command not in {None, "version"}:
            parser.error("--version cannot be combined with another command")
        args.command = "version"
    if args.command is None:
        parser.error("the following arguments are required: command")
    if args.command == "doctor":
        return print_doctor_report(lambda: load_release_layout(args.kit_root, args.node_env), args=args)
    try:
        if args.command == "version":
            return print_node_version(args.kit_root, args.node_env, json_output=getattr(args, "json", False))
        if args.command == "config":
            import node_config_view
            return node_config_view.show(args.kit_root, args.node_env, sys.modules[__name__], json_output=args.json)
        if args.command == "top":
            import node_top
            return node_top.show(args.kit_root, args.node_env, sys.modules[__name__], watch=args.watch,
                                 json_output=args.json, include_all=args.include_all, refresh_secs=args.refresh_secs)
        layout = load_release_layout(args.kit_root, args.node_env)
        if args.command in {"setup", "configure"}:
            import node_operator
            node_operator.require_operator(layout, controller_unit_path(layout))
        operation = _operation_name(args)
        operation_context = (
            node_operation_lock(layout, operation) if operation is not None else nullcontext()
        )
        with operation_context:
            return _execute_command(layout, args)
    except KeyboardInterrupt:
        if args.command != "setup":
            raise
        # Unwind cleanup/locks first. Setup may already have saved configuration
        # or applied host changes, so cancellation must not promise rollback.
        print("\nSetup cancelled (Ctrl+C).", file=sys.stderr)
        print("Check saved settings: usdb-node config. Run usdb-node setup again when ready.", file=sys.stderr)
        return 130
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        from node_resource_lifecycle import ResourceActionRequired
        bootstrap_preview = args.command == "resources" and (args.bootstrap_schedule or args.host_memory_gb is not None)
        if getattr(args, "json", False) and (bootstrap_preview or args.command in {
                "up", "mining", "sourcedao", "peers", "version", "config", "top", "upgrade-plan",
                "upgrade-release", "upgrade-status", "upgrade-cleanup"}):
            print(
                json.dumps(
                    {
                        "schema_version": ("usdb-node-bootstrap-preview:v1" if bootstrap_preview else
                                           NODE_UP_SCHEMA_VERSION if args.command == "up" else f"usdb-node-{args.command}:v1"),
                        "outcome": "manual_action_required" if isinstance(error, ResourceActionRequired) else "error",
                        **({"recovery": error.recovery} if isinstance(error, ResourceActionRequired) else {}),
                        "error": str(error),
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
        else:
            label = (
                "USDB node action required" if isinstance(error, (HostSessionRefreshRequired, ResourceActionRequired))
                else "USDB node operation failed"
            )
            print(f"{label}: {error}", file=sys.stderr)
        import node_firewall
        import assumeutxo_node
        if args.command == "controller" and isinstance(error, (ResourceActionRequired,
                                                               node_firewall.FirewallInspectionRequired,
                                                               assumeutxo_node.BootstrapPreparationRequired)):
            return CONTROLLER_MANUAL_EXIT_CODE
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
