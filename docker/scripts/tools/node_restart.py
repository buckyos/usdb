"""Recognize a stopped native node across Linux boots, never a single service crash."""

from datetime import datetime
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import uuid

import node_observation
import node_rebuild
from node_resource_lifecycle import JOBS
from node_resource_metrics import remaining
from resource_policy import resource_mode, runtime_policy


SCHEMA = "usdb-node-restart:v1"
# Docker may mark abandoned processes exited when its daemon starts on the next boot.
DAEMON_WINDOW = 600
EXIT_SPREAD = 60
DATA_KEYS = {
    "btc-node": "BTC_NODE_DATA_HOST_DIR",
    "balance-history": "BH_DATA_HOST_DIR",
    "usdb-indexer": "USDB_INDEXER_DATA_HOST_DIR",
    "usdb-chain": "USDB_CHAIN_DATA_HOST_DIR",
    "usdb-control-plane": "CONTROL_PLANE_DATA_HOST_DIR",
    "ord-server": "ORD_DATA_HOST_DIR",
}


def boot():
    boot_id = str(uuid.UUID(Path("/proc/sys/kernel/random/boot_id").read_text().strip()))
    for line in Path("/proc/stat").read_text().splitlines():
        if re.fullmatch(r"btime [1-9][0-9]*", line):
            return boot_id, int(line.split()[1])
    raise ValueError("host boot time is unavailable")


def _path(layout):
    return layout.node_env.with_suffix(".restart.json")


def _read(layout, node):
    path = _path(layout)
    if path.is_symlink():
        raise ValueError("unsafe restart evidence")
    if not path.exists():
        return {}
    record = node._load_json(path)
    if (record.get("schema_version") != SCHEMA or record.get("state") not in ("armed", "attempted", "stopping")
            or str(uuid.UUID(str(record.get("boot_id")))) != record.get("boot_id")
            or not isinstance(record.get("generation"), str)
            or not re.fullmatch("[a-f0-9]{64}", record["generation"])):
        raise ValueError("invalid restart evidence")
    return record


def _write(layout, node, record):
    path = _path(layout)
    node._atomic_write_private(path, json.dumps(record, sort_keys=True) + "\n")
    node_rebuild.sync_dir(path.parent)


def stopping(layout, node):
    """An interrupted explicit down must not be reinterpreted as a host crash."""
    if not _path(layout).is_file():
        return
    try:
        record = _read(layout, node)
    except ValueError:
        return  # Corrupt evidence already blocks recovery. Allow manual shutdown.
    _write(layout, node, dict(record, state="stopping"))


def managed(env):
    return env.get("SNAPSHOT_MODE") == "assumeutxo" and resource_mode(env) == "auto" and runtime_policy(env)


def adopt_controller(layout, node):
    """Migrate existing node containers without starting, stopping or recreating them."""
    if not layout.node_env.is_file() or not node.controller_unit_path(layout).is_file():
        return
    env = node.read_env(layout.node_env)
    if not managed(env):
        return
    ids = []
    for name, item in node._resource_containers(layout).items():
        if name not in DATA_KEYS or item.get("restart_policy") == "no":
            continue
        project = layout.bundle_id + ("-bitcoin" if name == "btc-node" else "")
        if (item.get("compose_project") != project or item.get("restart_policy") != "unless-stopped"
                or not isinstance(item.get("container_id"), str)
                or not re.fullmatch("[0-9a-f]{64}", item["container_id"])):
            raise ValueError("Review the existing Docker restart policy and node project before migration")
        ids.append(item["container_id"])
    if ids:
        subprocess.run(["docker", "update", "--restart=no", *ids], check=True, capture_output=True, timeout=30)


def _services(node, env):
    if not managed(env) or env.get("USDB_RESOURCE_PHASE") not in {"steady", "catchup"}:
        raise ValueError("restart requires an initialized native v2 node")
    names = set(node.CORE_RUNTIME_SERVICES)
    if env.get("USDB_MINTING_ENABLED") == "1":
        names.add("ord-server")
    return names


