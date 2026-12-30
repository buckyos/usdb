#!/usr/bin/env python3

from __future__ import annotations

import copy
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


MODULE_PATH = Path(__file__).with_name("release_notes.py")
SPEC = importlib.util.spec_from_file_location("release_notes", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
RELEASE_NOTES = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = RELEASE_NOTES
SPEC.loader.exec_module(RELEASE_NOTES)


class ReleaseNotesTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory(prefix="usdb-release-notes-test-")
        self.root = Path(self.temp_dir.name)

    def tearDown(self) -> None:
        self.temp_dir.cleanup()

    @staticmethod
    def fragment(change_id: str = "release-notes-v1") -> dict:
        return {
            "schema_version": "usdb-change-fragment:v1",
            "change_id": change_id,
            "type": "added",
            "scopes": ["release", "documentation"],
            "summary": "Generate structured cross-repository release notes",
            "details": [
                "Collect immutable revision ranges and structured change fragments.",
                "Report compatibility impact and unclassified commits before publication.",
            ],
            "operator_actions": [],
            "compatibility": {
                "network_reset": False,
                "data_rebuild": False,
                "config_change": False,
                "restart_required": False,
            },
            "references": [],
        }

    def init_repository(self, name: str) -> tuple[Path, str]:
        path = self.root / name
        path.mkdir()
        self.git(path, "init", "-q")
        self.git(path, "config", "user.email", "release-test@example.invalid")
        self.git(path, "config", "user.name", "Release Test")
        (path / "README.md").write_text(f"{name}\n", encoding="utf-8")
        self.git(path, "add", "README.md")
        self.git(path, "commit", "-q", "-m", "Initialize repository")
        return path, self.git(path, "rev-parse", "HEAD").strip()

    @staticmethod
    def git(path: Path, *arguments: str) -> str:
        environment = os.environ.copy()
        environment.update(
            {
                "GIT_AUTHOR_DATE": "2026-09-03T00:00:00Z",
                "GIT_COMMITTER_DATE": "2026-09-03T00:00:00Z",
            }
        )
        result = subprocess.run(
            ["git", "-C", str(path), *arguments],
            check=True,
            stdout=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            env=environment,
        )
        return result.stdout

    def write_fragment(self, repository: Path, value: dict) -> Path:
        path = repository / ".release-notes/fragments" / f"{value['change_id']}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        return path

    @staticmethod
    def manifest(release_id: str, revisions: dict[str, str], suffix: str) -> dict:
        return {
            "release_id": release_id,
            "network_bundle": {
                "bundle_id": "usdb-testnet-v0",
                "network_json_sha256": "1" * 64,
                "chain_id": 202608250,
                "network_id": 202608250,
                "genesis_sha256": "2" * 64,
                "genesis_block_hash": "0x" + "3" * 64,
                "btc_network_id": "btc-mainnet",
                "btc_index_origin_height": 963800,
                "btc_activation_registry_id": "4" * 64,
                "snapshot_trusted_keys_sha256": "5" * 64,
            },
            "runtime_compatibility": {
                "compatibility_id": "6" * 64,
                "data_layout_version": "usdb-node-data-layout:v2",
            },
            "images": {
                "usdb_services": {"reference": f"services-{suffix}"},
                "usdb_chain": {"reference": f"chain-{suffix}"},
                "bitcoin_core": {"reference": f"bitcoin-{suffix}"},
            },
            "snapshot": {
                "status": "available",
                "snapshot_release_id": "snapshot-1",
                "height": 963800,
                "record": {"sha256": "7" * 64},
            },
            "qualification": {"level": "fast"},
            "compatibility_lock": {"sha256": "8" * 64},
            "repositories": {
                "usdb": {"repository": "buckyos/usdb", "revision": revisions["usdb"]},
                "go_ethereum": {"repository": "buckyos/go-ethereum", "revision": revisions["go_ethereum"]},
                "source_dao": {"repository": "buckyos/SourceDAO", "revision": revisions["source_dao"]},
            },
        }

    def write_manifest(self, name: str, value: dict) -> Path:
        path = self.root / name
        path.write_bytes(RELEASE_NOTES.canonical_json(value))
        return path

    def repository_fixture(self) -> tuple[list, Path, Path]:
        repositories = {}
        slugs = {
            "usdb": "buckyos/usdb",
            "go_ethereum": "buckyos/go-ethereum",
            "source_dao": "buckyos/SourceDAO",
        }
        for key in sorted(slugs):
            path, previous = self.init_repository(key)
            if key == "usdb":
                fragment_path = self.write_fragment(path, self.fragment())
                second_fragment_path = self.write_fragment(
                    path, self.fragment("release-notes-multi-trailer")
                )
                self.git(
                    path,
                    "add",
                    str(fragment_path.relative_to(path)),
                    str(second_fragment_path.relative_to(path)),
                )
                self.git(
                    path,
                    "commit",
                    "-q",
                    "-m",
                    "Add release notes model",
                    "-m",
                    "Release-Note: release-notes-v1",
                    "-m",
                    "Release-Note: release-notes-multi-trailer",
                )
            elif key == "go_ethereum":
                (path / "change.txt").write_text("changed\n", encoding="utf-8")
                self.git(path, "add", "change.txt")
                self.git(path, "commit", "-q", "-m", "Change chain implementation")
            current = self.git(path, "rev-parse", "HEAD").strip()
            repositories[key] = (path, previous, current)
        previous_revisions = {key: value[1] for key, value in repositories.items()}
        current_revisions = {key: value[2] for key, value in repositories.items()}
        previous_manifest = self.write_manifest(
            "previous-manifest.json",
            self.manifest("usdb-testnet-v0-r11", previous_revisions, "old"),
        )
        current_manifest = self.write_manifest(
            "current-manifest.json",
            self.manifest("usdb-testnet-v0-r12", current_revisions, "new"),
        )
        specs = [
            RELEASE_NOTES.RepositorySpec(key, slugs[key], value[0], value[1], value[2])
            for key, value in repositories.items()
        ]
        return specs, previous_manifest, current_manifest

    def test_fragment_validation_rejects_duplicate_json_keys(self) -> None:
        duplicate = b'{"schema_version":"usdb-change-fragment:v1","change_id":"a","change_id":"b"}'
        with self.assertRaisesRegex(ValueError, "duplicate JSON key: change_id"):
            RELEASE_NOTES.load_json_bytes(duplicate, "duplicate.json")

    def test_fragment_directory_requires_file_name_to_match_change_id(self) -> None:
        repository, _ = self.init_repository("fragment-name")
        path = self.write_fragment(repository, self.fragment("correct-name"))
        path.rename(path.with_name("wrong-name.json"))
        with self.assertRaisesRegex(ValueError, "file name must equal change_id"):
            RELEASE_NOTES.validate_fragment_directory(repository)

    def test_fragment_rejects_redundant_network_reset_and_rebuild(self) -> None:
        fragment = self.fragment()
        fragment["compatibility"]["network_reset"] = True
        fragment["compatibility"]["data_rebuild"] = True
        with self.assertRaisesRegex(ValueError, "data_rebuild is redundant"):
            RELEASE_NOTES.validate_fragment(fragment, "fragment")

    def test_generate_collects_fragments_ranges_and_coverage(self) -> None:
        specs, previous_manifest, current_manifest = self.repository_fixture()
        result = RELEASE_NOTES.build_release_changes(
            release_id="usdb-testnet-v0-r12",
            manifest_path=current_manifest,
            previous_manifest_path=previous_manifest,
            repositories=specs,
        )
        self.assertEqual("usdb-release-changes:v2", result["schema_version"])
        self.assertEqual(
            ["release-notes-multi-trailer", "release-notes-v1"],
            [item["change_id"] for item in result["changes"]],
        )
        self.assertEqual("restart_required", result["compatibility"]["classification"])
        self.assertEqual(1, result["repositories"]["usdb"]["coverage"]["classified"])
        self.assertEqual(
            ["release-notes-v1", "release-notes-multi-trailer"],
            result["repositories"]["usdb"]["commits"][0]["release_notes"],
        )
        self.assertEqual(1, result["repositories"]["go_ethereum"]["coverage"]["unclassified"])
        markdown = RELEASE_NOTES.render_markdown(result)
        self.assertIn("## Changes Since usdb-testnet-v0-r11", markdown)
        self.assertIn("Upgrade classification: `restart_required`", markdown)
        self.assertIn("Change chain implementation", markdown)
        self.assertIn("`Release-Note: release-notes-v1`", markdown)
        self.assertIn("`Release-Note: release-notes-multi-trailer`", markdown)
        output = self.root / "release-changes.json"
        output.write_bytes(RELEASE_NOTES.canonical_json(result))
        RELEASE_NOTES.validate_release_changes(RELEASE_NOTES.load_json(output), current_manifest, "usdb-testnet-v0-r12")

    def audit(self, path: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-B", str(MODULE_PATH), "audit-fragments", *arguments],
            cwd=path, text=True, capture_output=True,
        )

    def test_range_audit_reports_gaps_without_enforcing_coverage(self) -> None:
        repository, base = self.init_repository("usdb")
        self.git(repository, "commit", "-q", "--allow-empty", "-m", "Missing trailer")
        self.write_fragment(repository, self.fragment("present"))
        self.git(repository, "add", ".release-notes")
        self.git(repository, "commit", "-q", "-m", "Partial coverage", "-m",
                 "Release-Note: present\nRelease-Note: outside-range")
        self.git(repository, "commit", "-q", "--allow-empty", "-m", "Maintenance",
                 "-m", "Release-Note: none")
        head = self.git(repository, "rev-parse", "HEAD").strip()
        self.write_fragment(repository, self.fragment("outside-range"))
        result = self.audit(repository, "--range", base, head)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("0 classified, 1 exempt, 2 unclassified", result.stdout)
        self.assertIn("missing Release-Note trailer", result.stdout)
        self.assertIn('no matching fragment in range for ["outside-range"]', result.stdout)
        self.assertIn("Fragment: present", result.stdout)
        self.assertNotIn("Fragment: outside-range", result.stdout)
        self.assertNotEqual(self.audit(repository, "--range", head, base).returncode, 0)

    def test_workspace_review_uses_tagged_lock_and_cross_repo_ids(self) -> None:
        usdb, base = self.init_repository("usdb")
        go, _ = self.init_repository("go-ethereum")
        source, source_base = self.init_repository("SourceDAO")
        tag = "usdb-testnet-v1-r28"
        self.git(usdb, "tag", "-a", tag, "-m", "USDB baseline")
        lock = go / "scripts/usdb/ci-revisions.json"
        lock.parent.mkdir(parents=True)
        lock.write_text(json.dumps({
            "schema_version": "usdb-ci-revisions:v2",
            "coordinator": {"directory": "go-ethereum", "repository": "buckyos/go-ethereum"},
            "dependencies": {
                "usdb": {"directory": "usdb", "repository": "buckyos/usdb", "revision": base},
                "source_dao": {"directory": "SourceDAO", "repository": "buckyos/SourceDAO",
                               "revision": source_base},
            },
            "toolchains": {},
        }), encoding="utf-8")
        self.git(go, "add", "scripts")
        self.git(go, "commit", "-q", "-m", "Pin previous inputs")
        self.git(go, "tag", "-a", tag, "-m", "Go baseline")
        lock.write_text("uncommitted lock", encoding="utf-8")
        self.write_fragment(usdb, self.fragment("shared"))
        self.git(usdb, "add", ".release-notes")
        self.git(usdb, "commit", "-q", "-m", "Document behavior", "-m", "Release-Note: shared")
        self.git(source, "commit", "-q", "--allow-empty", "-m", "Use shared contract",
                 "-m", "Release-Note: shared")
        result = self.audit(usdb, "--since-release", tag)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("buckyos/go-ethereum has uncommitted changes", result.stdout)
        self.assertIn("buckyos/SourceDAO " + source_base[:12], result.stdout)
        self.assertEqual(result.stdout.count("1 classified, 0 exempt, 0 unclassified"), 2)
        self.assertEqual(result.stdout.count("Fragment: shared"), 1)
        self.write_fragment(source, self.fragment("shared"))
        self.git(source, "add", ".release-notes")
        self.git(source, "commit", "-q", "-m", "Duplicate shared fragment")
        duplicate = self.audit(usdb, "--since-release", tag)
        self.assertNotEqual(duplicate.returncode, 0)
        self.assertIn("unique across repositories", duplicate.stderr)

    def test_generate_normalizes_historical_commit_subjects(self) -> None:
        specs, previous_manifest, current_manifest = self.repository_fixture()
        go_spec = next(spec for spec in specs if spec.key == "go_ethereum")
        cases = [
            (" use ethreact.Event and ethreact.ReactorEngine", "use ethreact.Event and ethreact.ReactorEngine"),
            ("  historical\t subject  ", "historical subject"),
            ("", "(no subject)"),
            (" \t ", "(no subject)"),
            ("a" * 1000, "a" * 1000),
            ("a" * 1001, "a" * 997 + "..."),
            ("修" * 1001, "修" * 997 + "..."),
        ]
        expected = {}
        for subject, display in cases:
            self.git(
                go_spec.path, "commit", "--allow-empty", "--allow-empty-message",
                "--cleanup=verbatim", "-q", "-m", subject,
            )
            revision = self.git(go_spec.path, "rev-parse", "HEAD").strip()
            expected[revision] = display
        current_revision = self.git(go_spec.path, "rev-parse", "HEAD").strip()
        manifest = RELEASE_NOTES.load_json(current_manifest)
        manifest["repositories"]["go_ethereum"]["revision"] = current_revision
        current_manifest.write_bytes(RELEASE_NOTES.canonical_json(manifest))

        for initial in (True, False):
            with self.subTest(initial=initial):
                selected = [
                    RELEASE_NOTES.RepositorySpec(
                        spec.key, spec.slug, spec.path,
                        None if initial else spec.previous_revision,
                        current_revision if spec.key == "go_ethereum" else spec.current_revision,
                    )
                    for spec in specs
                ]
                result = RELEASE_NOTES.build_release_changes(
                    release_id="usdb-testnet-v0-r12",
                    manifest_path=current_manifest,
                    previous_manifest_path=None if initial else previous_manifest,
                    repositories=selected,
                )
                RELEASE_NOTES.validate_release_changes(
                    result, current_manifest, "usdb-testnet-v0-r12"
                )
                repository = result["repositories"]["go_ethereum"]
                self.assertEqual(len(cases) + (2 if initial else 1), repository["commit_count"])
                self.assertEqual(repository["commit_count"], repository["coverage"]["unclassified"])
                by_revision = {commit["revision"]: commit for commit in repository["commits"]}
                for revision, display in expected.items():
                    self.assertEqual(display, by_revision[revision]["subject"])
                    self.assertEqual([], by_revision[revision]["release_notes"])
                self.assertIn("(no subject)", RELEASE_NOTES.render_markdown(result))

    def test_release_validation_still_rejects_invalid_display_subjects(self) -> None:
        specs, previous_manifest, current_manifest = self.repository_fixture()
        result = RELEASE_NOTES.build_release_changes(
            release_id="usdb-testnet-v0-r12",
            manifest_path=current_manifest,
            previous_manifest_path=previous_manifest,
            repositories=specs,
        )
        for subject in (" padded ", "", " ", "line\nbreak", "a" * 1001):
            with self.subTest(subject=repr(subject[:30])):
                result["repositories"]["go_ethereum"]["commits"][0]["subject"] = subject
                with self.assertRaisesRegex(ValueError, r"commits\[0\].subject"):
                    RELEASE_NOTES.validate_release_changes(
                        result, current_manifest, "usdb-testnet-v0-r12"
                    )

    def test_public_summary_preserves_actions_and_links_without_commit_inventory(self) -> None:
        specs, previous_manifest, current_manifest = self.repository_fixture()
        result = RELEASE_NOTES.build_release_changes(
            release_id="usdb-testnet-v0-r12", manifest_path=current_manifest,
            previous_manifest_path=previous_manifest, repositories=specs,
        )
        before = RELEASE_NOTES.canonical_json(result)
        full_record = RELEASE_NOTES.render_markdown(result)
        summary = RELEASE_NOTES.render_release_summary(result, "buckyos/usdb")
        self.assertIn("Upgrade classification: `restart_required`", summary)
        self.assertIn("1 commits; 0 classified, 0 exempt, 1 unclassified", summary)
        self.assertIn("/releases/download/usdb-testnet-v0-r12/release-changes.md", summary)
        self.assertIn("/releases/download/usdb-testnet-v0-r12/release-changes.json", summary)
        self.assertNotIn("Change chain implementation", summary)
        self.assertIn("Change chain implementation", full_record)
        self.assertEqual(before, RELEASE_NOTES.canonical_json(result))
        self.assertEqual(full_record, RELEASE_NOTES.render_markdown(result))
        self.assertEqual(summary, RELEASE_NOTES.render_release_summary(result, "buckyos/usdb"))
        with self.assertRaisesRegex(ValueError, "repository slug"):
            RELEASE_NOTES.render_release_summary(result, "buckyos/usdb?wrong")

    def test_public_summary_is_bounded_for_large_initial_history(self) -> None:
        specs, _, current_manifest = self.repository_fixture()
        initial_specs = [
            RELEASE_NOTES.RepositorySpec(spec.key, spec.slug, spec.path, None, spec.current_revision)
            for spec in specs
        ]
        result = RELEASE_NOTES.build_release_changes(
            release_id="usdb-testnet-v0-r12", manifest_path=current_manifest,
            previous_manifest_path=None, repositories=initial_specs,
        )
        repository = result["repositories"]["go_ethereum"]
        repository["commits"] = [
            {"revision": f"{i:040x}", "subject": "Historical subject " + "x" * 900,
             "classification": "unclassified", "release_notes": []}
            for i in range(15000)
        ]
        repository["commit_count"] = 15000
        repository["coverage"] = {"classified": 0, "exempt": 0, "unclassified": 15000}
        RELEASE_NOTES.validate_release_changes(result, current_manifest, "usdb-testnet-v0-r12")
        self.assertGreater(len(RELEASE_NOTES.render_markdown(result)), 125000)
        summary = RELEASE_NOTES.render_release_summary(result, "buckyos/usdb")
        self.assertLessEqual(len(summary), 60000)
        self.assertIn("Changes Since initial release", summary)
        self.assertIn("15000 commits", summary)
        self.assertIn("15000 unclassified", summary)
        self.assertNotIn("Historical subject", summary)
        self.assertEqual(15000, len(repository["commits"]))

    def test_public_summary_bounds_structured_changes_without_partial_action_list(self) -> None:
        specs, previous_manifest, current_manifest = self.repository_fixture()
        result = RELEASE_NOTES.build_release_changes(
            release_id="usdb-testnet-v0-r12", manifest_path=current_manifest,
            previous_manifest_path=previous_manifest, repositories=specs,
        )
        for index in range(200):
            change = copy.deepcopy(result["changes"][0])
            change["change_id"] = f"large-change-{index}"
            change["source_path"] = f".release-notes/fragments/{change['change_id']}.json"
            change["summary"] = f"Change {index}: " + "x" * 130
            change["operator_actions"] = [f"Required action {index}: " + "x" * 900]
            result["changes"].append(change)
        result["compatibility"]["operator_actions"] = sorted(
            {action for change in result["changes"] for action in change["operator_actions"]}
        )
        RELEASE_NOTES.validate_release_changes(result, current_manifest, "usdb-testnet-v0-r12")
        summary = RELEASE_NOTES.render_release_summary(result, "buckyos/usdb")
        self.assertLessEqual(len(summary), 60000)
        self.assertIn("All 200 operator actions", summary)
        self.assertIn("read the complete checklist before deployment", summary)
        self.assertNotIn("Required action 0:", summary)
        self.assertIn("All 202 change summaries", summary)
        self.assertIn("Added: 202", summary)
        self.assertEqual(202, len(result["changes"]))
        # A short required checklist remains inline in full.
        result["compatibility"]["operator_actions"] = ["Back up all chain data before deployment."]
        self.assertIn("Back up all chain data before deployment.",
                      RELEASE_NOTES.render_release_summary(result, "buckyos/usdb"))

    def test_render_summary_cli_validates_candidate_before_rendering(self) -> None:
        specs, previous_manifest, current_manifest = self.repository_fixture()
        result = RELEASE_NOTES.build_release_changes(
            release_id="usdb-testnet-v0-r12", manifest_path=current_manifest,
            previous_manifest_path=previous_manifest, repositories=specs,
        )
        changes = self.root / "release-changes.json"
        changes.write_bytes(RELEASE_NOTES.canonical_json(result))
        command = [sys.executable, str(MODULE_PATH), "render-summary",
                   "--release-id", "usdb-testnet-v0-r12", "--manifest", str(current_manifest),
                   "--changes", str(changes), "--release-repository", "buckyos/usdb"]
        completed = subprocess.run(command, capture_output=True, text=True, check=True)
        self.assertEqual(RELEASE_NOTES.render_release_summary(result, "buckyos/usdb"), completed.stdout)
        result["compatibility"]["classification"] = "in_place"
        changes.write_bytes(RELEASE_NOTES.canonical_json(result))
        failed = subprocess.run(command, capture_output=True, text=True)
        self.assertNotEqual(0, failed.returncode)
        self.assertIn("compatibility classification mismatch", failed.stderr)
        self.assertEqual("", failed.stdout)

    def test_commit_records_reject_duplicate_release_note_trailers(self) -> None:
        repository, previous = self.init_repository("duplicate-trailer")
        self.git(
            repository,
            "commit",
            "--allow-empty",
            "-q",
            "-m",
            "Duplicate trailer",
            "-m",
            "Release-Note: repeated-change",
            "-m",
            "Release-Note: repeated-change",
        )
        current = self.git(repository, "rev-parse", "HEAD").strip()
        spec = RELEASE_NOTES.RepositorySpec(
            "usdb", "buckyos/usdb", repository, previous, current
        )
        with self.assertRaisesRegex(ValueError, "duplicate Release-Note trailers"):
            RELEASE_NOTES._commit_records(spec, {"repeated-change"})

    def test_commit_records_reject_none_mixed_with_change_id(self) -> None:
        repository, previous = self.init_repository("mixed-none-trailer")
        self.git(
            repository,
            "commit",
            "--allow-empty",
            "-q",
            "-m",
            "Mixed trailers",
            "-m",
            "Release-Note: none",
            "-m",
            "Release-Note: real-change",
        )
        current = self.git(repository, "rev-parse", "HEAD").strip()
        spec = RELEASE_NOTES.RepositorySpec(
            "usdb", "buckyos/usdb", repository, previous, current
        )
        with self.assertRaisesRegex(ValueError, "mixes Release-Note: none"):
            RELEASE_NOTES._commit_records(spec, {"real-change"})

    def test_multiple_release_notes_require_every_fragment(self) -> None:
        repository, previous = self.init_repository("unknown-multi-trailer")
        self.git(
            repository,
            "commit",
            "--allow-empty",
            "-q",
            "-m",
            "Partially classified trailers",
            "-m",
            "Release-Note: known-change",
            "-m",
            "Release-Note: unknown-change",
        )
        current = self.git(repository, "rev-parse", "HEAD").strip()
        spec = RELEASE_NOTES.RepositorySpec(
            "usdb", "buckyos/usdb", repository, previous, current
        )
        records = RELEASE_NOTES._commit_records(spec, {"known-change"})
        self.assertEqual("unclassified", records[0]["classification"])

    def test_manifest_identity_change_requires_network_reset(self) -> None:
        specs, previous_manifest, current_manifest = self.repository_fixture()
        current = RELEASE_NOTES.load_json(current_manifest)
        current["network_bundle"]["chain_id"] += 1
        current_manifest.write_bytes(RELEASE_NOTES.canonical_json(current))
        result = RELEASE_NOTES.build_release_changes(
            release_id="usdb-testnet-v0-r12",
            manifest_path=current_manifest,
            previous_manifest_path=previous_manifest,
            repositories=specs,
        )
        self.assertEqual("network_reset", result["compatibility"]["classification"])

    def test_previous_release_must_share_network_lineage(self) -> None:
        specs, previous_manifest, current_manifest = self.repository_fixture()
        previous = RELEASE_NOTES.load_json(previous_manifest)
        previous["release_id"] = "usdb-mainnet-v0-r1"
        previous_manifest.write_bytes(RELEASE_NOTES.canonical_json(previous))
        with self.assertRaisesRegex(ValueError, "another network bundle"):
            RELEASE_NOTES.build_release_changes(
                release_id="usdb-testnet-v0-r12",
                manifest_path=current_manifest,
                previous_manifest_path=previous_manifest,
                repositories=specs,
            )

    def test_release_validation_rejects_coverage_tamper(self) -> None:
        specs, previous_manifest, current_manifest = self.repository_fixture()
        result = RELEASE_NOTES.build_release_changes(
            release_id="usdb-testnet-v0-r12",
            manifest_path=current_manifest,
            previous_manifest_path=previous_manifest,
            repositories=specs,
        )
        result["repositories"]["usdb"]["coverage"]["classified"] = 0
        with self.assertRaisesRegex(ValueError, "coverage mismatch"):
            RELEASE_NOTES.validate_release_changes(
                result, current_manifest, "usdb-testnet-v0-r12"
            )

    def test_release_validation_rejects_trailer_classification_tamper(self) -> None:
        specs, previous_manifest, current_manifest = self.repository_fixture()
        result = RELEASE_NOTES.build_release_changes(
            release_id="usdb-testnet-v0-r12",
            manifest_path=current_manifest,
            previous_manifest_path=previous_manifest,
            repositories=specs,
        )
        result["repositories"]["usdb"]["commits"][0]["release_notes"][1] = (
            "unknown-change"
        )
        with self.assertRaisesRegex(ValueError, "classification does not match"):
            RELEASE_NOTES.validate_release_changes(
                result, current_manifest, "usdb-testnet-v0-r12"
            )

    def test_existing_fragment_is_append_only(self) -> None:
        repository, _ = self.init_repository("append-only")
        path = self.write_fragment(repository, self.fragment("existing-change"))
        self.git(repository, "add", str(path.relative_to(repository)))
        self.git(repository, "commit", "-q", "-m", "Add initial fragment")
        previous_revision = self.git(repository, "rev-parse", "HEAD").strip()
        value = self.fragment("existing-change")
        value["summary"] = "Mutate a previously released fragment"
        self.write_fragment(repository, value)
        self.git(repository, "add", str(path.relative_to(repository)))
        self.git(repository, "commit", "-q", "-m", "Mutate fragment")
        current_revision = self.git(repository, "rev-parse", "HEAD").strip()
        spec = RELEASE_NOTES.RepositorySpec("usdb", "buckyos/usdb", repository, previous_revision, current_revision)
        with self.assertRaisesRegex(ValueError, "append-only"):
            RELEASE_NOTES._fragment_paths_for_range(spec)

    def test_release_workflows_publish_the_change_record(self) -> None:
        repository_root = MODULE_PATH.parents[3]
        candidate = (repository_root / ".github/workflows/usdb-release-candidate.yml").read_text(encoding="utf-8")
        publish = (repository_root / ".github/workflows/usdb-release-publish.yml").read_text(encoding="utf-8")
        self.assertIn("Generate cross-repository release changes", candidate)
        self.assertIn("release-changes.json.sha256", candidate)
        self.assertIn("release_notes.py validate-release", publish)
        self.assertIn("dist/release-changes.md", publish)


if __name__ == "__main__":
    unittest.main()
