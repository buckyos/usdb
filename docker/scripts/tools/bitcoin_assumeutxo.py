#!/usr/bin/env python3
"""Download a pinned UTXO snapshot and reconcile Bitcoin Core snapshot activation."""

from __future__ import annotations

import argparse
import base64
from contextlib import contextmanager
from dataclasses import asdict, dataclass
import fcntl
import hashlib
import http.client
import json
import math
import os
from pathlib import Path
import queue
import re
import shutil
import signal
import socket
import ssl
import stat
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from assumeutxo_bootstrap import checkpoint_metadata, unsigned
import artifact_signing
from bitcoin_release import UTXO_SIZE, default_trust_path, validate_utxo


SCHEMA = "usdb-bitcoin-assumeutxo:v1"
CHUNK_BYTES = 4 * 1024 * 1024
# Bound dirty pages even when a fast source fills the disk writeback queue.
DOWNLOAD_FLUSH_BYTES = 32 * 1024 * 1024
# Slow but advancing downloads have no attempt-count limit. Only a continuous
# network outage exhausts recovery; explicit up starts a new recovery window.
DOWNLOAD_TIMEOUT_SECS = 60
DOWNLOAD_NO_PROGRESS_SECS = 6 * 60 * 60
DOWNLOAD_RETRY_INITIAL_SECS = 15
DOWNLOAD_RETRY_MAX_SECS = 5 * 60
# A second request can queue behind the same busy Core thread. Let one read
# use the remaining budget, leaving 2s for Docker and 3s for other probes.
STATUS_RPC_BUDGET_SECS = 20


@dataclass(frozen=True)
class Snapshot:
    """Artifact identity; the production CLI only constructs this from the pinned catalog."""
    base_height: int
    base_hash: str
    file_sha256: str
    size_bytes: int
    chain: str = "main"


def pinned_snapshot(env: dict) -> Snapshot:
    if env.get("BTC_NETWORK", "bitcoin") != "bitcoin":
        raise ValueError("Core bootstrap requires BTC_NETWORK=bitcoin")
    base = unsigned(env, "BH_ASSUMEUTXO_BASE_HEIGHT", 935000)
    metadata = checkpoint_metadata(base)
    return Snapshot(base, metadata["base_hash"], metadata["file_sha256"], UTXO_SIZE)


def regular_file(path: Path) -> None:
    """Never replace or follow a non-regular managed file."""
    if path.is_symlink() or (path.exists() and not path.is_file()):
        raise ValueError(f"Expected a regular file: {path}")


def sync_directory(path: Path) -> None:
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def save_json(path: Path, value: dict) -> None:
    regular_file(path)
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, prefix=".bootstrap-", delete=False) as output:
            temporary = Path(output.name)
            json.dump(value, output, indent=2, sort_keys=True)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, path)
        sync_directory(path.parent)
    finally:
        if temporary is not None and temporary.exists():
            temporary.unlink()


@contextmanager
def exclusive_directory(path: Path):
    """Serialize tool-managed download/load requests; Core's datadir lock stays Core-owned."""
    if path.is_symlink():
        raise ValueError("Bootstrap state directory must not be a symlink")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor = os.open(path / ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise ValueError("Bootstrap lock must be a regular file")
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise ValueError("Another bootstrap operation owns this directory") from error
        yield
    finally:
        os.close(descriptor)


class Journal:
    """Persist phase/identity for recovery, never use a journal as chain validation evidence."""
    def __init__(self, path: Path, identity: dict):
        self.path = path
        regular_file(path)
        self.value = json.loads(path.read_text()) if path.exists() else {
            "schema_version": SCHEMA, "identity": identity, "started_at": time.time(), "phase": "new",
        }
        if self.value.get("schema_version") != SCHEMA or self.value.get("identity") != identity:
            raise ValueError("Bootstrap journal identity mismatch; use its original target or a dedicated directory")

    def phase(self, name: str, **details) -> None:
        now = time.time()
        previous = self.value["phase"]
        if previous != name:
            self.value["phase_started_at"] = now
        self.value.update(phase=name, updated_at=now, details=details)
        save_json(self.path, self.value)
        event = dict(phase=name, previous_phase=previous, elapsed_seconds=round(now - self.value["started_at"], 1), **details)
        print("Bitcoin bootstrap progress: " + json.dumps(event, sort_keys=True), file=sys.stderr, flush=True)


def verify_snapshot(path: Path, snapshot: Snapshot, journal: Journal) -> None:
    regular_file(path)
    if not path.is_file() or path.stat().st_size != snapshot.size_bytes:
        raise ValueError("UTXO snapshot file size mismatch")
    digest, processed, last = hashlib.sha256(), 0, time.monotonic()
    journal.phase("verifying_file", bytes=0, total_bytes=snapshot.size_bytes)
    with path.open("rb") as source:
        before = os.fstat(source.fileno())
        while chunk := source.read(CHUNK_BYTES):
            digest.update(chunk)
            processed += len(chunk)
            if time.monotonic() - last >= 10:
                journal.phase("verifying_file", bytes=processed, total_bytes=snapshot.size_bytes)
                last = time.monotonic()
        after = os.fstat(source.fileno())
    current = path.stat()
    if (before.st_size, before.st_mtime_ns, before.st_ctime_ns) != (after.st_size, after.st_mtime_ns, after.st_ctime_ns) or (current.st_dev, current.st_ino) != (after.st_dev, after.st_ino):
        raise ValueError("UTXO snapshot changed during file verification")
    if processed != snapshot.size_bytes or digest.hexdigest() != snapshot.file_sha256:
        raise ValueError("UTXO snapshot SHA-256 mismatch; preserve evidence and replace the invalid file explicitly")
    journal.phase("file_verified", bytes=processed, total_bytes=snapshot.size_bytes)


def source_url(value: str) -> str:
    parsed = urllib.parse.urlsplit(value)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password or parsed.fragment or parsed.query:
        raise ValueError("Snapshot source must be HTTPS without credentials, query or fragment")
    return value


class HttpsRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, newurl):
        source_url(newurl)
        return super().redirect_request(request, fp, code, message, headers, newurl)


