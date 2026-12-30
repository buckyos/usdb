"""Read-only Linux resource evidence; missing counters never become zero usage."""
from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
import json
import math
import os
from pathlib import Path
import re
import subprocess
import time

from control_plane_resources import command, now_ms

PROBES = ContextVar("monitor_resource_probes", default=None)
DEADLINE = ContextVar("monitor_sample_deadline", default=None)
CHECKPOINT = ContextVar("monitor_sample_checkpoint", default=None)
SERIALIZE_RESERVE_SECS = 0.5
# The helper runs in the Bitcoin image, which may be older than the host kit.
BITCOIN_STATUS_METHODS = ("getblockchaininfo", "getnetworkinfo", "getchainstates",
                          "getblockhash", "getblockheader", "getindexinfo")
PROBE_ACTIONS = {("run_testnet_bitcoin.sh", "progress"): "bitcoin",
                 ("run_testnet_bitcoin.sh", "status"): "bitcoin",
                 ("run_testnet_bitcoin.sh", "data-progress"): "bitcoin",
                 ("run_testnet_runtime.sh", "data-status"): "balance_history",
                 ("run_testnet_runtime.sh", "indexer-status"): "usdb_indexer"}


@contextmanager
def capture_probes(*, deadline=None, checkpoint=None):
    """Measure existing helper calls, including process overhead, without extra RPCs."""
    values = []
    token = PROBES.set(values)
    end = DEADLINE.set(deadline)
    sink = CHECKPOINT.set(checkpoint)
    try:
        yield values
    finally:
        CHECKPOINT.reset(sink)
        DEADLINE.reset(end)
        PROBES.reset(token)


def remaining(limit):
    """Limit read-only calls to the parent's monotonic deadline, leaving time to serialize."""
    deadline = DEADLINE.get()
    if deadline is None:
        return limit
    left = deadline - time.monotonic() - SERIALIZE_RESERVE_SECS
    if left <= 0:
        raise TimeoutError("Monitor sample budget exhausted")
    return min(limit, left)


def helper_outcome(result, service):
    """Separate a valid not-ready report from a failed probe; retain no RPC payload."""
    try:
        payload = json.loads(result.stdout or "")
    except (ValueError, TypeError):
        return "failed"
    if (isinstance(payload, dict) and service == "bitcoin"
            and payload.get("schema_version") == "usdb-bitcoin-assumeutxo:v1"
            and payload.get("rpc_available") is False and payload.get("error_kind") == "rpc_unavailable"
            and isinstance(payload.get("rpc_failure"), dict) and payload["rpc_failure"].get("kind") == "timeout"):
        return "timeout"
    if (not isinstance(payload, dict) or payload.get("error") or payload.get("error_kind")
            or payload.get("rpc_available") is False or payload.get("rpc_alive") is False):
        return "failed"
    if result.returncode not in (0, 1):
        return "failed"
    ready = None
    if service == "bitcoin":
        if payload.get("schema_version") == "usdb-bitcoin-assumeutxo:v1":
            if payload.get("rpc_available") is not True or type(payload.get("tip_ready")) is not bool:
                return "failed"
            ready = payload["tip_ready"]
        elif payload.get("schema_version") in {"usdb-bitcoin-readiness:v1", "usdb-bitcoin-data-start-readiness:v1"}:
            if not isinstance(payload.get("status"), dict) or type(payload.get("ready")) is not bool:
                return "failed"
            ready = payload["ready"]
    elif payload.get("service") == service.replace("_", "-"):
        if type(payload.get("consensus_ready")) is not bool:
            return "failed"
        ready = payload["consensus_ready"]
    if ready is False:
        return "not_ready"
    # Keep older successful helper formats compatible, but never reinterpret an
    # unknown nonzero exit as a readiness wait.
    return "ok" if result.returncode == 0 else "failed"


def trace_helper(function):
    """Only collect allowlisted operations inside an explicit monitor sample."""
    @wraps(function)
    def measured(layout, helper, arguments, **kwargs):
        values = PROBES.get()
        service = PROBE_ACTIONS.get((helper, arguments[0] if arguments else ""))
        if values is None:
            return function(layout, helper, arguments, **kwargs)
        started, at, outcome = time.monotonic(), now_ms(), "failed"
        diagnostics = {}
        try:
            if DEADLINE.get() is not None:
                try:
                    kwargs["command_timeout_secs"] = remaining(kwargs.get("command_timeout_secs") or (22 if service else 8))
                except TimeoutError:
                    raise subprocess.TimeoutExpired(helper, 0) from None
            result = function(layout, helper, arguments, **kwargs)
            if service is None:
                return result
            outcome = helper_outcome(result, service)
            if service == "bitcoin":
                diagnostics = bitcoin_probe_diagnostics(result)
            return result
        except subprocess.TimeoutExpired:
            outcome = "timeout"
            raise
        finally:
            if service is not None and len(values) < 32:
                values.append(dict(service=service, operation=arguments[0], started_at_ms=at,
                                   duration_ms=round((time.monotonic() - started) * 1000), outcome=outcome, **diagnostics))
    return measured


