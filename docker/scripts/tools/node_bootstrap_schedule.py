"""Fresh AssumeUTXO scheduling and candidate budgets, independent of disk profiles and resume."""

from __future__ import annotations

from dataclasses import dataclass, replace
import json
import sys

from resource_policy import (GIB, MIB, MIN_HOST_MEMORY_BYTES, MIN_STAGED_MEMORY_BYTES, POLICY_VERSION_KEY, RUNTIME_PHASES,
                             SCHEDULE_KEY, ResourcePlan, bootstrap_pool, build_resource_plan, check_concurrent_services,
                             memory_bytes, resource_cap_defaults, resource_mode, runtime_policy, validate_cache_budget)
from validate_network_bundle import chain_query_settings


@dataclass(frozen=True)
class BootstrapSchedule:
    """The handoff controls when data services may start, never consensus readiness."""

    name: str
    minimum_bytes: int
    tip_stable_seconds: int = 0


STANDARD = BootstrapSchedule("auto", MIN_HOST_MEMORY_BYTES)
STAGED = BootstrapSchedule("staged", MIN_STAGED_MEMORY_BYTES, 60)
SCHEDULES = {schedule.name: schedule for schedule in (STANDARD, STAGED)}


class DataHandoff:
    """Measure continuous foreground readiness, discarding gaps and pre-restart evidence."""

    def __init__(self, schedule: BootstrapSchedule):
        self.schedule = schedule
        self._since = self._previous = None
        self._identity = None
        self.stable_seconds = 0

    def observe(self, core: dict, *, prepared: bool, started_at: str | None, now: float) -> bool:
        """Consume a fresh controller observation only, never persisted status."""
        baseline = core.get("bootstrap_ready") is True
        if not self.schedule.tip_stable_seconds:
            return baseline and prepared
        valid = (baseline and prepared and core.get("rpc_available") is True
                 and core.get("tip_ready") is True and isinstance(started_at, str) and bool(started_at))
        if (not valid or started_at != self._identity or self._previous is None
                or not 0 < now - self._previous <= 15):
            self._since = now if valid else None
        self._previous, self._identity = now, started_at if valid else None
        elapsed = now - self._since if self._since is not None else 0
        self.stable_seconds = int(elapsed)
        return elapsed >= self.schedule.tip_stable_seconds


def staged_plan(memory: int, phase: str, env: dict[str, str]) -> ResourcePlan:
    """Apply identical admission rules to previews, starts and journal recovery."""
    if (env.get(SCHEDULE_KEY) != STAGED.name or not runtime_policy(env)
            or env.get("SNAPSHOT_MODE") != "assumeutxo" or resource_mode(env) != "auto"):
        raise ValueError("staged bootstrap requires automatic native AssumeUTXO resource policy v2")
    mode, tracing, _ = chain_query_settings(env)
    if (env.get("USDB_MINTING_ENABLED", "0") != "0" or env.get("BTC_TXINDEX", "0") != "0"
            or mode != "full" or tracing != "0"):
        raise ValueError("staged bootstrap requires full state without Ord, txindex or tracing")
    if phase not in RUNTIME_PHASES or not env.get("USDB_STORAGE_PROFILE"):
        raise ValueError("staged bootstrap requires a valid resource phase and storage profile")
    settings = {**resource_cap_defaults(env), **env}
    if phase in {"catchup", "steady"}:
        # Reuse compact writer budgets but keep the Core cache until validation completes.
        budget = "compact" if phase == "steady" else "core-catchup"
        if phase == "catchup" and env.get("USDB_RESOURCE_RUNTIME_BUDGET") == "runtime-ready":
            budget = "runtime-ready"
        plan = build_resource_plan(memory, phase, {**settings, SCHEDULE_KEY: "auto",
                                                   "USDB_RESOURCE_RUNTIME_BUDGET": budget})
        return replace(plan, bootstrap_schedule=STAGED.name)
    external, pool, percent = bootstrap_pool(memory, settings, STAGED.minimum_bytes)
    exclusive = phase == "bitcoin"
    # An 8 GiB Core can import, but leaves very little filesystem cache to
    # catch up on a cold chainstate. Spend idle writer slots until handoff.
    ibd_cap = memory_bytes(settings["USDB_BTC_IBD_MEMORY_CAP"], "USDB_BTC_IBD_MEMORY_CAP")
    bitcoin = min(16 * GIB, max(8 * GIB, ibd_cap)) if exclusive else 7936 * MIB
    balance = 8 * GIB
    cap_key = "USDB_BTC_IBD_MEMORY_CAP" if exclusive else "USDB_BTC_OVERLAP_MEMORY_CAP"
    for key, required in ((cap_key, bitcoin), ("USDB_BH_MEMORY_CAP", balance)):
        if memory_bytes(settings[key], key) < required:
            raise ValueError(f"{key} is too low for staged {phase}; requires {required} bytes")
    # Keep the future BH cache settings available for validation during Bitcoin-only IBD.
    limits = dict(BTC_MEMORY_LIMIT=bitcoin, BH_MEMORY_LIMIT=balance,
                  CONTROL_PLANE_MEMORY_LIMIT=512 * MIB, BTC_BOOTSTRAP_MEMORY_LIMIT=512 * MIB)
    if not exclusive:
        limits["USDB_INDEXER_MEMORY_LIMIT"] = GIB
    cache = 3 * GIB
    return ResourcePlan(memory, phase, memory - external - pool, limits,
                        dbcache_mib=4096 if exclusive else 1536,
                        utxo_cache_bytes=cache // 4, balance_cache_bytes=cache * 3 // 4,
                        external_services_bytes=external, storage_profile=settings["USDB_STORAGE_PROFILE"],
                        memory_percent=percent, policy_version="2", bootstrap_schedule=STAGED.name)