class DownloadInterrupted(ValueError):
    """Only transport failures may retry; invalid identities and local IO errors may not."""


class DownloadRetryExhausted(DownloadInterrupted):
    """The bounded no-progress window ended; do not restart it automatically."""


class DownloadRecovery:
    """Track this invocation with monotonic deadlines and persistent display metadata."""
    def __init__(self) -> None:
        self.attempt = self.failures = 0
        self.last_progress = time.monotonic()
        self.last_progress_at = time.time()
        self.error = ""
        self.error_at = None

    def progressed(self) -> None:
        """New bytes reset both the outage timer and consecutive failure backoff."""
        self.last_progress = time.monotonic()
        self.last_progress_at = time.time()
        self.failures = 0

    def details(self) -> dict:
        """Use wall time only for display; clock corrections cannot extend retries."""
        result = dict(attempt=self.attempt, retry_count=max(0, self.attempt - 1),
                      last_progress_at=self.last_progress_at,
                      no_progress_timeout_seconds=DOWNLOAD_NO_PROGRESS_SECS)
        if self.error:
            result.update(last_error=self.error, last_error_at=self.error_at)
        return result

    def remaining(self) -> float:
        return max(0, DOWNLOAD_NO_PROGRESS_SECS - (time.monotonic() - self.last_progress))

    def require_time(self) -> None:
        if self.remaining() <= 0:
            raise DownloadRetryExhausted(
                f"Snapshot download made no progress for {DOWNLOAD_NO_PROGRESS_SECS:g}s; "
                "automatic retry paused; check connectivity, then run usdb-node up to resume")

    def retry_delay(self, error: DownloadInterrupted) -> float:
        self.error, self.error_at = str(error), time.time()
        self.failures += 1
        self.require_time()
        return min(self.remaining(), DOWNLOAD_RETRY_MAX_SECS,
                   DOWNLOAD_RETRY_INITIAL_SECS * 2 ** min(self.failures - 1, 10))


def download_transport_error(error: Exception) -> Exception:
    """Report safe error categories without request URLs or server-controlled text."""
    if isinstance(error, urllib.error.HTTPError):
        retryable = error.code in {408, 429, 500, 502, 503, 504}
        message = f"Snapshot HTTP request failed (status {error.code})"
    else:
        reason = error.reason if isinstance(error, urllib.error.URLError) else error
        retryable = not isinstance(reason, ssl.SSLError) or isinstance(reason, ssl.SSLEOFError)
        if not retryable:
            message = "Snapshot TLS validation or handshake failed"
        else:
            kind = ("timeout" if isinstance(reason, TimeoutError) else
                    "DNS lookup failed" if isinstance(reason, socket.gaierror) else
                    "connection reset" if isinstance(reason, ConnectionResetError) else
                    "connection refused" if isinstance(reason, ConnectionRefusedError) else
                    "connection closed" if isinstance(reason, (ssl.SSLEOFError, http.client.HTTPException)) else
                    "network IO")
            message = f"Snapshot transport interrupted ({kind})"
    return (DownloadInterrupted if retryable else ValueError)(message)


def flush_download(output, start: int, end: int) -> None:
    """Finish writeback before dropping clean cache pages; bytes remain on disk for resume."""
    output.flush()
    os.fsync(output.fileno())
    if end > start and hasattr(os, "posix_fadvise"):
        try:
            os.posix_fadvise(output.fileno(), start, end - start, os.POSIX_FADV_DONTNEED)
        except OSError:
            # Cache advice is optional; fsync and the bounded dirty-byte window are not.
            pass


