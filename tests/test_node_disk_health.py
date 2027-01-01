"""Disk faults stay separate from slow I/O, readiness and missing log permissions."""
import json
from pathlib import Path
import subprocess
import shutil
import sys
import threading
import contextlib
import io
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "docker/scripts/tools"))
import node_disk_health as disk
import node_resource_monitor as resources
import node_monitor
import usdb_node as node
from common.node_monitor import BASE, MonitorFixture


def records(messages, at=BASE):
    return [json.dumps(dict(MESSAGE=message, __REALTIME_TIMESTAMP=str(at * 1000))) for message in messages]


class DiskHealthTests(unittest.TestCase):
    def test_classifies_kernel_errors_without_exporting_raw_messages(self):
        value = disk.summarize(records([
            "ata1.00: SError: { BadCRC } private-path",
            "ata1: hard resetting link",
            "I/O error, dev sda, sector 42 secret",
            "EXT4-fs error (device sda1): PRIVATE",
            "EXT4-fs (sda1): Remounting filesystem read-only",
            "nvme0n1: I/O error, dev nvme0n1",
            "ord: commit elapsed=7200, iowait=100%, password=SECRET",
        ]), BASE)
        self.assertEqual({v["code"]: v["count"] for v in value["errors"]},
                         dict(ata_link_error=2, io_error=2, filesystem_error=1, filesystem_read_only=1))
        self.assertNotIn("secret", json.dumps(value).lower())
        self.assertNotIn("sda", json.dumps(value))
        self.assertEqual(disk.summarize(records(["I/O error"], BASE - disk.WINDOW_MS - 1), BASE)["errors"], [])
        self.assertTrue(disk.summarize(records(["I/O error"] * disk.MAX_RECORDS), BASE)["truncated"])

    def test_cache_and_unavailable_sources_are_not_healthy(self):
        reader = disk.Collector()
        with mock.patch.object(disk, "read_kernel_records", return_value=[]) as read, \
             mock.patch.object(disk.time, "monotonic", side_effect=[0, 10, 61]):
            self.assertEqual(reader.sample()["status"], "available")
            reader.sample()
            self.assertEqual(read.call_count, 1)
            read.side_effect = PermissionError()
            self.assertEqual(reader.sample()["status"], "unavailable")
            self.assertEqual(read.call_count, 2)
        for error, reason in ((FileNotFoundError(), "JOURNAL_MISSING"),
                              (subprocess.TimeoutExpired("journalctl", 3), "JOURNAL_TIMEOUT"),
                              (ValueError(), "JOURNAL_INCOMPLETE"),
                              (disk.JournalError("PRIVATE"), "JOURNAL_UNAVAILABLE")):
            with mock.patch.object(disk, "read_kernel_records", side_effect=error):
                self.assertEqual(disk.Collector().sample()["reason_code"], reason)

    def test_reader_bounds_execution_and_handles_empty_match_permission_and_large_output(self):
        def run(args, **kwargs):
            self.assertEqual(args[0], "journalctl")
            self.assertIn("--boot", args)
            self.assertIn("-k", args)
            self.assertIn("--system", args)
            self.assertNotIn("--kernel", args)
            self.assertTrue(0 < kwargs["timeout"] <= 3)
            if "--grep" not in args:
                self.assertIn("--output-fields=_TRANSPORT", args)
                kwargs["stdout"].write(b'{"_TRANSPORT":"kernel"}')
                return subprocess.CompletedProcess(args, 0)
            self.assertIn(disk.MATCH, args)
            return subprocess.CompletedProcess(args, 1)
        with mock.patch.object(disk.subprocess, "run", side_effect=run):
            self.assertEqual(disk.read_kernel_records(BASE), [])
        def denied(args, **kwargs):
            kwargs["stderr"].write(b"Hint: You are currently not seeing messages from the system.")
            return subprocess.CompletedProcess(args, 0)
        with mock.patch.object(disk.subprocess, "run", side_effect=denied), self.assertRaises(ValueError):
            disk.read_kernel_records(BASE)
        def large(args, **kwargs):
            kwargs["stdout"].write(b"x" * (disk.MAX_OUTPUT + 1))
            return subprocess.CompletedProcess(args, 0)
        with mock.patch.object(disk.subprocess, "run", side_effect=large), self.assertRaises(ValueError):
            disk.read_kernel_records(BASE)

    def test_classifies_journal_failures_without_exposing_stderr_or_partial_data(self):
        for rc, warning, body, code in (
            (1, b"unrecognized option --kernel PRIVATE", b"", "JOURNAL_UNSUPPORTED"),
            (0, b"Hint: You are currently not seeing messages", b"PRIVATE", "JOURNAL_PERMISSION"),
            (1, b"insufficient permissions", b"", "JOURNAL_PERMISSION"),
            (0, b"Truncated PRIVATE", b"", "JOURNAL_INCOMPLETE"),
            (1, b"", b"PRIVATE", "JOURNAL_INCOMPLETE"),
            (1, b"", b"", "JOURNAL_INCOMPLETE"),
            (0, b"", b"", "JOURNAL_INCOMPLETE"),
            (0, b"", b"{PRIVATE}", "JOURNAL_INCOMPLETE"),
            (0, b"", b'{"MESSAGE":"PRIVATE","__REALTIME_TIMESTAMP":true}', "JOURNAL_INCOMPLETE"),
            (0, b"", b"x" * (disk.MAX_OUTPUT + 1), "JOURNAL_OUTPUT_LIMIT"),
        ):
            def run(args, **kwargs):
                kwargs["stdout"].write(body)
                kwargs["stderr"].write(warning)
                return subprocess.CompletedProcess(args, rc)
            with self.subTest(rc=rc, warning=warning), mock.patch.object(disk.subprocess, "run", side_effect=run):
                value = disk.Collector().sample()
                self.assertEqual((value["status"], value["reason_code"]), ("unavailable", code))
                self.assertNotIn("PRIVATE", json.dumps(value))
                with MonitorFixture() as f:
                    disk.evaluate(f.store, value, value["at_ms"], f.settings)
                    evidence = f.store.alerts()[0]["evidence"]
                    self.assertEqual(evidence["reason_code"], code)
                    self.assertEqual(evidence["action"], disk.ACTIONS[code])
                    self.assertNotIn("PRIVATE", json.dumps(evidence))

    def test_empty_visibility_check_shares_timeout_and_positive_match_needs_no_probe(self):
        with mock.patch.object(disk.time, "monotonic", side_effect=[0, 0, 0, 3.01]), \
             mock.patch.object(disk.subprocess, "run", return_value=subprocess.CompletedProcess([], 1)) as run:
            self.assertEqual(disk.Collector().sample()["reason_code"], "JOURNAL_TIMEOUT")
            self.assertEqual(run.call_count, 1)

        def run(args, **kwargs):
            kwargs["stdout"].write(records(["I/O error PRIVATE"])[0].encode())
            return subprocess.CompletedProcess(args, 0)
        with mock.patch.object(disk.subprocess, "run", side_effect=run) as reader:
            self.assertEqual(disk.summarize(disk.read_kernel_records(BASE), BASE)["errors"][0]["code"], "io_error")
            self.assertEqual(reader.call_count, 1)

    @unittest.skipUnless(sys.platform.startswith("linux") and shutil.which("journalctl"), "Linux journalctl required")
    def test_system_journal_smoke(self):
        # Empty CI containers and unprivileged logins cannot prove boot visibility.
        probe = subprocess.run(["journalctl", "--system", "-k", "--boot", "--no-pager", "--output=json",
                                "--output-fields=_TRANSPORT", "--lines", "1"], capture_output=True, timeout=3)
        # Exercise the real parser with a guaranteed empty window, independent
        # of the host's current error volume and any non-text kernel messages.
        with mock.patch.object(disk, "MATCH", r"(?!)"):
            sample = disk.Collector().sample()
        if probe.returncode == 0 and probe.stdout and not probe.stderr:
            self.assertEqual(sample["status"], "available")
            self.assertEqual(sample["errors"], [])
        else:
            self.assertEqual(sample["status"], "unavailable")
            self.assertIn(sample["reason_code"], ("JOURNAL_PERMISSION", "JOURNAL_INCOMPLETE"))

    def test_status_uses_stable_actions_and_omits_unknown_error_counts(self):
        args = node.build_parser().parse_args(["monitor", "status"])
        for code in (*disk.ACTIONS, "PRIVATE"):
            value = dict(enabled=True, running=True, storage="available", notifications={"state": "running"},
                         alerts=[], disk_health=dict(status="unavailable", reason_code=code, action="PRIVATE"))
            with mock.patch.object(node_monitor, "status", return_value=value), \
                    contextlib.redirect_stdout(io.StringIO()) as buffer:
                node_monitor.dispatch(args, None, node)
            text = buffer.getvalue()
            self.assertNotIn("PRIVATE", text)
            self.assertNotIn("error categories", text)
            self.assertIn(disk.ACTIONS.get(code, disk.ACTIONS["JOURNAL_UNAVAILABLE"]), text)

    def test_errors_fire_immediately_deduplicate_and_unknown_does_not_resolve(self):
        with MonitorFixture() as f:
            value = disk.summarize(records(["ata1: hard resetting link"]), BASE)
            resources.evaluate(f.store, {"disk_health": value}, BASE, f.settings)
            alert = next(a for a in f.store.alerts() if a["code"] == "DISK_KERNEL_ERRORS")
            self.assertEqual((alert["state"], alert["severity"]), ("firing", "critical"))
            disk.evaluate(f.store, value, BASE + 1000, f.settings)
            self.assertEqual(sum(v["code"] == "ALERT_FIRING" for v in f.store.events()), 1)
            disk.evaluate(f.store, dict(status="unavailable", at_ms=BASE + 60000), BASE + 60000, f.settings)
            active = next(a for a in f.store.alerts() if a["code"] == "DISK_KERNEL_ERRORS")
            self.assertEqual((active["state"], active["condition"]), ("firing", "unknown"))
            disk.evaluate(f.store, dict(status="unavailable", at_ms=BASE + 120000), BASE + 120000, f.settings)
            self.assertIn("DISK_HEALTH_UNAVAILABLE", [a["code"] for a in f.store.alerts() if a["state"] == "firing"])
            # Only fresh successful empty windows resolve; this is not a hardware repair claim.
            for offset in (180000, 240000):
                disk.evaluate(f.store, disk.summarize([], BASE + offset), BASE + offset, f.settings)
            self.assertFalse(f.store.alerts())

    def test_disk_evidence_survives_a_failed_resource_probe(self):
        import control_plane_resources
        with MonitorFixture() as f:
            stopped = threading.Event()
            sample = disk.summarize(records(["I/O error"]), BASE)
            def failed_probe(*_):
                stopped.set()
                raise OSError("Docker observation failed")
            with mock.patch.object(disk.Collector, "sample", return_value=sample), \
                 mock.patch.object(control_plane_resources.ResourceCollector, "sample", side_effect=failed_probe), \
                 contextlib.redirect_stderr(io.StringIO()):
                observer = resources.ResourceObserver(f.layout, node, stopped, .01, f.settings)
                observer.worker.join(2)
            self.assertFalse(observer.worker.is_alive())
            self.assertEqual(observer.snapshot()["disk_health"], sample)
            self.assertEqual(observer.snapshot()["history"]["state"], "unavailable")

    def test_monitor_summary_marks_retained_disk_observation_stopped_or_stale(self):
        with MonitorFixture() as f:
            f.store.put("disk_health", disk.summarize([], BASE))
            self.assertEqual(node_monitor.summary(f.store, "stopped", at=BASE)["disk_health"]["status"], "stopped")
            self.assertEqual(node_monitor.summary(f.store, "running", at=BASE + 240000)["disk_health"]["status"], "stale")

    def test_stale_sample_cannot_continue_good_or_bad_evidence(self):
        with MonitorFixture() as f:
            sample = disk.summarize(records(["I/O error"]), BASE)
            disk.evaluate(f.store, sample, BASE, f.settings)
            disk.evaluate(f.store, sample, BASE + disk.INTERVAL_MS * 4, f.settings)
            self.assertEqual(f.store.get("disk_health")["status"], "stale")
            active = next(a for a in f.store.alerts() if a["code"] == "DISK_KERNEL_ERRORS")
            self.assertEqual(active["condition"], "unknown")


if __name__ == "__main__":
    unittest.main()