def preview(memory: int, schedule: BootstrapSchedule, env: dict[str, str]) -> list[ResourcePlan]:
    """Check a fresh plan, ignoring any saved runtime phase and preserving explicit caps."""
    if env.get("SNAPSHOT_MODE") != "assumeutxo" or resource_mode(env) != "auto":
        raise ValueError("bootstrap schedule preview requires automatic native AssumeUTXO resources")
    if schedule not in (STAGED, STANDARD):
        raise ValueError("unsupported bootstrap schedule")
    settings = {"USDB_STORAGE_PROFILE": "balanced", **env, SCHEDULE_KEY: schedule.name, POLICY_VERSION_KEY: "2",
                "USDB_ORD_RESOURCE_POLICY": "adaptive-v2", "USDB_RESOURCE_RUNTIME_BUDGET": "bootstrap"}
    settings = {**resource_cap_defaults(settings), **settings}
    plans = []
    for phase in RUNTIME_PHASES:
        plan = build_resource_plan(memory, phase, settings)
        if plan.total_bytes > memory:
            raise ValueError(f"{phase} exceeds the preview host capacity including reserves")
        validate_cache_budget(plan.environment())
        # Initializers reuse their writer's slot. Check each legal group, not a union of jobs.
        writers = tuple(sorted(plan.allowed_services - {"usdb-chain-init"}))
        check_concurrent_services(plan, {}, writers)
        if "usdb-chain" in writers:
            check_concurrent_services(plan, {}, tuple("usdb-chain-init" if s == "usdb-chain" else s for s in writers))
        # A simulation must never become a deployable node.env, even with the explicit opt-in.
        plans.append(replace(plan, policy_version="preview") if schedule == STAGED else plan)
    return plans


def staged_probe_exit(status: int, observation: str) -> int:
    """Reserve EX_TEMPFAIL for a current, compatible, explicitly non-ready probe."""
    try:
        core = json.loads(observation)
    except ValueError:
        return 1
    if not isinstance(core, dict) or core.get("schema_version") != "usdb-bitcoin-assumeutxo:v1":
        return 1
    if core.get("error_kind") == "rpc_unavailable":
        return 75 if (status == 1 and core.get("rpc_available") is False and core.get("tip_ready") is False
                      and core.get("bootstrap_ready") is False) else 1
    if (core.get("error") or core.get("error_kind") or core.get("rpc_available") is not True
            or type(core.get("bootstrap_ready")) is not bool):
        return 1
    if status == 1 and core.get("tip_ready") is False:
        return 75
    return 0 if status == 0 and core.get("tip_ready") is True and core["bootstrap_ready"] else 1


if __name__ == "__main__":
    result = staged_probe_exit(int(sys.argv[1]), sys.stdin.read())
    if result == 1:
        print("Invalid staged Bitcoin readiness probe; inspect usdb-node status", file=sys.stderr)
    sys.exit(result)