def download_range(snapshot: Snapshot, part: Path, url: str, journal: Journal, recovery: DownloadRecovery) -> None:
    """Append one strictly checked range; leave durable partial bytes on any failure."""
    offset = part.stat().st_size if part.exists() else 0
    remaining = snapshot.size_bytes - offset
    if not remaining:
        return
    request = urllib.request.Request(url, headers={"Range": f"bytes={offset}-{snapshot.size_bytes - 1}",
                                     "Accept-Encoding": "identity", "User-Agent": artifact_signing.HTTP_USER_AGENT})
    opener = urllib.request.build_opener(HttpsRedirect())
    journal.phase("downloading", bytes=offset, total_bytes=snapshot.size_bytes, **recovery.details())
    try:
        response = opener.open(request, timeout=DOWNLOAD_TIMEOUT_SECS)
    except (OSError, urllib.error.URLError) as error:
        raise download_transport_error(error) from error
    with response:
        source_url(response.url)
        expected_range = f"bytes {offset}-{snapshot.size_bytes - 1}/{snapshot.size_bytes}"
        ranges = response.headers.get_all("Content-Range", [])
        if response.status == 206:
            if ranges != [expected_range]:
                raise ValueError("Snapshot server returned a mismatched Content-Range")
        elif response.status != 200 or offset != 0 or ranges:
            raise ValueError("Snapshot server did not honor the resume range")
        lengths = response.headers.get_all("Content-Length", [])
        if lengths != [str(remaining)] or response.headers.get("Content-Encoding", "identity") != "identity":
            raise ValueError("Snapshot server returned a mismatched length or encoded body")
        with part.open("ab") as output:
            flushed, last = offset, time.monotonic()
            try:
                while offset < snapshot.size_bytes:
                    try:
                        # Consume available bytes promptly. read(n) can discard a slow
                        # partial chunk when a later socket read times out.
                        chunk = response.read1(min(CHUNK_BYTES, snapshot.size_bytes - offset))
                    except (OSError, http.client.HTTPException) as error:
                        raise download_transport_error(error) from error
                    if not chunk:
                        raise DownloadInterrupted("Snapshot download interrupted before the expected end")
                    output.write(chunk)
                    offset += len(chunk)
                    recovery.progressed()
                    if offset - flushed >= DOWNLOAD_FLUSH_BYTES or time.monotonic() - last >= 10:
                        flush_download(output, flushed, offset)
                        flushed = offset
                    if time.monotonic() - last >= 10:
                        journal.phase("downloading", bytes=offset, total_bytes=snapshot.size_bytes,
                                      **recovery.details())
                        last = time.monotonic()
            finally:
                flush_download(output, flushed, offset)


def download_snapshot(snapshot: Snapshot, destination: Path, url: str, *, reserve_bytes: int = 1024**3) -> None:
    """Resume only an identity-bound partial file, and publish only after a full SHA-256 scan."""
    if not destination.is_absolute():
        raise ValueError("Snapshot destination must be an absolute path")
    destination.parent.mkdir(parents=True, exist_ok=True)
    work = destination.with_name(destination.name + ".download")
    with exclusive_directory(work):
        journal = Journal(work / "progress.json", {"snapshot": asdict(snapshot), "destination": str(destination)})
        journal.phase("checking_file")
        regular_file(destination)
        if destination.exists():
            verify_snapshot(destination, snapshot, journal)
            return
        source_url(url)
        part = work / "snapshot.part"
        regular_file(part)
        offset = part.stat().st_size if part.exists() else 0
        if offset > snapshot.size_bytes:
            raise ValueError("Partial UTXO snapshot is larger than its pinned size")
        remaining = snapshot.size_bytes - offset
        if shutil.disk_usage(destination.parent).free < remaining + reserve_bytes:
            raise ValueError("Insufficient snapshot filesystem space for the remaining bytes and reserve")
        recovery = DownloadRecovery()
        try:
            while True:
                recovery.require_time()
                recovery.attempt += 1
                try:
                    download_range(snapshot, part, url, journal, recovery)
                    break
                except DownloadInterrupted as error:
                    delay = recovery.retry_delay(error)
                    journal.phase("download_retry", bytes=part.stat().st_size if part.exists() else 0,
                                  total_bytes=snapshot.size_bytes, **recovery.details(),
                                  retry_delay_seconds=delay, next_retry_at=time.time() + delay,
                                  error=str(error), retryable=True)
                    time.sleep(delay)
            verify_snapshot(part, snapshot, journal)
        except (OSError, ValueError) as error:
            phase = journal.value["phase"]
            # Local IO errors never become network retries; retain errno, not private paths.
            message = f"Snapshot file IO failed (errno {error.errno})" if isinstance(error, OSError) else str(error)
            journal.phase("download_failed", bytes=part.stat().st_size if part.exists() else 0,
                          total_bytes=snapshot.size_bytes, failed_phase=phase,
                          retryable=isinstance(error, DownloadInterrupted), error=message,
                          retry_exhausted=isinstance(error, DownloadRetryExhausted), **recovery.details())
            raise
        if destination.exists() or destination.is_symlink():
            raise ValueError("Snapshot destination appeared during download; refusing to replace it")
        os.replace(part, destination)
        sync_directory(destination.parent)
        journal.phase("file_published", bytes=snapshot.size_bytes, total_bytes=snapshot.size_bytes)