def bitcoin_probe_diagnostics(result):
    """Keep bounded RPC timings and known method names, never upstream text or arguments."""
    try:
        payload = json.loads(result.stdout or "")
        if not isinstance(payload, dict) or payload.get("schema_version") != "usdb-bitcoin-assumeutxo:v1":
            return {}
        diagnostics = {}
        failure = payload.get("rpc_failure")
        if (payload.get("rpc_available") is False and isinstance(failure, dict)
                and failure.get("method") in BITCOIN_STATUS_METHODS):
            diagnostics["rpc_failed_method"] = failure["method"]
        probe = payload.get("rpc_probe")
        if not isinstance(probe, dict):
            return diagnostics
        attempts, retries = probe.get("attempts"), probe.get("retries")
        if type(attempts) is int and type(retries) is int and 0 <= retries <= 1 and retries <= attempts <= 32:
            diagnostics.update(rpc_attempts=attempts, rpc_retries=retries)
        for field in ("budget_ms", "elapsed_ms"):
            value = probe.get(field)
            if type(value) is int and 0 <= value <= 120000:
                diagnostics["rpc_" + field] = value
        method, duration = probe.get("slowest_method"), probe.get("slowest_ms")
        if (method in BITCOIN_STATUS_METHODS and type(duration) is int
                and 0 <= duration <= diagnostics.get("rpc_elapsed_ms", -1)):
            diagnostics.update(rpc_slowest_method=method, rpc_slowest_ms=duration)
        return diagnostics
    except (TypeError, ValueError):
        pass
    return {}


def trace_chain_rpc(function):
    """Measure a chain RPC batch without retaining URLs, methods' arguments or results."""
    @wraps(function)
    def measured(*args, **kwargs):
        values = PROBES.get()
        if values is None:
            return function(*args, **kwargs)
        started, at, outcome = time.monotonic(), now_ms(), "failed"
        try:
            if DEADLINE.get() is not None:
                kwargs["timeout_secs"] = remaining(kwargs.get("timeout_secs", 3))
            result = function(*args, **kwargs)
            outcome = "ok"
            return result
        except TimeoutError as error:
            outcome = "timeout"
            # Match the chain RPC wrapper's public error contract.
            raise ValueError("USDB chain RPC timed out during observation") from error
        finally:
            if len(values) < 32:
                values.append(dict(service="usdb_chain", operation="rpc-batch", started_at_ms=at,
                                   duration_ms=round((time.monotonic() - started) * 1000), outcome=outcome))
    return measured


def pairs(path):
    return {line.split()[0]: int(line.split()[1]) for line in path.read_text().splitlines()}


def pressure(path, prefix):
    """PSI totals are microseconds; avg10 is percent of wall time stalled."""
    result = {}
    for line in path.read_text().splitlines():
        kind, *fields = line.split()
        if kind not in {"some", "full"}:
            continue
        fields = dict(field.split("=", 1) for field in fields)
        average, total = float(fields["avg10"]), int(fields["total"])
        if not math.isfinite(average) or not 0 <= average <= 100 or total < 0:
            raise ValueError("invalid pressure counters")
        result[f"{prefix}_{kind}_avg10"] = average
        result[f"{prefix}_{kind}_total_usec"] = total
    return result


def number(path):
    value = path.read_text().strip()
    result = None if value == "max" else int(value)
    if result is not None and result < 0:
        raise ValueError("invalid memory counter")
    return result


def default_io_weight(path):
    """Read the default cgroup weight; per-device overrides are not a default."""
    fields = path.read_text().splitlines()
    for line in fields:
        key, value = line.split()
        if key == "default":
            weight = int(value)
            if weight <= 0:
                raise ValueError("invalid I/O weight")
            return weight
    raise ValueError("missing default I/O weight")


def attempt(item, label, read):
    """One unsupported kernel field must not discard other valid observations."""
    try:
        item["metrics"].update(read())
    except (OSError, ValueError, KeyError, IndexError):
        item["missing"].append(label)


