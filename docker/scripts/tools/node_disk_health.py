"""Bounded, unprivileged kernel-log evidence; never diagnose hardware from throughput."""
from __future__ import annotations

import json
import os
import re
import subprocess
import tempfile
import time

INTERVAL_MS = 60_000
WINDOW_MS = 24 * 60 * 60 * 1000
MAX_RECORDS = 128
MAX_OUTPUT = 512 * 1024
PATTERNS = {
    "io_error": r"\bI/O error\b|\bblk_update_request:.*\berror\b|\bcritical medium error\b",
    "ata_link_error": r"\bata[0-9].*(?:hard resetting link|SError:.*(?:BadCRC|PHYRdyChg|LinkSeq))",
    "filesystem_error": r"\bEXT4-fs error\b|\bBTRFS.*(?:error|corrupt)\b|\bXFS.*(?:corrupt|I/O error)\b",
    "filesystem_read_only": r"\b(?:Remounting|re-mounting) filesystem read-only\b|\bXFS.*shut.*down\b",
}
MATCH = "|".join(PATTERNS.values())


ACTIONS = {
    "JOURNAL_UNSUPPORTED": "Check the installed journalctl version and supported options",
    "JOURNAL_PERMISSION": "Check system journal access for the monitor service account",
    "JOURNAL_TIMEOUT": "Check journal latency and host load",
    "JOURNAL_MISSING": "Install journalctl or check the monitor service PATH",
    "JOURNAL_INCOMPLETE": "Check current-boot kernel log visibility, retention and journal integrity",
    "JOURNAL_OUTPUT_LIMIT": "Inspect high-volume kernel errors locally and check journal record sizes",
    "JOURNAL_UNAVAILABLE": "Check the system journal and monitor service",
}


class JournalError(ValueError):
    """Only a fixed code can cross the raw journal boundary."""


def _query(options, deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise subprocess.TimeoutExpired("journalctl", 3)
    args = ["journalctl", "--system", "-k", "--boot", "--no-pager", "--output=json", *options]
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
        result = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=output, stderr=errors,
                                env=dict(os.environ, LC_ALL="C"), timeout=remaining)
        errors.seek(0)
        warning = errors.read(4096).lower()
        if warning:
            if any(term in warning for term in (b"unrecognized option", b"unknown option", b"invalid option")):
                raise JournalError("JOURNAL_UNSUPPORTED")
            if any(term in warning for term in (b"permission denied", b"insufficient permissions",
                                                 b"access denied", b"not seeing messages")):
                raise JournalError("JOURNAL_PERMISSION")
            raise JournalError("JOURNAL_INCOMPLETE")
        output.seek(0)
        body = output.read(MAX_OUTPUT + 1)
    if len(body) > MAX_OUTPUT:
        raise JournalError("JOURNAL_OUTPUT_LIMIT")
    if result.returncode and (result.returncode != 1 or body):
        raise JournalError("JOURNAL_INCOMPLETE")
    return body.decode("utf-8").splitlines()