class RpcFailure(Exception):
    """Carry safe failure metadata without endpoints, credentials or server messages."""
    def __init__(self, method: str, code: int | None = None, *, kind: str = "rpc_error"):
        self.method, self.kind = method, kind
        self.code = code if type(code) is int else None
        self.retryable = kind in {"timeout", "connection", "warmup", "service_unavailable"}
        super().__init__(f"Bitcoin RPC {method} failed ({kind}" +
                         (f", code {self.code}" if self.code is not None else "") + ")")

    def diagnostic(self) -> dict:
        """Return additive status fields understood by newer host tools."""
        return dict(method=self.method, kind=self.kind, code=self.code, retryable=self.retryable)


class NoRpcRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, message, headers, newurl):
        return None


class Rpc:
    """Use short read timeouts and an unbounded load request; never follow authenticated redirects."""
    def __init__(self, url: str, *, cookie: Path | None = None, user: str = "", password: str = ""):
        parsed = urllib.parse.urlsplit(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.fragment or parsed.query:
            raise ValueError("Bitcoin RPC URL must be HTTP(S) without credentials, query or fragment")
        if cookie is None and (not user or not password):
            raise ValueError("Bitcoin RPC cookie or user/password authentication is required")
        self.url, self.cookie, self.user, self.password = url, cookie, user, password

    def call(self, method: str, params: list | None = None, *, timeout: float | None = 5):
        try:
            credential = self.cookie.read_text().strip() if self.cookie else f"{self.user}:{self.password}"
            if ":" not in credential or (not self.cookie and (not self.user or not self.password)):
                raise ValueError("Bitcoin RPC authentication is required")
        except (OSError, ValueError) as error:
            raise RpcFailure(method, kind="authentication") from error
        try:
            headers = {"Authorization": "Basic " + base64.b64encode(credential.encode()).decode(), "Content-Type": "application/json"}
            body = json.dumps(dict(jsonrpc="2.0", id="usdb-assumeutxo", method=method, params=params or [])).encode()
            # Core has no redirect responses; bypass ambient proxy configuration for this private RPC.
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRpcRedirect())
            request = urllib.request.Request(self.url, body, headers)
            try:
                response = opener.open(request, timeout=timeout)
            except urllib.error.HTTPError as error:
                if error.code != 500:
                    kind = ("authentication" if error.code in {401, 403} else
                            "service_unavailable" if error.code in {429, 502, 503, 504} else "http_error")
                    raise RpcFailure(method, error.code, kind=kind) from error
                response = error
            with response:
                value = json.load(response)
            if not isinstance(value, dict) or value.get("id") != "usdb-assumeutxo":
                raise RpcFailure(method, kind="invalid_response")
            if value.get("error") is not None:
                error = value["error"]
                code = error.get("code") if isinstance(error, dict) else None
                if type(code) is not int:
                    raise RpcFailure(method, kind="invalid_response")
                raise RpcFailure(method, code, kind="warmup" if code == -28 else "rpc_error")
            return value["result"]
        except RpcFailure:
            raise
        except (OSError, ValueError, KeyError) as error:
            reason = error.reason if isinstance(error, urllib.error.URLError) else error
            kind = ("timeout" if isinstance(reason, TimeoutError) else
                    "tls" if isinstance(reason, ssl.SSLError) else
                    "connection" if isinstance(error, (OSError, urllib.error.URLError)) else "invalid_response")
            raise RpcFailure(method, kind=kind) from error


