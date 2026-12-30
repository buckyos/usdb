"""Fresh AssumeUTXO scheduling and candidate budgets, independent of disk profiles and resume."""

from __future__ import annotations

from dataclasses import dataclass, replace

from resource_policy import (GIB, MIB, MIN_HOST_MEMORY_BYTES, POLICY_VERSION_KEY, RUNTIME_PHASES,
                             ResourcePlan, bootstrap_pool, build_resource_plan, check_concurrent_services,
                             memory_bytes, resource_cap_defaults, resource_mode, validate_cache_budget)
from validate_network_bundle import chain_query_settings


@dataclass(frozen=True)
class BootstrapSchedule:
    """The handoff controls when data services may start, never consensus readiness."""

    name: str
    minimum_bytes: int
    tip_stable_seconds: int = 0


STANDARD = BootstrapSchedule("auto", MIN_HOST_MEMORY_BYTES)
STAGED = BootstrapSchedule("staged", 24_000_000_000, 60)
SCHEDULES = {schedule.name: schedule for schedule in (STANDARD, STAGED)}


class DataHandoff:
    """Measure continuous foreground readiness, discarding gaps and pre-restart evidence."""

    def __init__(self, schedule: BootstrapSchedule):
        self.schedule = schedule
        self._since = self._previous = None
        self._identity = None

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
        return elapsed >= self.schedule.tip_stable_seconds


def _staged_plan(memory: int, phase: str, settings: dict[str, str]) -> ResourcePlan:
    """Use smaller caches and omit all unavailable chain and legacy job slots during import."""
    if phase in {"catchup", "steady"}:
        budget = "core-catchup" if phase == "catchup" else "compact"
        return build_resource_plan(memory, phase, {**settings, "USDB_RESOURCE_RUNTIME_BUDGET": budget})
    external, pool, percent = bootstrap_pool(memory, settings, STAGED.minimum_bytes)
    exclusive = phase == "bitcoin"
    bitcoin = 16 * GIB if exclusive else 7936 * MIB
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
                        memory_percent=percent, policy_version="2")


def preview(memory: int, schedule: BootstrapSchedule, env: dict[str, str]) -> list[ResourcePlan]:
    """Check a fresh plan, ignoring any saved runtime phase and preserving explicit caps."""
    if env.get("SNAPSHOT_MODE") != "assumeutxo" or resource_mode(env) != "auto":
        raise ValueError("bootstrap schedule preview requires automatic native AssumeUTXO resources")
    if schedule == STAGED:
        mode, tracing, _ = chain_query_settings(env)
        if (env.get("USDB_MINTING_ENABLED", "0") != "0" or env.get("BTC_TXINDEX", "0") != "0"
                or mode != "full" or tracing != "0"):
            raise ValueError("staged preview requires full state without Ord, txindex or tracing")
    elif schedule != STANDARD:
        raise ValueError("unsupported bootstrap schedule")
    settings = {"USDB_STORAGE_PROFILE": "balanced", **env, POLICY_VERSION_KEY: "2",
                "USDB_ORD_RESOURCE_POLICY": "adaptive-v2", "USDB_RESOURCE_RUNTIME_BUDGET": "bootstrap"}
    settings = {**resource_cap_defaults(settings), **settings}
    plans = []
    for phase in RUNTIME_PHASES:
        plan = (_staged_plan(memory, phase, settings) if schedule == STAGED
                else build_resource_plan(memory, phase, settings))
        if plan.total_bytes > memory:
            raise ValueError(f"{phase} exceeds the preview host capacity including reserves")
        validate_cache_budget(plan.environment())
        # Initializers reuse their writer's slot. Check each legal group, not a union of jobs.
        writers = tuple(sorted(plan.allowed_services - {"usdb-chain-init"}))
        check_concurrent_services(plan, {}, writers)
        if "usdb-chain" in writers:
            check_concurrent_services(plan, {}, tuple("usdb-chain-init" if s == "usdb-chain" else s for s in writers))
        # A preview must fail closed if passed to a released controller as node.env.
        plans.append(replace(plan, policy_version="preview") if schedule == STAGED else plan)
    return plans