class Collector:
    """Counter deltas are scoped to boot/container/start/cgroup identity."""

    def __init__(self, proc=Path("/proc"), cgroup=Path("/sys/fs/cgroup")):
        self.proc, self.cgroup = proc, cgroup
        self.previous = {}

    def host(self, summary):
        try:
            boot = (self.proc / "sys/kernel/random/boot_id").read_text().strip()
        except OSError:
            boot = None
        item = dict(service="host", identity=boot, status=summary.get("status", "unavailable"), metrics={}, missing=[])
        item["metrics"].update({key: value for key, value in summary.items()
                                if key in {"memory_total_bytes", "memory_available_bytes", "memory_used_bytes",
                                           "swap_total_bytes", "swap_used_bytes", "cpu_percent"}})
        for kind in ("memory", "io", "cpu"):
            attempt(item, kind + "_pressure", lambda k=kind: pressure(self.proc / "pressure" / k, k + "_psi"))
        attempt(item, "swap_counters", lambda: {key: value * os.sysconf("SC_PAGE_SIZE")
                for key, value in pairs(self.proc / "vmstat").items() if key in {"pswpin", "pswpout"}})
        def cpu():
            values = [int(value) for value in (self.proc / "stat").read_text().splitlines()[0].split()[1:9]]
            return dict(cpu_ticks=sum(values), iowait_ticks=values[4])
        attempt(item, "iowait", cpu)
        return item

    def container(self, item, details):
        result = dict(service=item["service"], identity=None, status=item["status"], metrics={}, missing=[])
        result["metrics"].update({key: value for key, value in item.items()
                                  if key in {"cpu_percent", "memory_limit_bytes"}})
        # Docker's displayed working set excludes some cache; retain its distinct name.
        result["metrics"]["working_set_bytes"] = item.get("memory_used_bytes")
        if details is None:
            result["missing"].append("container_inspect")
            return result
        identifier, pid, restarts, limit, swap_limit, started = details
        result["identity"] = identifier + ":" + started
        result["metrics"].update(restart_count=int(restarts), memory_limit_bytes=int(limit) or None,
                                  memory_swap_limit_bytes=int(swap_limit))
        if int(pid) <= 0:
            result["status"] = "not_running"
            return result
        try:
            entries = (self.proc / pid / "cgroup").read_text().splitlines()
            relative = next(line[3:] for line in entries if line.startswith("0::"))
            directory = (self.cgroup / relative.lstrip("/")).resolve()
            if not directory.is_relative_to(self.cgroup.resolve()):
                raise ValueError("invalid cgroup path")
        except (OSError, ValueError, StopIteration):
            result["missing"].append("cgroup_v2")
            return result
        for file, key in (("memory.current", "memory_current_bytes"), ("memory.max", "memory_limit_bytes"),
                          ("memory.swap.current", "swap_used_bytes"), ("memory.swap.max", "swap_limit_bytes")):
            attempt(result, file, lambda f=file, k=key: {k: number(directory / f)})
        attempt(result, "cpu.weight", lambda: {"cpu_weight": number(directory / "cpu.weight")})
        for file, key in (("io.weight", "io_weight"), ("io.bfq.weight", "io_bfq_weight")):
            attempt(result, file, lambda f=file, k=key: {k: default_io_weight(directory / f)})
        attempt(result, "memory.stat", lambda: {key + "_bytes": value for key, value in pairs(directory / "memory.stat").items()
                                                  if key in {"anon", "file", "inactive_file", "active_file", "file_dirty", "file_writeback", "slab"}})
        attempt(result, "memory.events", lambda: {"events_" + key: value for key, value in pairs(directory / "memory.events").items()
                                                    if key in {"high", "max", "oom", "oom_kill"}})
        for kind in ("memory", "io"):
            attempt(result, kind + ".pressure", lambda k=kind: pressure(directory / (k + ".pressure"), k + "_psi"))
        if "memory_current_bytes" in result["metrics"]:
            result["status"] = "available"
        # Confirm the process still belongs to the observed cgroup after reading it.
        try:
            if entries != (self.proc / pid / "cgroup").read_text().splitlines():
                raise ValueError("container changed during collection")
        except (OSError, ValueError):
            result.update(status="unavailable", metrics={}, missing=["container_changed"])
        return result

    def sample(self, resources):
        at = now_ms()
        host = self.host(resources.get("host", {}))
        containers = resources.get("containers", {}).get("items", [])
        details = {}
        identifiers = [item["container_id"] for item in containers if re.fullmatch(r"[0-9a-f]{12,64}", item.get("container_id", ""))]
        if identifiers:
            try:
                output = command(["docker", "inspect", "--format", "{{.Id}}\t{{.State.Pid}}\t{{.RestartCount}}\t{{.HostConfig.Memory}}\t{{.HostConfig.MemorySwap}}\t{{.State.StartedAt}}", *identifiers], 3)
                for line in output.splitlines():
                    fields = line.split("\t")
                    if len(fields) != 6 or not re.fullmatch(r"[0-9a-f]{64}", fields[0]):
                        raise ValueError("invalid container details")
                    for value in fields[1:5]:
                        int(value)
                    details[fields[0][:12]] = fields
            except (OSError, ValueError, subprocess.SubprocessError):
                details = {}
        items = [host] + [self.container(item, details.get(item.get("container_id", "")[:12])) for item in containers]
        current = {}
        for item in items:
            metrics = item["metrics"]
            identity = (host["identity"], item["service"], item["identity"])
            previous = self.previous.get(identity) if all(identity) else None
            current[identity] = (at, dict(metrics))
            if previous and 0 < at - previous[0] <= 120000:
                elapsed = (at - previous[0]) / 1000
                item["interval_ms"] = at - previous[0]
                for key, value in list(metrics.items()):
                    if key.startswith("events_") or key.endswith("_total_usec") or key in {"pswpin", "pswpout", "cpu_ticks", "iowait_ticks"}:
                        before = previous[1].get(key)
                        if type(value) is int and type(before) is int and value >= before:
                            metrics[key + "_delta"] = value - before
                for key, target in (("pswpin", "swap_in_bytes_per_sec"), ("pswpout", "swap_out_bytes_per_sec")):
                    if key + "_delta" in metrics:
                        metrics[target] = metrics[key + "_delta"] / elapsed
                total = metrics.get("cpu_ticks_delta", 0)
                if total > 0 and "iowait_ticks_delta" in metrics:
                    metrics["iowait_percent"] = 100 * metrics["iowait_ticks_delta"] / total
        self.previous = current
        return dict(at_ms=at, boot_id=host["identity"], items=items,
                    containers_status=resources.get("containers", {}).get("status", "unavailable"))