class StatusRpc:
    """One bounded read-only observation; at most one transient retry across all methods."""
    METHODS = {"getblockchaininfo", "getnetworkinfo", "getchainstates", "getblockhash", "getindexinfo"}

    def __init__(self, rpc: Rpc):
        self.rpc = rpc
        self.started = time.monotonic()
        self.deadline = self.started + STATUS_RPC_BUDGET_SECS
        self.attempts = self.retries = 0
        self.slowest_method = None
        self.slowest_secs = 0.0

    def diagnostic(self) -> dict:
        """Record only counters, durations and the allowlisted slowest method."""
        result = dict(attempts=self.attempts, retries=self.retries,
                      elapsed_ms=round((time.monotonic() - self.started) * 1000),
                      budget_ms=STATUS_RPC_BUDGET_SECS * 1000)
        if self.slowest_method:
            result.update(slowest_method=self.slowest_method, slowest_ms=round(self.slowest_secs * 1000))
        return result

    def _attempt(self, method, params, started, remaining):
        """Time one attempt including failed reads, but exclude retry backoff."""
        try:
            return self.rpc.call(method, params, timeout=remaining)
        finally:
            elapsed = time.monotonic() - started
            if self.slowest_method is None or elapsed > self.slowest_secs:
                self.slowest_method, self.slowest_secs = method, elapsed

    def call(self, method: str, params: list | None = None):
        if method not in self.METHODS:
            raise ValueError("Status probe only permits read-only chain observation methods")
        retry_pending = False
        while True:
            started = time.monotonic()
            remaining = self.deadline - started
            if remaining <= 0:
                raise RpcFailure(method, kind="timeout")
            self.attempts += 1
            if retry_pending:
                self.retries += 1
            try:
                result = self._attempt(method, params, started, remaining)
                if time.monotonic() >= self.deadline:
                    raise RpcFailure(method, kind="timeout")
                return result
            except RpcFailure as error:
                # No retries of writes, authentication/identity failures or malformed responses.
                # Reserve at least one second after backoff, and do not restart the whole probe.
                if not error.retryable or self.retries or self.deadline - time.monotonic() < 1.25:
                    raise
                retry_pending = True
                print(f"Bitcoin status RPC retry scheduled: method={method}, kind={error.kind}, retry=1/1", file=sys.stderr)
                time.sleep(0.25)


def core_status(rpc: Rpc | StatusRpc, snapshot: Snapshot) -> dict:
    """Inspect the active chain, independently reporting snapshot activation and full validation."""
    info = rpc.call("getblockchaininfo")
    if info["chain"] != snapshot.chain or info["pruned"] is not False:
        raise ValueError("Core bootstrap requires the pinned network and prune=0")
    if not isinstance(info.get("bestblockhash"), str) or not re.fullmatch(r"[0-9a-f]{64}", info["bestblockhash"]):
        raise ValueError("Core best block hash is invalid")
    states = rpc.call("getchainstates")
    network = rpc.call("getnetworkinfo")
    if type(network.get("version")) is not int or network["version"] < 310100:
        raise ValueError("Core bootstrap requires Bitcoin Core 31.1 or newer")
    chains = states["chainstates"]
    if not isinstance(chains, list) or not 1 <= len(chains) <= 2:
        raise ValueError("Unexpected Core chainstate layout")
    active = chains[-1]
    for chain in chains:
        if chain.get("snapshot_blockhash") not in (None, snapshot.base_hash):
            raise ValueError("Core has a different AssumeUTXO baseline")
    if type(active.get("blocks")) is not int or type(active.get("validated")) is not bool:
        raise ValueError("Core chainstate height or validation flag is invalid")
    if not active["validated"] and active.get("snapshot_blockhash") != snapshot.base_hash:
        raise ValueError("Unvalidated Core chainstate has no matching snapshot baseline")
    report = dict(schema_version=SCHEMA, rpc_available=True, bootstrap_ready=False,
                  headers=states["headers"], active_height=active["blocks"],
                  snapshot_active=active.get("snapshot_blockhash") == snapshot.base_hash,
                  history_validated=active["validated"] and active["blocks"] >= snapshot.base_height,
                  active_validated=active["validated"], chainstates=chains,
                  background_height=chains[0].get("blocks") if len(chains) == 2 else None,
                  phase="waiting_for_headers")
    if info["bestblockhash"] != active["bestblockhash"]:
        report["phase"] = "chain_changed_during_probe"
        return report
    # Only reuse the time for this exact tip, and the peer count from this
    # observation. Nothing from an earlier probe may satisfy a readiness gate.
    if type(info.get("time")) is int:
        report["tip_time"] = info["time"]
    if type(network.get("connections")) is int:
        report["connections"] = network["connections"]
    if active["blocks"] >= snapshot.base_height:
        if rpc.call("getblockhash", [snapshot.base_height]) != snapshot.base_hash:
            raise ValueError("Core canonical baseline hash mismatch")
        report.update(bootstrap_ready=True, phase="snapshot_active" if report["snapshot_active"] else "fully_validated_chain")
    return report


