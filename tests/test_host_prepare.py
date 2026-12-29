#!/usr/bin/env python3
"""Exercise host installation with isolated package, network and service commands."""

from contextlib import redirect_stderr, redirect_stdout
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import textwrap
from types import SimpleNamespace
import unittest
from unittest import mock


SCRIPT = Path(__file__).resolve().parents[1] / "docker/scripts/tools/prepare_usdb_host.sh"
KEY_FIXTURE = Path(__file__).with_name("common") / "docker-signing-key.asc"
sys.path.insert(0, str(SCRIPT.parent))
import usdb_node as node


class HostPrepareInstallTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.apt_sources = self.root / "apt-sources"
        self.apt_sources.mkdir()
        (self.apt_sources / "ubuntu.sources").write_text("Existing OS repository\n")
        (self.apt_sources / "operator.list").write_text("Existing operator repository\n")
        # Simulate a failed prior attempt, including no usable cached Docker index.
        (self.apt_sources / "docker.sources").write_text("Unreachable old Docker repository\n")
        # Only harmless host utilities are reachable; privileged commands are stubs.
        for name in ("bash", "cat", "grep", "mktemp", "rm", "rmdir", "chmod", "ln", "sha256sum"):
            (self.bin / name).symlink_to(shutil.which(name))
        commands = {
            "sudo": 'exec "$@"',
            "apt-get": '''
                [[ " $* " == *" -o Acquire::Retries=2 "* ]]
                [[ " $* " == *" -o Acquire::http::Timeout=30 "* ]]
                [[ " $* " == *" -o Acquire::https::Timeout=30 "* ]]
                bootstrap=0
                while [[ "${1:-}" == -o ]]; do
                  if [[ "$2" == Dir::Etc::sourceparts=* ]]; then
                    parts="${2#*=}"
                    [[ -f "$parts/ubuntu.sources" && -f "$parts/operator.list" ]]
                    [[ ! -e "$parts/docker.sources" ]]
                    bootstrap=1
                  fi
                  shift 2
                done
                echo "$*" >> "$USDB_TEST_ROOT/apt-calls"
                if [[ " $* " == *" docker-ce "* ]]; then
                  if [[ " $* " == *" --download-only "* ]]; then
                    if [[ "$USDB_TEST_FAILURE" == download ]] && source_fails; then exit 100; fi
                    : > "$USDB_TEST_ROOT/cached-packages"
                  else
                    [[ " $* " == *" --no-download "* ]]
                    [[ -f "$USDB_TEST_ROOT/cached-packages" ]]
                    if [[ "$USDB_TEST_FAILURE" == install ]]; then exit 100; fi
                    : > "$USDB_TEST_ROOT/docker-installed"
                  fi
                elif [[ "$*" == 'update --error-on=any' ]]; then
                  if [[ "$bootstrap" == 1 ]]; then
                    if [[ "$USDB_TEST_FAILURE" == bootstrap ]]; then exit 100; fi
                  elif [[ "$USDB_TEST_FAILURE" == update ]] && source_fails; then
                    exit 100
                  fi
                fi
            ''',
            "dpkg": '[[ "$*" == --print-architecture ]]; echo amd64',
            "dpkg-query": '''
                [[ "${USDB_TEST_CONFLICT:-0}" == 1 && "${!#}" == docker.io ]] || exit 1
                echo 'ii '
            ''',
            "curl": '''
                if [[ "$*" == --version ]]; then
                  echo 'curl 8.18.0'
                else
                  echo "$*" >> "$USDB_TEST_ROOT/curl-calls"
                  [[ " $* " == *" --retry 2 "* && " $* " == *" --retry-all-errors "* ]]
                  [[ " $* " == *" --retry-delay 2 "* && " $* " == *" --retry-max-time 90 "* ]]
                  [[ " $* " == *" --connect-timeout 10 "* && " $* " == *" --max-time 30 "* ]]
                  [[ " $* " == *" --proto =https "* && " $* " == *" --proto-redir =https "* ]]
                  while (($# > 3)); do shift; done
                  [[ "$2" == -o ]]
                  echo "$1" > "$USDB_TEST_ROOT/key-url"
                  if [[ "$USDB_TEST_FAILURE" == key ]] && source_fails "$1"; then exit 35; fi
                  if [[ "$USDB_TEST_FAILURE" == key-mismatch ]]; then
                    echo 'unexpected signing key' > "$3"
                  else
                    cat "$USDB_TEST_KEY_FIXTURE" > "$3"
                  fi
                fi
            ''',
            "install": '''
                case "$*" in
                  '-m 0755 -d /etc/apt/keyrings') ;;
                  *)
                    [[ "$1" == -m && "$2" == 0644 ]]
                    case "$4" in
                      /etc/apt/keyrings/docker.asc|"$USDB_HOST_APT_SOURCES_DIR/docker.sources")
                        if [[ "$4" == */docker.sources && "$USDB_TEST_FAILURE" == write-source ]]; then exit 77; fi
                        cat "$3" > "$USDB_TEST_ROOT/${4##*/}" ;;
                      *) exit 2 ;;
                    esac
                    ;;
                esac
            ''',
            "systemctl": 'echo "$*" >> "$USDB_TEST_ROOT/systemctl-calls"',
            "docker": '''
                [[ -f "$USDB_TEST_ROOT/docker-installed" ]] || exit 1
                case "$*" in
                  --version) echo 'Docker version 29.0.0' ;;
                  'compose version') echo "Docker Compose version v$USDB_TEST_COMPOSE_VERSION" ;;
                  'compose version --short') echo "$USDB_TEST_COMPOSE_VERSION" ;;
                  'info --format '*) echo "$USDB_TEST_ENGINE_VERSION|2|$USDB_TEST_DOCKER_OS|$USDB_TEST_SECURITY_OPTIONS|$USDB_TEST_DOCKER_DISTRIBUTION" ;;
                  *) exit 2 ;;
                esac
            ''',
            "git": "echo 'git version 2.43.0'",
            "python3": "echo 'Python 3.14.4'",
            "jq": "echo 'jq-1.7'",
            "openssl": "echo 'OpenSSL 3.5.0'",
        }
        for name, body in commands.items():
            path = self.bin / name
            path.write_text("#!/usr/bin/env bash\nset -eu\n" + textwrap.dedent('''
                source_fails() {
                  [[ "$USDB_TEST_FAIL_SOURCE" == all ]] && return 0
                  local source="${1:-}"
                  if [[ -z "$source" && -f "$USDB_TEST_ROOT/docker.sources" ]]; then
                    source="$(cat "$USDB_TEST_ROOT/docker.sources")"
                  fi
                  [[ "$source" == *download.docker.com* ]]
                }
            ''') + textwrap.dedent(body))
            path.chmod(0o755)

    def run_install(
        self, os_id: str = "ubuntu", version: str = "26.04", codename: str = "resolute",
        *, conflict: bool = False, mirror: str = "auto", failure: str = "",
        fail_source: str = "official", existing_docker: bool = False,
        engine_version: str = "29.0.0", compose_version: str = "2.40.0",
        security_options: str = "name=seccomp,profile=builtin", docker_os: str = "linux",
        docker_distribution: str = "Debian GNU/Linux 12", action: str = "install",
        docker_user: str = "",
    ) -> subprocess.CompletedProcess[str]:
        os_release = self.root / "os-release"
        os_release.write_text(
            f'ID={os_id}\nVERSION_ID="{version}"\nVERSION_CODENAME={codename}\n'
        )
        for name in ("docker-installed", "cached-packages", "apt-calls", "curl-calls",
                     "key-url", "docker.sources", "docker.asc", "systemctl-calls"):
            (self.root / name).unlink(missing_ok=True)
        if existing_docker:
            (self.root / "docker-installed").touch()
        return subprocess.run(
            [str(self.bin / "bash"), str(SCRIPT), action, "--docker-mirror", mirror,
             *(["--docker-user", docker_user] if docker_user else [])],
            env={
                **os.environ,
                "PATH": str(self.bin),
                "TMPDIR": str(self.root),
                "USDB_TEST_ROOT": str(self.root),
                "USDB_TEST_CONFLICT": "1" if conflict else "0",
                "USDB_TEST_FAILURE": failure,
                "USDB_TEST_FAIL_SOURCE": fail_source,
                "USDB_TEST_KEY_FIXTURE": str(KEY_FIXTURE),
                "USDB_TEST_ENGINE_VERSION": engine_version,
                "USDB_TEST_COMPOSE_VERSION": compose_version,
                "USDB_TEST_SECURITY_OPTIONS": security_options,
                "USDB_TEST_DOCKER_OS": docker_os,
                "USDB_TEST_DOCKER_DISTRIBUTION": docker_distribution,
                "USDB_HOST_OS_RELEASE_FILE": str(os_release),
                "USDB_HOST_APT_SOURCES_DIR": str(self.apt_sources),
                "USDB_HOST_ARCH": "x86_64",
                "USDB_HOST_KERNEL_NAME": "Linux",
                "USDB_HOST_KERNEL_RELEASE": "7.0.0-30-generic",
                "USDB_HOST_COMMAND_DIR": str(self.bin),
                "USDB_HOST_SKIP_SYSTEMD_CHECK": "1",
            },
            text=True,
            capture_output=True,
            timeout=10,
        )

    def test_host_check_enforces_runtime_baseline_without_mutations(self) -> None:
        # Check the server, even when the CLI is already new. No P2P config is
        # supplied: this baseline also applies to legacy and IPv4 nodes.
        for options, error in (
            ({"engine_version": "28.0.0", "compose_version": "2.33.1"}, ""),
            ({"engine_version": "29.5.3", "compose_version": "v5.5.1"}, ""),
            ({"engine_version": "28.0.0+dfsg1", "compose_version": "2.33.1"}, ""),
            ({"engine_version": "27.5.1"}, "Docker Engine server"),
            ({"compose_version": "2.33.0"}, "Docker Compose plugin"),
            ({"compose_version": "2.9.9"}, "Docker Compose plugin"),
            ({"engine_version": "28.0.0-rc.1"}, "expected stable version"),
            ({"engine_version": "unknown"}, "cannot parse version"),
            ({"compose_version": "2.33"}, "cannot parse version"),
            ({"security_options": "name=seccomp,profile=builtin,name=rootless"}, "rootful Linux"),
            ({"docker_os": "windows"}, "expected a local Linux engine"),
            ({"docker_distribution": "Docker Desktop"}, "Docker Desktop are unsupported"),
        ):
            with self.subTest(options=options):
                result = self.run_install(action="check", existing_docker=True, **options)
                if error:
                    self.assertNotEqual(result.returncode, 0, result.stdout)
                    self.assertIn(error, result.stderr)
                else:
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertIn("Host prerequisite check passed.", result.stdout)
                for name in ("apt-calls", "curl-calls", "systemctl-calls"):
                    self.assertFalse((self.root / name).exists(), name)

    def test_invalid_or_missing_operator_blocks_all_host_changes(self):
        for name in ("--help", "absent", "foo bar"):
            result = self.run_install(docker_user=name)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("Docker user", result.stderr)
            for marker in ("apt-calls", "curl-calls", "systemctl-calls", "group-added"):
                self.assertFalse((self.root / marker).exists())

    def test_install_after_group_addition_requires_new_session_even_when_root_can_access_docker(self):
        (self.bin / "tr").symlink_to(shutil.which("tr"))
        for name, body in {
            "getent": '[[ "$*" == "group docker" ]]',
            "usermod": '[[ "$*" == "-aG docker lyx" ]]; : > "$USDB_TEST_ROOT/group-added"',
            "id": '''case "$*" in
                -un) echo lyx ;;
                -u) echo 1000 ;;
                '-nG lyx') if [[ -f "$USDB_TEST_ROOT/group-added" ]]; then echo 'lyx docker'; else echo lyx; fi ;;
                -nG) echo lyx ;;
                lyx) exit 0 ;;
                *) exit 2 ;;
                esac''',
        }.items():
            path = self.bin / name
            path.write_text("#!/usr/bin/env bash\nset -eu\n" + body + "\n")
            path.chmod(0o755)
        docker = self.bin / "docker"
        docker.write_text(docker.read_text().replace("'info --format '*) echo", ''''info --format '*)
            if [[ ! -f "$USDB_TEST_ROOT/root-probe" ]]; then
                : > "$USDB_TEST_ROOT/root-probe"
                exit 1
            fi
            echo'''))
        result = self.run_install(docker_user="lyx")
        self.assertEqual(result.returncode, 20, result.stdout + result.stderr)
        self.assertTrue((self.root / "docker-installed").exists())
        self.assertTrue((self.root / "group-added").exists())
        self.assertIn("accessible with elevated privileges", result.stdout)
        self.assertIn("Host preparation paused", result.stderr)
        self.assertNotIn("Host prerequisite check passed", result.stdout)

    def test_install_preserves_old_docker_but_fails_post_install_check(self) -> None:
        result = self.run_install(existing_docker=True, engine_version="20.10.24")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("preserving the existing installation", result.stdout)
        self.assertIn("upgrade explicitly and rerun host check", result.stderr)
        self.assertNotIn("docker-ce", (self.root / "apt-calls").read_text())
        self.assertFalse((self.root / "curl-calls").exists())

    def test_install_uses_native_docker_repository_for_each_supported_release(self) -> None:
        for os_id, version, codename in (
            ("ubuntu", "22.04", "jammy"),
            ("ubuntu", "24.04", "noble"),
            ("ubuntu", "26.04", "resolute"),
            ("debian", "12", "bookworm"),
            ("debian", "13", "trixie"),
        ):
            with self.subTest(os_id=os_id, version=version):
                (self.root / "docker-installed").unlink(missing_ok=True)
                (self.root / "apt-calls").unlink(missing_ok=True)
                result = self.run_install(os_id, version, codename)

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("Host prerequisite check passed.", result.stdout)
                self.assertEqual(
                    (self.root / "docker.sources").read_text(),
                    "Types: deb\n"
                    f"URIs: https://download.docker.com/linux/{os_id}\n"
                    f"Suites: {codename}\n"
                    "Components: stable\nArchitectures: amd64\n"
                    "Signed-By: /etc/apt/keyrings/docker.asc\n",
                )
                self.assertEqual(
                    (self.root / "key-url").read_text(),
                    f"https://download.docker.com/linux/{os_id}/gpg\n",
                )
                self.assertEqual((self.root / "docker.asc").read_bytes(), KEY_FIXTURE.read_bytes())
                self.assertEqual(
                    (self.root / "apt-calls").read_text().splitlines(),
                    [
                        "update --error-on=any",
                        "install -y ca-certificates curl git python3 jq openssl",
                        "update --error-on=any",
                        "install -y --download-only docker-ce docker-ce-cli containerd.io "
                        "docker-buildx-plugin docker-compose-plugin",
                        "install -y --no-download docker-ce docker-ce-cli containerd.io "
                        "docker-buildx-plugin docker-compose-plugin",
                    ],
                )

    def test_auto_falls_back_after_key_index_or_package_download_failure(self) -> None:
        for stage in ("key", "update", "download"):
            with self.subTest(stage=stage):
                result = self.run_install(failure=stage)

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertIn("falling back to Tsinghua", result.stderr)
                self.assertIn("mirrors.tuna.tsinghua.edu.cn/docker-ce/linux/ubuntu",
                              (self.root / "docker.sources").read_text())
                self.assertIn("mirrors.tuna.tsinghua.edu.cn/docker-ce/linux/ubuntu/gpg",
                              (self.root / "key-url").read_text())
                self.assertEqual((self.root / "apt-calls").read_text().count("--no-download"), 1)

    def test_explicit_tuna_never_contacts_official_source(self) -> None:
        result = self.run_install(mirror="tuna", failure="key")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = (self.root / "curl-calls").read_text()
        self.assertNotIn("download.docker.com", calls)
        self.assertIn("mirrors.tuna.tsinghua.edu.cn", calls)
        self.assertNotIn("falling back", result.stderr)

    def test_explicit_official_does_not_fall_back(self) -> None:
        result = self.run_install(mirror="official", failure="key")

        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("mirrors.tuna.tsinghua.edu.cn", (self.root / "curl-calls").read_text())
        self.assertNotIn("falling back", result.stderr)
        self.assertFalse((self.root / "docker-installed").exists())

    def test_both_sources_failing_never_runs_package_installation(self) -> None:
        for stage in ("key", "update", "download"):
            with self.subTest(stage=stage):
                result = self.run_install(failure=stage, fail_source="all")

                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Docker repository acquisition failed", result.stderr)
                self.assertNotIn("--no-download", (self.root / "apt-calls").read_text())
                self.assertFalse((self.root / "docker-installed").exists())
                self.assertFalse((self.root / "systemctl-calls").exists())

    def test_untrusted_key_is_rejected_before_installing_it(self) -> None:
        result = self.run_install(mirror="tuna", failure="key-mismatch")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Docker signing key checksum mismatch", result.stderr)
        self.assertFalse((self.root / "docker.asc").exists())
        self.assertFalse((self.root / "docker.sources").exists())

    def test_local_write_or_dpkg_failure_does_not_trigger_fallback(self) -> None:
        for stage in ("write-source", "install"):
            with self.subTest(stage=stage):
                result = self.run_install(failure=stage)

                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("falling back", result.stderr)
                self.assertNotIn("mirrors.tuna.tsinghua.edu.cn", (self.root / "curl-calls").read_text())
                self.assertFalse((self.root / "docker-installed").exists())

    def test_complete_existing_docker_installation_is_preserved(self) -> None:
        result = self.run_install(existing_docker=True, failure="key", fail_source="all")

        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("preserving the existing installation", result.stdout)
        self.assertFalse((self.root / "curl-calls").exists())
        self.assertFalse((self.root / "docker.sources").exists())

    def test_invalid_mirror_is_rejected_before_mutation(self) -> None:
        result = self.run_install(mirror="unknown")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("invalid Docker mirror", result.stderr)
        self.assertFalse((self.root / "apt-calls").exists())

    def test_failed_base_repository_does_not_attempt_docker_install(self) -> None:
        result = self.run_install(failure="bootstrap")

        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.root / "curl-calls").exists())
        self.assertEqual((self.root / "apt-calls").read_text(), "update --error-on=any\n")
        self.assertEqual((self.apt_sources / "docker.sources").read_text(),
                         "Unreachable old Docker repository\n")

    def test_install_rejects_unlisted_ubuntu_before_package_changes(self) -> None:
        result = self.run_install("ubuntu", "28.04", "unknown")

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("automatic install supports Ubuntu 22.04/24.04/26.04", result.stderr)
        self.assertFalse((self.root / "apt-calls").exists())
        self.assertFalse((self.root / "docker.sources").exists())

    def test_ubuntu_26_04_conflicting_packages_block_installation(self) -> None:
        result = self.run_install("ubuntu", "26.04", "resolute", conflict=True)

        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Conflicting container packages are installed: docker.io", result.stderr)
        self.assertFalse((self.root / "apt-calls").exists())
        self.assertFalse((self.root / "docker.sources").exists())