def configuration(env):
    """Explicitly allowlist budgets and caches; never persist environment contents."""
    from resource_policy import SERVICE_MEMORY_KEYS, memory_bytes
    percent = env.get("USDB_RESOURCE_MEMORY_PERCENT", "")
    result = {"phase": env.get("USDB_RESOURCE_PHASE") if env.get("USDB_RESOURCE_PHASE") in {"bitcoin", "overlap", "catchup", "steady"} else None,
              "policy_version": env.get("USDB_RESOURCE_POLICY_VERSION", "1") if env.get("USDB_RESOURCE_POLICY_VERSION", "1") in {"1", "2"} else None,
              "runtime_budget": env.get("USDB_RESOURCE_RUNTIME_BUDGET") if env.get("USDB_RESOURCE_RUNTIME_BUDGET") in {"bootstrap", "core-ready", "compact", "core-catchup", "runtime-ready"} else None,
              "mode": env.get("USDB_RESOURCE_MODE") if env.get("USDB_RESOURCE_MODE") in {"auto", "manual"} else None,
              "storage_profile": env.get("USDB_STORAGE_PROFILE") if env.get("USDB_STORAGE_PROFILE") in {"balanced", "slow-disk"} else "legacy",
              "memory_percent": int(percent) if percent.isascii() and percent.isdigit() and len(percent) == 2 and 80 <= int(percent) <= 90 else None,
              "ord_deferred": env.get("ORD_STARTUP_DEFERRED") == "1",
              "limits": {}, "caches": {}, "invalid": []}
    for service, key in SERVICE_MEMORY_KEYS.items():
        if key in env:
            try:
                result["limits"][service] = memory_bytes(env[key], key)
            except ValueError:
                result["invalid"].append(key)
    for key in ("BTC_DBCACHE_MB", "BH_SYNC_UTXO_MAX_CACHE_BYTES", "BH_SYNC_BALANCE_MAX_CACHE_BYTES",
                "ORD_INDEX_CACHE_BYTES", "ORD_STEADY_INDEX_CACHE_BYTES"):
        if env.get(key, "").isdigit():
            result["caches"][key] = int(env[key])
    for key in ("USDB_RESOURCE_HOST_MEMORY_BYTES", "USDB_EXTERNAL_MEMORY_BUDGET", "BTC_MEMORY_SWAP_LIMIT", "BH_MEMORY_SWAP_LIMIT"):
        if key in env:
            try:
                result[key] = int(env[key]) if env[key] in {"0", "-1"} else memory_bytes(env[key], key)
            except ValueError:
                result["invalid"].append(key)
    return result