def loading(rpc: Rpc) -> bool:
    commands = rpc.call("getrpcinfo")["active_commands"]
    if not isinstance(commands, list):
        raise ValueError("Core active_commands must be an array")
    return any(command.get("method") == "loadtxoutset" for command in commands)


def tip_status(rpc: Rpc | StatusRpc, snapshot: Snapshot, env: dict) -> dict:
    """Foreground readiness does not depend on background validation or txindex."""
    report = core_status(rpc, snapshot)
    report["tip_ready"] = False
    minimum = unsigned(env, "BTC_MIN_READY_HEIGHT", snapshot.base_height)
    if not report["bootstrap_ready"] or report["active_height"] < minimum:
        return report
    origin_hash = env.get("BH_ASSUMEUTXO_ORIGIN_BLOCK_HASH", "")
    if origin_hash and rpc.call("getblockhash", [minimum]) != origin_hash:
        raise ValueError("Core canonical USDB origin hash mismatch")
    if type(report.get("tip_time")) is not int:
        raise RpcFailure("getblockchaininfo", kind="invalid_response")
    if type(report.get("connections")) is not int or report["connections"] < 0:
        raise RpcFailure("getnetworkinfo", kind="invalid_response")
    age = int(time.time()) - report["tip_time"]
    max_age = unsigned(env, "BTC_MAX_TIP_AGE_SECS", 7200, minimum=1)
    min_peers = unsigned(env, "BTC_MIN_CONNECTIONS", 1)
    report.update(tip_age_seconds=age,
                  tip_ready=report["active_height"] >= report["headers"] and -7200 <= age <= max_age and report["connections"] >= min_peers)
    report["indexes_ready"] = True
    if env.get("BTC_TXINDEX") == "1":
        try:
            indexes = rpc.call("getindexinfo")
        except RpcFailure as error:
            # An optional index observation must not revoke foreground readiness.
            report.update(indexes_ready=False, index_observation_error=error.diagnostic())
            return report
        index = indexes.get("txindex", {}) if isinstance(indexes, dict) else {}
        if not isinstance(index, dict):
            index = {}
        indexed = index.get("best_block_height")
        report["indexes_ready"] = (index.get("synced") is True and type(indexed) is int
                                   and indexed >= report["active_height"])
        report["txindex_height"] = indexed
    return report


def resolve_distribution(mode: str, url: str, manifest_url: str, manifest_file: Path | None, trust: Path) -> tuple[str, dict | None]:
    """Select trust before any load RPC; a signature may never change the pinned snapshot."""
    if mode == "pinned":
        if manifest_url or manifest_file:
            raise ValueError("Manifest inputs require BTC_ASSUMEUTXO_DISTRIBUTION_MODE=usdb-signed")
        return url, None
    if mode != "usdb-signed":
        raise ValueError("UTXO distribution mode must be pinned or usdb-signed")
    manifest = artifact_signing.load_manifest(url=manifest_url, path=manifest_file, trust_path=trust, artifact_type="bitcoin-assumeutxo")
    validate_utxo(manifest)
    if not url and manifest_url:
        url = urllib.parse.urljoin(manifest_url, manifest["file"]["name"])
    # URL overrides support mirrors of the same authenticated bytes, not other identities.
    if url:
        source_url(url)
    provenance = dict(mode=mode, signing_key_id=manifest["signing_key_id"],
                      manifest_sha256=hashlib.sha256(artifact_signing.canonical(manifest)).hexdigest(),
                      trusted_keys_sha256=hashlib.sha256(artifact_signing.read_small(trust)).hexdigest())
    return url, provenance