def _time(value):
    stamp = node_observation.timestamp(value)
    if not stamp:
        raise ValueError("missing Docker process timestamp")
    return datetime.fromisoformat(stamp).timestamp()


def _generation(layout, node, env, services, *, running):
    """Bind evidence to the actual container starts and datasets, independent of a resume rebudget."""
    import usdb_mining
    import usdb_peers
    names = _services(node, env)
    if set(services) - JOBS != names:
        raise ValueError("incomplete or unexpected service set")
    state = node._read_resource_state(layout)
    if state.get("pending") or state.get("recover_services") or usdb_peers.pending(layout) or usdb_mining.pending(layout):
        raise ValueError("pending node operation")
    for name, item in services.items():
        if item.get("oom_killed") is not False or item.get("container_error") != "":
            raise ValueError("missing or unsafe Docker exit evidence")
        if name in JOBS:
            if item.get("state") != "exited" or type(item.get("exit_code")) is not int or item["exit_code"] != 0:
                raise ValueError("unfinished or failed preparation job")
        elif running and (item.get("state") != "running" or item.get("health") not in ("", "healthy")):
            raise ValueError("services have not completed startup")
    processes = {}
    for name in names:
        item = services[name]
        identifier = item.get("container_id")
        if not isinstance(identifier, str) or not re.fullmatch("[0-9a-f]{12,64}", identifier):
            raise ValueError("missing container identity")
        processes[name] = [identifier[:12], _time(item.get("started_at"))]
    if len({p[0] for p in processes.values()}) != len(names):
        raise ValueError("duplicate container identity")
    roots = {}
    for name in names:
        key = DATA_KEYS[name]
        path = node_rebuild.absolute(env[key]).resolve(strict=True)
        if not path.is_dir() or os.statvfs(path).f_flag & os.ST_RDONLY or not os.access(path, os.W_OK | os.X_OK):
            raise ValueError("missing or read-only node storage")
        roots[key] = [str(path), path.stat().st_dev, path.stat().st_ino]
    binding = usdb_mining.binding(layout, env)
    usdb_mining.validate_restart(layout, env, binding)
    identity = [layout.bundle_id, layout.release_id, roots, processes, binding,
                usdb_mining.role_config(env), usdb_mining.authorization_config(env)]
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


def remember(layout, node, services):
    """Arm once per verified generation, under the operation lock. Never write from status."""
    if not services or not layout.node_env.is_file():
        return False
    try:
        env = node.read_env(layout.node_env)
        if not managed(env):
            return False
        generation = _generation(layout, node, env, services, running=True)
        record = _read(layout, node)
        boot_id, since = boot()
        if any(_time(item.get("started_at")) < since for name, item in services.items() if name not in JOBS):
            raise ValueError("stale process observation from a previous boot")
        if (record.get("state"), record.get("boot_id"), record.get("generation")) != ("armed", boot_id, generation):
            updated = dict(schema_version=SCHEMA, state="armed", generation=generation, boot_id=boot_id)
            if "last_attempt" in record:
                updated["last_attempt"] = record["last_attempt"]
            _write(layout, node, updated)
        return True
    except (KeyError, ValueError, OSError, subprocess.SubprocessError):
        print("WARNING: abnormal restart recovery is not armed. Check service health, storage and node identity.",
              file=sys.stderr)
        return False


