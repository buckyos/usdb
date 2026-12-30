#!/usr/bin/env python3

from __future__ import annotations

import copy
import importlib.util
import json
import unittest
from pathlib import Path


MODULE_PATH = Path(__file__).with_name("release_candidate_resolver.py")
SPEC = importlib.util.spec_from_file_location("release_candidate_resolver", MODULE_PATH)
assert SPEC is not None and SPEC.loader is not None
RESOLVER = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(RESOLVER)


class ReleaseCandidateResolverTests(unittest.TestCase):
    def setUp(self) -> None:
        self.usdb_revision = "b" * 40
        self.go_revision = "a" * 40
        self.source_dao_revision = "c" * 40
        self.release_id = "usdb-testnet-v0-r1"
        self.lock = {
            "schema_version": "usdb-ci-revisions:v2",
            "coordinator": {
                "repository": "buckyos/go-ethereum",
                "directory": "go-ethereum",
            },
            "dependencies": {
                "usdb": {
                    "repository": "buckyos/usdb",
                    "directory": "usdb",
                    "revision": self.usdb_revision,
                },
                "source_dao": {
                    "repository": "buckyos/SourceDAO",
                    "directory": "SourceDAO",
                    "revision": self.source_dao_revision,
                },
            },
            "toolchains": {},
        }
        self.usdb_runs = self.runs(
            revision=self.usdb_revision,
            run_id=101,
            workflows={
                "buckyos/usdb/.github/workflows/"
                f"usdb-fast.yml@{self.usdb_revision}",
                "buckyos/usdb/.github/workflows/"
                f"usdb-services-image.yml@{self.usdb_revision}",
                "buckyos/usdb/.github/workflows/"
                f"usdb-bitcoin-image.yml@{self.usdb_revision}",
            },
        )
        self.go_runs = self.runs(
            revision=self.go_revision,
            run_id=202,
            workflows={
                "buckyos/go-ethereum/.github/workflows/"
                f"usdb-fast.yml@{self.go_revision}",
                "buckyos/go-ethereum/.github/workflows/"
                f"usdb-chain-image.yml@{self.go_revision}"
            },
        )
        self.source_dao_runs = self.workflow_runs(
            revision=self.source_dao_revision,
            run_id=303,
            workflow=".github/workflows/usdb-fast.yml",
            event="push",
        )
        self.qualification_runs = {"workflow_runs": []}
        self.source_dao_runs["workflow_runs"][0]["referenced_workflows"] = [
            {"path": f"buckyos/SourceDAO/.github/workflows/usdb-tools-image.yml@{self.source_dao_revision}"}
        ]
        self.qualification_level = "fast"

    def runs(self, *, revision: str, run_id: int, workflows: set[str]) -> dict:
        return {
            "workflow_runs": [
                {
                    "id": run_id,
                    "run_attempt": 2,
                    "path": (
                        ".github/workflows/usdb-release-build.yml@refs/tags/"
                        f"{self.release_id}"
                    ),
                    "head_sha": revision,
                    "head_branch": self.release_id,
                    "display_title": f"USDB release {self.release_id}",
                    "event": "push",
                    "status": "completed",
                    "conclusion": "success",
                    "referenced_workflows": [
                        {"path": path, "ref": f"refs/tags/{self.release_id}", "sha": revision}
                        for path in sorted(workflows)
                    ],
                }
            ]
        }

    def workflow_runs(
        self,
        *,
        revision: str,
        run_id: int,
        workflow: str,
        event: str,
    ) -> dict:
        return {
            "workflow_runs": [
                {
                    "id": run_id,
                    "run_attempt": 1,
                    "path": workflow,
                    "head_sha": revision,
                    "event": event,
                    "status": "completed",
                    "conclusion": "success",
                }
            ]
        }

    def resolve(self) -> dict[str, str]:
        return RESOLVER.resolve_candidate(
            compatibility_lock=self.lock,
            usdb_runs=self.usdb_runs,
            go_runs=self.go_runs,
            source_dao_runs=self.source_dao_runs,
            qualification_runs=self.qualification_runs,
            usdb_revision=self.usdb_revision,
            go_ethereum_revision=self.go_revision,
            release_id=self.release_id,
            qualification_level=self.qualification_level,
        )

    def test_resolves_locked_revision_and_run_scoped_tags(self) -> None:
        resolved = self.resolve()
        self.assertEqual(resolved["source_dao_revision"], self.source_dao_revision)
        self.assertEqual(
            resolved["services_tag"],
            f"ghcr.io/buckyos/usdb-services:git-{self.usdb_revision}-run-101-2",
        )
        self.assertEqual(
            resolved["chain_tag"],
            f"ghcr.io/buckyos/usdb-chain:git-{self.go_revision}-run-202-2",
        )
        self.assertEqual(
            resolved["bitcoin_tag"],
            "ghcr.io/buckyos/usdb-bitcoin-core:bitcoin-31.1-"
            f"git-{self.usdb_revision}-run-101-2",
        )
        evidence = json.loads(resolved["qualification_evidence_json"])["evidence"]
        self.assertEqual(resolved["qualification_level"], "fast")
        self.assertEqual(len(evidence), 3)
        self.assertEqual(
            {item["repository"] for item in evidence},
            {"buckyos/go-ethereum", "buckyos/usdb", "buckyos/SourceDAO"},
        )

    def test_nightly_and_weekly_require_matching_long_test_run(self) -> None:
        for level in ("nightly", "weekly"):
            self.qualification_level = level
            workflow = f".github/workflows/usdb-{level}.yml"
            self.qualification_runs = self.workflow_runs(
                revision=self.go_revision,
                run_id=400 if level == "nightly" else 500,
                workflow=workflow,
                event="workflow_dispatch",
            )
            resolved = self.resolve()
            evidence = json.loads(resolved["qualification_evidence_json"])["evidence"]
            self.assertEqual(evidence[-1]["suite"], level)
            self.assertEqual(evidence[-1]["workflow"], workflow)

        self.qualification_level = "nightly"
        self.qualification_runs = {"workflow_runs": []}
        with self.assertRaisesRegex(ValueError, "missing successful"):
            self.resolve()

    def test_qualification_rejects_wrong_revision_and_event(self) -> None:
        self.qualification_level = "weekly"
        self.qualification_runs = self.workflow_runs(
            revision="d" * 40,
            run_id=500,
            workflow=".github/workflows/usdb-weekly.yml",
            event="workflow_dispatch",
        )
        with self.assertRaisesRegex(ValueError, "missing successful"):
            self.resolve()

        self.qualification_runs = self.workflow_runs(
            revision=self.go_revision,
            run_id=500,
            workflow=".github/workflows/usdb-weekly.yml",
            event="push",
        )
        with self.assertRaisesRegex(ValueError, "missing successful"):
            self.resolve()

    def test_release_coordinator_must_match_go_lock(self) -> None:
        self.lock["dependencies"]["usdb"]["revision"] = "d" * 40
        with self.assertRaisesRegex(ValueError, "does not match"):
            self.resolve()

    def test_v1_compatibility_lock_is_rejected(self) -> None:
        self.lock["schema_version"] = "usdb-ci-revisions:v1"
        with self.assertRaisesRegex(ValueError, "unsupported compatibility lock schema"):
            self.resolve()

    def test_unknown_compatibility_lock_key_is_rejected(self) -> None:
        self.lock["unknown"] = True
        with self.assertRaisesRegex(ValueError, "top-level keys mismatch"):
            self.resolve()

    def test_missing_image_workflow_is_rejected(self) -> None:
        self.usdb_runs["workflow_runs"][0]["referenced_workflows"].pop()
        with self.assertRaisesRegex(ValueError, "exactly one successful"):
            self.resolve()

    def test_missing_source_dao_fast_run_is_rejected(self) -> None:
        self.source_dao_runs = {"workflow_runs": []}
        with self.assertRaisesRegex(ValueError, "missing successful"):
            self.resolve()

    def test_source_dao_fast_without_tools_build_is_rejected(self) -> None:
        self.source_dao_runs["workflow_runs"][0]["referenced_workflows"] = []
        with self.assertRaisesRegex(ValueError, "missing successful"):
            self.resolve()

    def test_tools_tag_is_bound_to_locked_source_and_successful_run(self) -> None:
        result = self.resolve()
        self.assertEqual(result["sourcedao_tools_tag"],
                         f"ghcr.io/buckyos/sourcedao-bootstrap-tools:git-{self.source_dao_revision}-run-303-1")

    def test_manual_recovery_on_either_tag_retains_run_and_attempt(self) -> None:
        for payload, key in ((self.go_runs, "go"), (self.usdb_runs, "usdb")):
            run = payload["workflow_runs"][0]
            run.update(event="workflow_dispatch", path=RESOLVER.RELEASE_WORKFLOW_PATH, run_attempt=3)
            result = self.resolve()
            self.assertEqual(result[f"{key}_run_id"], str(run["id"]))
            self.assertEqual(result[f"{key}_run_attempt"], "3")
            self.assertTrue(result["chain_tag" if key == "go" else "services_tag"].endswith(
                f"-run-{run['id']}-3"))
            run.update(event="push", run_attempt=2)

    def test_recovery_requires_exact_workflow_tag_revision_and_success(self) -> None:
        original = self.go_runs["workflow_runs"][0]
        for field, value in (
            ("event", "schedule"), ("head_sha", "e" * 40), ("head_branch", "master"),
            ("path", RESOLVER.RELEASE_WORKFLOW_PATH + "@refs/heads/" + self.release_id),
            ("path", ".github/workflows/usdb-chain-image.yml"),
            ("status", "in_progress"), ("conclusion", "failure"),
            ("id", True), ("run_attempt", False),
        ):
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                run = dict(original, event="workflow_dispatch")
                run[field] = value
                self.go_runs["workflow_runs"] = [run]
                self.resolve()

    def test_reject_same_name_branch_or_missing_reusable_tag_evidence(self) -> None:
        original = self.usdb_runs["workflow_runs"][0]
        for event in ("push", "workflow_dispatch"):
            for field, value in (("ref", f"refs/heads/{self.release_id}"), ("ref", None),
                                 ("sha", self.go_revision), ("sha", None)):
                with self.subTest(event=event, field=field, value=value):
                    run = copy.deepcopy(original)
                    run["event"] = event
                    run["referenced_workflows"][0][field] = value
                    self.usdb_runs["workflow_runs"] = [run]
                    with self.assertRaisesRegex(ValueError, "exactly one successful"):
                        self.resolve()

    def test_recovery_cannot_supersede_success_or_use_incomplete_results(self) -> None:
        self.go_runs["total_count"] = 2
        with self.assertRaisesRegex(ValueError, "incomplete"):
            self.resolve()
        push = self.go_runs["workflow_runs"][0]
        manual = dict(push, event="workflow_dispatch", id=204)
        self.go_runs["workflow_runs"].append(manual)
        with self.assertRaisesRegex(ValueError, "found 2"):
            self.resolve()
        push.update(conclusion="failure")
        self.assertEqual(self.resolve()["go_run_id"], "204")

    def test_source_dao_still_requires_push(self) -> None:
        self.source_dao_runs["workflow_runs"][0]["event"] = "workflow_dispatch"
        with self.assertRaisesRegex(ValueError, "missing successful"):
            self.resolve()

    def test_release_build_requires_push_or_dispatch(self) -> None:
        self.go_runs["workflow_runs"][0]["event"] = "pull_request"
        with self.assertRaisesRegex(ValueError, "exactly one successful"):
            self.resolve()

    def test_build_and_discovery_workflows_allow_recovery_only_for_tags(self) -> None:
        workflows = MODULE_PATH.parents[3] / ".github/workflows"
        build = (workflows / "usdb-release-build.yml").read_text(encoding="utf-8")
        candidate = (workflows / "usdb-release-candidate.yml").read_text(encoding="utf-8")
        self.assertIn("  workflow_dispatch:", build)
        self.assertIn('"$GITHUB_REF" == "refs/tags/$RELEASE_ID"', build)
        self.assertIn("actions: read", build)
        self.assertIn("status=success&per_page=1", build)
        self.assertIn("usdb-release-build.yml/runs?branch=$RELEASE_ID&status=success", candidate)
        self.assertIn("SourceDAO/actions/workflows/usdb-fast.yml/runs?event=push", candidate)

    def test_master_or_another_release_tag_run_is_rejected(self) -> None:
        self.go_runs["workflow_runs"][0]["display_title"] = "USDB release master"
        with self.assertRaisesRegex(ValueError, "release-tag build"):
            self.resolve()

        self.go_runs["workflow_runs"][0]["display_title"] = "USDB release usdb-testnet-v0-r2"
        with self.assertRaisesRegex(ValueError, "release-tag build"):
            self.resolve()

    def test_invalid_release_id_is_rejected(self) -> None:
        self.release_id = "latest"
        with self.assertRaisesRegex(ValueError, "release ID"):
            self.resolve()

    def test_ambiguous_successful_runs_are_rejected(self) -> None:
        duplicate = copy.deepcopy(self.go_runs["workflow_runs"][0])
        duplicate["id"] = 203
        self.go_runs["workflow_runs"].append(duplicate)
        with self.assertRaisesRegex(ValueError, "found 2"):
            self.resolve()


if __name__ == "__main__":
    unittest.main()
