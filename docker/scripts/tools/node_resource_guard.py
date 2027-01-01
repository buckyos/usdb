"""Validate each managed Compose start against both node projects, including direct helper calls."""

from __future__ import annotations

import os
from pathlib import Path
import re
import subprocess
import sys

from resource_policy import (SERVICE_MEMORY_KEYS, build_resource_plan, check_concurrent_services, effective_memory_bytes,
                             resource_mode, validate_resource_environment)
from validate_network_bundle import read_env


def check_start(path: Path, services: tuple[str, ...]) -> None:
    """Reinspect immediately before Compose, including orphans hidden by inactive profiles."""
    env = read_env(path)
    if resource_mode(env) != "auto":
        return
    import usdb_node as node
    # The caller may supply a project name independently for either helper.
    projects = (os.environ.get("USDB_TESTNET_PROJECT_NAME") or "usdb-testnet-v0",
                os.environ.get("USDB_TESTNET_BITCOIN_PROJECT_NAME") or "usdb-testnet-v0-bitcoin")
    if not services or len(set(services)) != len(services) or not set(services).issubset(SERVICE_MEMORY_KEYS):
        raise ValueError("invalid managed service start group")
    validate_resource_environment(env, effective_memory_bytes())
    plan = build_resource_plan(int(env["USDB_RESOURCE_HOST_MEMORY_BYTES"]), env["USDB_RESOURCE_PHASE"], env)
    # Shell values override Compose env files. Do not admit a smaller planned limit
    # and then launch a different one, including a different Ord supervisor mode.
    for key in (*plan.limits, "BTC_DBCACHE_MB", "BH_SYNC_UTXO_MAX_CACHE_BYTES",
                "BH_SYNC_BALANCE_MAX_CACHE_BYTES", "BH_SYNC_MAX_MEMORY_PERCENT", "ORD_STARTUP_DEFERRED",
                "ORD_INDEX_CACHE_BYTES", "ORD_STEADY_INDEX_CACHE_BYTES", "BTC_MEMORY_SWAP_LIMIT", "BH_MEMORY_SWAP_LIMIT"):
        if key in os.environ and os.environ[key] != env.get(key):
            raise ValueError(f"unset conflicting {key} before managed startup")
    ids = []
    for project in projects:
        listing = subprocess.run(["docker", "ps", "--all", "--quiet", "--no-trunc", "--filter",
                                  f"label=com.docker.compose.project={project}"],
                                 capture_output=True, check=True, text=True, timeout=15)
        for identifier in listing.stdout.split():
            if not re.fullmatch("[0-9a-f]{64}", identifier):
                raise ValueError("invalid Docker container inventory")
            ids.append(identifier)
    observed = node._inspect_resource_containers(ids) if ids else {}
    check_concurrent_services(plan, observed, services)
    # The separate recreate-chain action only replaces an already initialized
    # role under the mining/peer operation lock. It has its own readiness gates.
    if plan.bootstrap_schedule == "staged" and services != ("usdb-chain",) and set(services).intersection(
            {"balance-history", "usdb-indexer", "usdb-chain-init", "usdb-chain"}):
        started = os.environ.get("USDB_STAGED_CORE_STARTED_AT")
        core = observed.get("btc-node")
        if (not started or not node._resource_container_matches(core, env, "btc-node")
                or core.get("started_at") != started):
            raise ValueError("staged handoff needs fresh evidence for the current Core process; run usdb-node up")


if __name__ == "__main__":
    try:
        check_start(Path(sys.argv[1]), tuple(sys.argv[2:]))
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Resource admission failed before Compose start: {error}", file=sys.stderr)
        raise SystemExit(1)