class HostSessionGuidanceTests(unittest.TestCase):
    def test_pending_session_never_offers_package_installation(self) -> None:
        for interactive in (True, False):
            with self.subTest(interactive=interactive), \
                    mock.patch.object(sys.stdin, "isatty", return_value=interactive), \
                    mock.patch.object(sys.stdout, "isatty", return_value=interactive), \
                    mock.patch.object(node, "_prompt_yes_no") as prompt, \
                    mock.patch.object(node, "run_helper", return_value=subprocess.CompletedProcess([], 20)) as helper:
                with self.assertRaisesRegex(node.HostSessionRefreshRequired, "reconnect as lyx"):
                    node.prepare_host(None, docker_user="lyx", output=io.StringIO())
                prompt.assert_not_called()
                helper.assert_called_once_with(
                    None, "prepare_usdb_host.sh", ["check", "--docker-user", "lyx"],
                    check=False, output_to_stderr=False,
                )

    def test_host_check_and_install_have_actionable_cli_errors(self) -> None:
        for action in ("check", "install"):
            for exit_code, label, error_key in (
                (20, "USDB node action required", "DOCKER_SESSION_REFRESH_REQUIRED"),
                (1, "USDB node operation failed", "HOST_PREREQUISITES_FAILED"),
            ):
                with self.subTest(action=action, exit_code=exit_code):
                    error_output = io.StringIO()
                    with mock.patch.object(sys, "argv", ["usdb-node", "host", action, "--docker-user", "lyx"]), \
                            mock.patch.object(node, "load_release_layout", return_value=None), \
                            mock.patch.object(node, "run_helper", side_effect=subprocess.CalledProcessError(exit_code, ["/private/release/helper"])), \
                            redirect_stderr(error_output):
                        self.assertEqual(node.main(), 1)
                    message = error_output.getvalue()
                    self.assertIn(f"{label}: {error_key}", message)
                    self.assertIn("usdb-node host check", message)
                    self.assertNotIn("/private/release/helper", message)
                    self.assertNotIn("returned non-zero exit status", message)
                    if exit_code == 20:
                        self.assertIn("reconnect as lyx", message)
                        self.assertIn("newgrp docker", message)

    def test_doctor_stops_with_session_guidance_before_runtime_checks(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            node_env = Path(directory) / "node.env"
            node_env.touch()
            layout = SimpleNamespace(node_env=node_env, release_id="usdb-testnet-v0-r999",
                                     bundle_id="usdb-testnet-v0", network_identity={"chain_id": 202608250})
            error_output = io.StringIO()
            with mock.patch.object(sys, "argv", ["usdb-node", "doctor"]), \
                    mock.patch.object(node, "load_release_layout", return_value=layout), \
                    mock.patch.object(node, "default_docker_user", return_value="lyx"), \
                    mock.patch.object(node, "validate_resource_environment"), \
                    mock.patch.object(node, "effective_memory_bytes", return_value=32 * 1024**3), \
                    mock.patch.object(node, "run_helper", side_effect=subprocess.CalledProcessError(20, ["host check"])) as helper, \
                    mock.patch.object(node, "_validate_node_config") as runtime_check, \
                    redirect_stdout(error_output):
                self.assertEqual(node.main(), 1)
            helper.assert_called_once()
            runtime_check.assert_not_called()
            self.assertIn("Result: ACTION REQUIRED", error_output.getvalue())
            self.assertIn("DOCKER_SESSION_REFRESH_REQUIRED", error_output.getvalue())


if __name__ == "__main__":
    unittest.main()