def read_kernel_records(at):
    """Distinguish no matches from an invisible kernel journal within one deadline."""
    deadline = time.monotonic() + 3
    lines = _query(["--since", "@" + str(max(0, at - WINDOW_MS) // 1000),
                    "--grep", MATCH, "--case-sensitive=no", "--lines", str(MAX_RECORDS)], deadline)
    if not lines:
        # A restricted account can see an empty journal without a warning. Prove
        # visibility independently of the error filter without reading messages.
        proof = _query(["--output-fields=_TRANSPORT", "--lines", "1"], deadline)
        row = json.loads(proof[0]) if len(proof) == 1 else None
        if not isinstance(row, dict) or row.get("_TRANSPORT") != "kernel":
            raise JournalError("JOURNAL_INCOMPLETE")
    return lines


def _failure_code(error):
    if isinstance(error, JournalError):
        return str(error) if str(error) in ACTIONS else "JOURNAL_UNAVAILABLE"
    if isinstance(error, FileNotFoundError):
        return "JOURNAL_MISSING"
    if isinstance(error, PermissionError):
        return "JOURNAL_PERMISSION"
    if isinstance(error, subprocess.TimeoutExpired):
        return "JOURNAL_TIMEOUT"
    if isinstance(error, (ValueError, KeyError, TypeError)):
        return "JOURNAL_INCOMPLETE"
    return "JOURNAL_UNAVAILABLE"


def summarize(lines, at):
    """Retain only classified counts and timestamps, never messages or paths."""
    groups = {}
    for line in lines:
        row = json.loads(line)
        if not isinstance(row, dict):
            raise ValueError("invalid kernel record")
        message = row.get("MESSAGE")
        if not isinstance(message, str):
            raise ValueError("invalid kernel message")
        raw_time = row["__REALTIME_TIMESTAMP"]
        if not isinstance(raw_time, str) or not re.fullmatch(r"[0-9]{1,20}", raw_time):
            raise ValueError("invalid kernel timestamp")
        timestamp = int(raw_time) // 1000
        if not at - WINDOW_MS <= timestamp <= at:
            continue
        for code, pattern in PATTERNS.items():
            if re.search(pattern, message, re.IGNORECASE):
                item = groups.setdefault(code, dict(code=code, count=0, first_seen_ms=timestamp, last_seen_ms=timestamp))
                item["count"] += 1
                item["first_seen_ms"] = min(item["first_seen_ms"], timestamp)
                item["last_seen_ms"] = max(item["last_seen_ms"], timestamp)
    return dict(status="available", at_ms=at, window_ms=WINDOW_MS, scope="host_current_boot",
                truncated=len(lines) >= MAX_RECORDS, errors=sorted(groups.values(), key=lambda item: item["code"]))


class Collector:
    """Cache the independent disk probe so resource samples do not rescan the journal."""
    def __init__(self):
        self.value = None
        self.sampled = None

    def sample(self):
        tick = time.monotonic()
        if self.value is not None and tick - self.sampled < INTERVAL_MS / 1000:
            return self.value
        at = time.time_ns() // 1_000_000
        try:
            self.value = summarize(read_kernel_records(at), at)
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as error:
            code = _failure_code(error)
            self.value = dict(status="unavailable", at_ms=at, errors=[],
                              reason_code=code, reason="Kernel journal observation unavailable", action=ACTIONS[code])
        self.sampled = tick
        return self.value


def evaluate(store, sample, at, settings):
    """Warn on observed errors immediately; unknown evidence never resolves an alert."""
    sampled = sample.get("at_ms")
    fresh = type(sampled) is int and 0 <= at - sampled <= INTERVAL_MS * 3
    previous = store.get("last_disk_health_sample_ms")
    if fresh and sampled == previous:
        return
    known = fresh and sample.get("status") == "available"
    value = sample if fresh else dict(status="stale" if sampled else "not_started", errors=[])
    store.put("disk_health", value)
    code = value.get("reason_code")
    evidence = {"status": value["status"]}
    if not known:
        if not isinstance(code, str) or code not in ACTIONS:
            code = "JOURNAL_UNAVAILABLE"
        evidence.update(reason_code=code, action=ACTIONS[code])
    store.condition("disk-health-observation", "host", "DISK_HEALTH_UNAVAILABLE", not known if sampled else None,
                    at, evidence=evidence,
                    warning_ms=settings["warning_after_secs"] * 1000,
                    critical_ms=settings["critical_after_secs"] * 1000,
                    recovery_ms=settings["recovery_after_secs"] * 1000)
    errors = sample.get("errors", []) if known else []
    store.condition("disk-kernel-errors", "host", "DISK_KERNEL_ERRORS", bool(errors) if known else None,
                    at, evidence={"errors": errors, "window_ms": WINDOW_MS, "scope": "host_current_boot",
                                  "truncated": sample.get("truncated", False),
                                  "action": "Inspect kernel logs and storage path; performance tuning does not repair I/O errors"},
                    warning_ms=0, critical_ms=0, recovery_ms=settings["recovery_after_secs"] * 1000)
    if fresh:
        store.put("last_disk_health_sample_ms", sampled)