def inspect(layout, node, services):
    """Return public evidence only. Exit 255 by itself never authorizes a restart."""
    env = node.read_env(layout.node_env)
    names = _services(node, env)
    boot_id, since = boot()
    finishes = []
    codes = set()
    for name in names:
        item = services.get(name, {})
        code = item.get("exit_code")
        if item.get("state") != "exited" or type(code) is not int or code not in {0, 255}:
            raise ValueError("unexpected exit or missing service")
        codes.add(code)
        started, finished = _time(item.get("started_at")), _time(item.get("finished_at"))
        if started >= since or finished < started:
            raise ValueError("process did not start before this boot")
        finishes.append(finished)
    if codes == {0} and max(finishes) < since:
        kind = "clean_shutdown"
    elif (codes == {255} and since <= min(finishes) and max(finishes) <= since + DAEMON_WINDOW
          and max(finishes) - min(finishes) <= EXIT_SPREAD):
        kind = "interrupted_host"
    else:
        raise ValueError("exit times or codes do not match a host restart")
    record = _read(layout, node)
    generation = _generation(layout, node, env, services, running=False)
    if record.get("state") == "attempted":
        raise ValueError("recovery already attempted for these processes")
    if record.get("state") == "stopping":
        raise ValueError("manual shutdown was interrupted")
    if (record or kind == "interrupted_host") and (
            record.get("state") != "armed" or record["generation"] != generation or record["boot_id"] == boot_id):
        raise ValueError("no matching previous-boot startup evidence")
    _exclusive(layout, env, services)
    return dict(kind=kind, exit_code=codes.pop(), services=sorted(names)), generation


def _exclusive(layout, env, services):
    """Reject project races and other Docker writers, including parent bind mounts."""
    paths = {name: Path(env[key]).resolve() for name, key in DATA_KEYS.items() if name in services}
    expected = set(services)
    for item in node_rebuild.containers(timeout=lambda: remaining(8), restart_check=True):
        labels = item.get("labels") or {}
        project = labels.get("com.docker.compose.project")
        mounts = {Path(m["Source"]).resolve() for m in item["mounts"]
                  if m.get("RW") is not False and m.get("Source", "").startswith("/")}
        if project in {layout.bundle_id, layout.bundle_id + "-bitcoin"}:
            name = labels.get("com.docker.compose.service")
            if (name not in expected or item["state"] != "exited"
                    or project != layout.bundle_id + ("-bitcoin" if name.startswith("btc-") else "")
                    or not item["id"].startswith(services[name]["container_id"])
                    or (name in paths and paths[name] not in mounts)):
                raise ValueError("Docker project changed before restart")
            expected.remove(name)
        elif item["state"] not in {"exited", "dead", "created"}:
            if any(node_rebuild.overlap(path, source) for source in mounts for path in paths.values()):
                raise ValueError("another Docker writer uses node storage")
    if expected:
        raise ValueError("incomplete project inventory before restart")


def can_rebudget(layout, node, services):
    """Called under the lock before a cold resume can rewrite node.env."""
    import node_identity
    try:
        node._validate_node_config(layout, require_runtime=False, require_bitcoin_runtime=True)
        node._validate_node_release_images(layout)
        node_identity.require_ready(layout, node)
        incidents = node_observation.observe_incidents(layout, node)
        if incidents["status"] != "available" or incidents["events"]:
            return False
        inspect(layout, node, services)
        return True
    except (KeyError, OSError, ValueError, subprocess.SubprocessError):
        return False


def begin(layout, node, runtime):
    """Consume the attempt before any Compose mutations, after the locked status recheck."""
    if not runtime.get("restart"):
        return
    services = runtime["services"]
    evidence, generation = inspect(layout, node, services)
    if evidence != runtime["restart"]:
        raise ValueError("restart evidence changed")
    boot_id, _ = boot()
    attempt = dict(evidence, boot_id=boot_id, generation=generation, exits={
        name: {k: services[name][k] for k in ("container_id", "started_at", "finished_at", "exit_code", "oom_killed")}
        for name in evidence["services"]})
    _write(layout, node, dict(schema_version=SCHEMA, state="attempted", generation=generation,
                              boot_id=boot_id, last_attempt=attempt))
    print("Resuming verified node after " + evidence["kind"] + ". Previous exits saved in node.restart.json.",
          file=sys.stderr)