def activate(snapshot: Snapshot, source: Path, rpc: Rpc, state_dir: Path, *, url: str = "",
             poll_seconds: float = 5, wait_seconds: float = 0, retry_interrupted: bool = False,
             reserve_bytes: int = 1024**3, distribution: dict | None = None,
             ensure_snapshot_file: bool = False, reuse_active_snapshot_file: bool = False) -> dict:
    """Reconcile before every load; uncertain requests require observation or explicit recovery."""
    if not source.is_absolute() or not state_dir.is_absolute() or state_dir == Path("/") or not math.isfinite(poll_seconds) or not math.isfinite(wait_seconds) or poll_seconds <= 0 or wait_seconds < 0:
        raise ValueError("Invalid source path or bootstrap wait intervals")
    if reuse_active_snapshot_file and not ensure_snapshot_file:
        raise ValueError("Active snapshot file reuse requires downstream file preparation")
    identity = dict(snapshot=asdict(snapshot), source=str(source), rpc_target_sha256=hashlib.sha256(rpc.url.encode()).hexdigest())
    with exclusive_directory(state_dir):
        journal = Journal(state_dir / "activation.json", identity)
        if distribution is not None:
            journal.value["distribution"] = distribution
        uncertain = journal.value["phase"] in {"load_requested", "loading", "load_uncertain"}
        deadline = time.monotonic() + wait_seconds if wait_seconds else None
        prepared, requested = False, False
        result_queue = queue.Queue()
        load_result = None

        def load():
            try:
                result_queue.put((True, rpc.call("loadtxoutset", [str(source)], timeout=None)))
            except Exception as error:
                result_queue.put((False, error))

        while True:
            if deadline is not None and time.monotonic() >= deadline:
                raise ValueError("Bootstrap observation deadline reached; Core load may still be running; rerun to reconcile")
            try:
                report = core_status(rpc, snapshot)
                if ensure_snapshot_file and not prepared:
                    # Core authenticates the live baseline. Native BH independently
                    # verifies both source hashes if it still needs to import; sealed
                    # BH databases never reopen the source. Do not rescan it here.
                    reuse = reuse_active_snapshot_file and report["bootstrap_ready"]
                    if reuse:
                        regular_file(source)
                        reuse = source.is_file()
                        if reuse and source.stat().st_size != snapshot.size_bytes:
                            raise ValueError("UTXO snapshot file size mismatch")
                    if reuse:
                        report["snapshot_file_reused"] = True
                    else:
                        download_snapshot(snapshot, source, url, reserve_bytes=reserve_bytes)
                    prepared = True
                if report["bootstrap_ready"]:
                    journal.phase(report["phase"], report=report)
                    return report
                if not result_queue.empty():
                    succeeded, load_result = result_queue.get_nowait()
                    if not succeeded:
                        uncertain = not isinstance(load_result, RpcFailure) or load_result.code is None
                        journal.phase("load_uncertain" if uncertain else "load_failed")
                        raise ValueError(str(load_result))
                    if not isinstance(load_result, dict) or load_result.get("base_height") != snapshot.base_height or load_result.get("tip_hash") != snapshot.base_hash:
                        journal.phase("load_uncertain")
                        raise ValueError("Core load result identity mismatch")
                if loading(rpc):
                    uncertain = True
                    journal.phase("loading", report=report)
                elif requested:
                    # Never send another request while our unbounded call is pending or its result is being reconciled.
                    journal.phase("load_requested", report=report)
                elif uncertain and not retry_interrupted:
                    journal.phase("load_uncertain", report=report)
                    raise ValueError("Previous load outcome is uncertain and no active load is visible; inspect Core, then use --retry-interrupted-load to retry explicitly")
                elif report["phase"] == "chain_changed_during_probe":
                    journal.phase(report["phase"], report=report)
                elif not prepared:
                    download_snapshot(snapshot, source, url, reserve_bytes=reserve_bytes)
                    prepared = True
                    continue
                else:
                    try:
                        header = rpc.call("getblockheader", [snapshot.base_hash])
                    except RpcFailure as error:
                        if error.code != -5:
                            raise
                        header = None
                    if header is None:
                        journal.phase("waiting_for_headers", report=report)
                    elif header.get("hash") != snapshot.base_hash or header.get("height") != snapshot.base_height:
                        raise ValueError("Core baseline header identity mismatch")
                    else:
                        # This fsync happens before sending the only mutating RPC in this operation.
                        journal.phase("load_requested", report=report)
                        requested = True
                        threading.Thread(target=load, daemon=True).start()
            except RpcFailure as error:
                if error.code not in (None, -28, 503):
                    raise ValueError(str(error)) from error
                # Preserve the uncertain phase across RPC warmup/flush timeouts.
                journal.phase("load_requested" if requested or uncertain else "waiting_for_rpc", rpc_available=False, error=str(error))
            time.sleep(poll_seconds)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["download", "bootstrap", "status"])
    parser.add_argument("--snapshot-file", type=Path, default=os.environ.get("BTC_ASSUMEUTXO_SNAPSHOT_FILE"))
    parser.add_argument("--source-url", default=os.environ.get("BTC_ASSUMEUTXO_SOURCE_URL", ""))
    parser.add_argument("--distribution-mode", choices=("pinned", "usdb-signed"), default=os.environ.get("BTC_ASSUMEUTXO_DISTRIBUTION_MODE", "pinned"))
    parser.add_argument("--manifest-url", default=os.environ.get("BTC_ASSUMEUTXO_MANIFEST_URL", ""))
    parser.add_argument("--manifest-file", type=Path, default=os.environ.get("BTC_ASSUMEUTXO_MANIFEST_FILE") or None,
                        help="Local manifest for offline signature verification; detached signature is <manifest>.sig")
    parser.add_argument("--trusted-keys", type=Path, default=os.environ.get("BTC_ARTIFACT_TRUSTED_KEYS_FILE") or default_trust_path())
    parser.add_argument("--state-dir", type=Path, default=os.environ.get("BTC_ASSUMEUTXO_STATE_DIR", "/data/assumeutxo-state"))
    parser.add_argument("--rpc-url", default=os.environ.get("BTC_RPC_URL", "http://127.0.0.1:8332"))
    parser.add_argument("--cookie-file", type=Path, default=os.environ.get("BTC_COOKIE_FILE"))
    parser.add_argument("--poll-seconds", type=float, default=5)
    parser.add_argument("--wait-seconds", type=float, default=0, help="0 observes indefinitely; a timeout never cancels Core's import")
    parser.add_argument("--reserve-bytes", type=int, default=1024**3, help="Additional free bytes to retain on the artifact filesystem; not a full-node capacity estimate")
    parser.add_argument("--retry-interrupted-load", action="store_true", default=os.environ.get("BTC_ASSUMEUTXO_RETRY_INTERRUPTED_LOAD") == "1",
                        help="After inspecting Core, allow a new load if an earlier request has no known outcome and no active load is visible")
    parser.add_argument("--require-tip", action="store_true", help="For status: require foreground tip, peers, age and canonical USDB origin; do not wait for background validation")
    parser.add_argument("--ensure-snapshot-file", action="store_true", help="Prepare the raw file for BH even when Core already has a usable chain")
    parser.add_argument("--reuse-active-snapshot-file", action="store_true",
                        help="With --ensure-snapshot-file, skip rescanning an existing file after Core confirms the baseline; downstream consumers must verify their own imports")
    args = parser.parse_args()
    probe = None
    try:
        snapshot = pinned_snapshot(os.environ)
        if args.reserve_bytes < 0:
            raise ValueError("Download reserve must not be negative")
        if args.reuse_active_snapshot_file and (args.command != "bootstrap" or not args.ensure_snapshot_file):
            raise ValueError("--reuse-active-snapshot-file requires bootstrap --ensure-snapshot-file")
        if args.command != "status" and args.snapshot_file is None:
            raise ValueError("BTC_ASSUMEUTXO_SNAPSHOT_FILE or --snapshot-file is required")
        distribution = None
        if args.command != "status":
            args.source_url, distribution = resolve_distribution(args.distribution_mode, args.source_url, args.manifest_url, args.manifest_file, args.trusted_keys)
        if args.command == "download":
            download_snapshot(snapshot, args.snapshot_file, args.source_url, reserve_bytes=args.reserve_bytes)
            print(json.dumps(dict(schema_version=SCHEMA, phase="file_verified", snapshot=asdict(snapshot), distribution=distribution)))
        else:
            password = os.environ.get("BTC_RPC_PASSWORD", "")
            if os.environ.get("BTC_RPC_PASSWORD_FILE"):
                password = Path(os.environ["BTC_RPC_PASSWORD_FILE"]).read_text().strip()
            rpc = Rpc(args.rpc_url, cookie=args.cookie_file, user=os.environ.get("BTC_RPC_USER", ""), password=password)
            if args.command == "status":
                probe = StatusRpc(rpc)
                report = tip_status(probe, snapshot, os.environ) if args.require_tip else core_status(probe, snapshot)
                report["rpc_probe"] = probe.diagnostic()
            else:
                report = activate(snapshot, args.snapshot_file, rpc, args.state_dir, url=args.source_url,
                                  poll_seconds=args.poll_seconds, wait_seconds=args.wait_seconds,
                                  retry_interrupted=args.retry_interrupted_load, reserve_bytes=args.reserve_bytes, distribution=distribution,
                                  ensure_snapshot_file=args.ensure_snapshot_file,
                                  reuse_active_snapshot_file=args.reuse_active_snapshot_file)
            print(json.dumps(report, sort_keys=True))
            ready = report.get("tip_ready", False) if args.require_tip else report["bootstrap_ready"]
            return 0 if ready else 1
    except (OSError, ValueError, KeyError, TypeError, RpcFailure) as error:
        if args.command == "status":
            report = dict(schema_version=SCHEMA, bootstrap_ready=False, tip_ready=False, error=str(error),
                          error_kind="rpc_unavailable" if isinstance(error, RpcFailure) else "identity_or_configuration")
            if isinstance(error, RpcFailure):
                report.update(rpc_available=False, rpc_failure=error.diagnostic())
            if probe is not None:
                report["rpc_probe"] = probe.diagnostic()
            print(json.dumps(report))
        else:
            print(f"Bitcoin bootstrap failed: {error}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("Bitcoin bootstrap observer stopped; Core may still be importing. Rerun to reconcile.", file=sys.stderr)
        return 130
    return 0


if __name__ == "__main__":
    def interrupt(_signum, _frame):
        raise KeyboardInterrupt
    signal.signal(signal.SIGTERM, interrupt)
    raise SystemExit(main())
