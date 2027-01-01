#!/usr/bin/env bash
set -euo pipefail

usage() {
  cat <<'EOF'
Usage: install_usdb_node.sh --release-id <usdb-testnet-vN-rN> [options]

Options:
  --monitor-journal MODE     enable or disable full journal access for the dedicated monitor only (default preserve)
  --operator current         Keep a manual or nonstandard installation under this account
  --yes-prepare-usdb         Approve dedicated host preparation without a prompt
  --repository <owner/name>  GitHub repository (default: buckyos/usdb)
  --release-base-url <url>   Override the release asset base URL (mirrors/testing)
  --install-root <path>      Release install root (default: ~/.local/share/usdb/releases)
  --bin-dir <path>           Directory for the usdb-node symlink (default: ~/.local/bin)
  --expected-manifest-sha256 <sha256>
                            Require the release-bound manifest digest
  --expected-node-kit-sha256 <sha256>
                            Require the release-bound node-kit digest

Fresh standard release installs use a dedicated usdb account. An administrator
confirms account creation, Docker access (root-level control), prerequisites
and per-network systemd permissions. Existing operators keep their own HOME.
Explicit --bin-dir or --install-root retains current-account installation.

The installer downloads one immutable release manifest and node kit, verifies
their canonical SHA-256 files, and installs no secrets or node data.
Stages and curl transfer progress are written to stderr. Downloads use a
20-second connection timeout, a 60-second stall timeout, and up to 3 retries
for transient HTTP/timeout/connection-refused failures.
EOF
}

log() {
  printf '[usdb-install] %s\n' "$*" >&2
}

operator=auto
monitor_journal=preserve
approved=no
release_id=""
repository="buckyos/usdb"
release_base_url=""
install_root="${HOME}/.local/share/usdb/releases"
bin_dir="${HOME}/.local/bin"
expected_manifest_sha256=""
expected_node_kit_sha256=""

while [[ $# -gt 0 ]]; do
  case "$1" in
    --operator)
      [[ "${2:-}" == current ]] || { echo "Expected --operator current" >&2; exit 1; }
      operator=current
      shift 2
      ;;
    --monitor-journal)
      [[ "${2:-}" == enable || "${2:-}" == disable ]] || { echo "Expected --monitor-journal enable or disable" >&2; exit 1; }
      monitor_journal="$2"
      shift 2
      ;;
    --yes-prepare-usdb)
      approved=yes
      shift
      ;;
    --release-id)
      release_id="${2:?missing --release-id value}"
      shift 2
      ;;
    --repository)
      repository="${2:?missing --repository value}"
      shift 2
      ;;
    --release-base-url)
      release_base_url="${2:?missing --release-base-url value}"
      shift 2
      ;;
    --install-root)
      operator=current
      install_root="${2:?missing --install-root value}"
      shift 2
      ;;
    --bin-dir)
      operator=current
      bin_dir="${2:?missing --bin-dir value}"
      shift 2
      ;;
    --expected-manifest-sha256)
      expected_manifest_sha256="${2:?missing --expected-manifest-sha256 value}"
      shift 2
      ;;
    --expected-node-kit-sha256)
      expected_node_kit_sha256="${2:?missing --expected-node-kit-sha256 value}"
      shift 2
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Unknown argument: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

[[ "$release_id" =~ ^usdb-(testnet|mainnet)-v[0-9]+-r[1-9][0-9]*$ ]] || {
  echo "Invalid or missing --release-id" >&2
  exit 1
}
[[ "$repository" =~ ^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$ ]] || {
  echo "Invalid GitHub repository: $repository" >&2
  exit 1
}
for expected_digest in "$expected_manifest_sha256" "$expected_node_kit_sha256"; do
  [[ -z "$expected_digest" || "$expected_digest" =~ ^[0-9a-f]{64}$ ]] || {
    echo "Invalid release-bound SHA-256 digest" >&2
    exit 1
  }
done
require_managed_monitor() {
  if [[ "$operator" == current && "$monitor_journal" != preserve ]]; then
    echo "--monitor-journal requires dedicated managed services" >&2
    exit 1
  fi
}
require_managed_monitor
if [[ "$operator" == auto && ( -z "$expected_node_kit_sha256" || -z "$expected_manifest_sha256" ) ]]; then
  echo "Dedicated installation requires the release-bound installer. Use --operator current for manual installation." >&2
  exit 1
fi
for command in curl sha256sum tar python3; do
  command -v "$command" >/dev/null 2>&1 || {
    echo "Required command is not installed: $command" >&2
    exit 1
  }
done

install_root="$(python3 -c 'import os,sys; print(os.path.abspath(os.path.expanduser(sys.argv[1])))' "$install_root")"
bin_dir="$(python3 -c 'import os,sys; print(os.path.abspath(os.path.expanduser(sys.argv[1])))' "$bin_dir")"
release_dir="${install_root}/${release_id}"
base_url="${release_base_url:-https://github.com/${repository}/releases/download/${release_id}}"
base_url="${base_url%/}"
archive="${release_id}-node-kit.tar.gz"

log "Installing ${release_id}; download progress shows bytes, speed and elapsed/remaining time."
if [[ "$operator" == current ]]; then
  mkdir -p "$install_root" "$bin_dir"
  temporary="$(mktemp -d "${install_root}/.${release_id}.install.XXXXXX")"
else
  temporary="$(mktemp -d "/tmp/.${release_id}.install.XXXXXX")"
fi
cleanup() {
  rm -rf "$temporary"
}
trap cleanup EXIT

download() {
  local name="$1"
  local started="$SECONDS" code
  log "Downloading ${name} (connecting or waiting for response until bytes arrive)"
  if curl --fail --show-error --location \
    --connect-timeout 20 --speed-limit 1 --speed-time 60 \
    --retry 3 --retry-delay 2 --retry-connrefused \
    "${base_url}/${name}" --output "${temporary}/${name}"; then
    log "Downloaded ${name} in $((SECONDS - started))s"
  else
    code="$?"
    log "Download failed: ${name} (curl exit ${code}, elapsed $((SECONDS - started))s). Check the error above and retry the installer after connectivity recovers."
    return "$code"
  fi
}

verify_checksum() {
  local name="$1"
  local checksum_file="${temporary}/${name}.sha256"
  local expected
  expected="$(sha256sum "${temporary}/${name}" | awk '{print $1}')  ${name}"
  [[ "$(cat "$checksum_file")" == "$expected" ]] || {
    echo "Checksum mismatch or non-canonical checksum file: $name" >&2
    exit 1
  }
}

verify_release_bound_checksum() {
  local name="$1"
  local expected="$2"
  local actual
  [[ -z "$expected" ]] && return
  actual="$(sha256sum "${temporary}/${name}" | awk '{print $1}')"
  [[ "$actual" == "$expected" ]] || {
    echo "Release-bound checksum mismatch: $name" >&2
    exit 1
  }
}

log "[1/5] Downloading release manifest and checksum"
download usdb-release-manifest.json
download usdb-release-manifest.json.sha256
log "[2/5] Verifying release manifest SHA-256 and version"
verify_checksum usdb-release-manifest.json
verify_release_bound_checksum usdb-release-manifest.json "$expected_manifest_sha256"
python3 - "$temporary/usdb-release-manifest.json" "$release_id" <<'PY'
import json
import re
import sys

path, expected = sys.argv[1:]
def strict_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise SystemExit(f"duplicate release manifest key: {key}")
        result[key] = value
    return result

with open(path, encoding="utf-8") as source:
    manifest = json.load(source, object_pairs_hook=strict_object)
actual = manifest.get("release_id")
if actual != expected or re.fullmatch(r"usdb-(?:testnet|mainnet)-v[0-9]+-r[1-9][0-9]*", actual or "") is None:
    raise SystemExit("release manifest ID mismatch")
PY

log "[3/5] Downloading node kit and checksum"
download "$archive"
download "${archive}.sha256"
log "[4/5] Verifying node kit SHA-256, checking archive paths and unpacking"
verify_checksum "$archive"
verify_release_bound_checksum "$archive" "$expected_node_kit_sha256"
unpack_kit() {
  mkdir "${temporary}/unpacked"
  python3 -IB - "${temporary}/${archive}" "${temporary}/unpacked" <<'PY'
import pathlib
import sys
import tarfile

archive, destination = sys.argv[1:]
seen = set()
with tarfile.open(archive, "r:gz") as source:
    members = source.getmembers()
    for member in members:
        path = pathlib.PurePosixPath(member.name)
        if (
            path.is_absolute()
            or not path.parts
            or path.parts[0] != "usdb-node-kit"
            or ".." in path.parts
            or member.name in seen
            or not (member.isfile() or member.isdir())
        ):
            raise SystemExit(f"unsafe node kit archive entry: {member.name}")
        seen.add(member.name)
    source.extractall(destination)
PY
  kit="${temporary}/unpacked/usdb-node-kit"
  [[ -x "${kit}/docker/scripts/tools/usdb_node.py" ]] || {
    echo "Node kit is missing its executable usdb-node controller" >&2
    exit 1
  }
  if [[ -n "${1:-}" ]]; then
    cp "$kit/release/usdb-release-manifest.json" "$temporary/usdb-release-manifest.json"
    verify_release_bound_checksum usdb-release-manifest.json "$1"
  elif ! cmp "$temporary/usdb-release-manifest.json" "$kit/release/usdb-release-manifest.json" >/dev/null; then
    echo "Node kit manifest does not match the published release manifest" >&2
    exit 1
  fi
}

publish_kit() {
  mkdir -p "$install_root" "$bin_dir"
  if [[ -L "$release_dir" ]]; then
    echo "Refusing to replace linked release directory: $release_dir" >&2
    exit 1
  fi
  if [[ -e "$release_dir" ]]; then
    if [[ ! -f "$release_dir/release/usdb-release-manifest.json" ]] || \
      ! cmp "$temporary/usdb-release-manifest.json" \
        "$release_dir/release/usdb-release-manifest.json" >/dev/null; then
      echo "Refusing to replace existing release directory: $release_dir" >&2
      exit 1
    fi
    echo "Release is already installed: $release_dir"
  else
    mv -T "$kit" "$release_dir"
    echo "Installed immutable USDB node kit: $release_dir"
  fi

  launcher="${bin_dir}/usdb-node"
  if [[ -e "$launcher" && ! -L "$launcher" ]]; then
    echo "Refusing to replace non-symlink launcher: $launcher" >&2
    exit 1
  fi
  ln -sfnT "${release_dir}/docker/scripts/tools/usdb_node.py" "$launcher"
  echo "Installed launcher: $launcher"
  echo "Tool selected: ${release_id}. Existing node configuration and running service images were not activated or changed."
  # Advice is read-only and optional: an unreadable old configuration must not
  # turn a successfully installed immutable kit into an installation failure.
  echo
  if ! python3 -B "${release_dir}/docker/scripts/tools/node_install_guidance.py" \
    --kit-root "$release_dir" --bin-dir "$bin_dir"; then
    echo "Tool installation succeeded; deployment advice could not be completed."
    echo "Inspect local configuration before setup or activation: usdb-node upgrade-plan"
  fi
  echo
  echo "The installer does not run these commands automatically."
}

unpack_kit
log "[5/5] Installing verified node kit and launcher"
helper="$kit/docker/scripts/tools/node_operator.py"
if [[ "$operator" == auto ]]; then
  operator="$(python3 -IB "$helper" "$release_id" "$approved" select)"
  require_managed_monitor
fi
if [[ "$operator" == current ]]; then
  log "Keeping current operator $(id -un) (HOME=$HOME)."
  publish_kit
  exit 0
fi
[[ "$operator" == usdb ]] || { echo "Unknown USDB operator" >&2; exit 1; }

# Run host preparation from the freshly verified kit, never an existing launcher.
python3 -IB "$helper" "$release_id" "$approved" prepare "$monitor_journal"
if [[ "$monitor_journal" != preserve ]]; then
  log "Monitor journal setting: $monitor_journal. After installation, apply it to a running monitor with sudo systemctl try-restart usdb-node-monitor-${release_id%-r*}.service"
fi
if [[ "$(id -un)" == usdb ]]; then
  publish_kit
  exit 0
fi

# Pass only the pinned archive through stdin. All writes under the operator's
# home (including extracting, symlinking and running guidance) happen as usdb.
if [[ "$(id -u)" == 0 ]]; then
  switch=(/usr/sbin/runuser -u usdb --)
else
  switch=(/usr/bin/sudo -H -u usdb --)
fi
log "Installing as usdb."
receive_kit() {
  set -euo pipefail
  release_id="$1"
  archive="${release_id}-node-kit.tar.gz"
  [[ "$(id -un)" == usdb && "$(id -u)" != 0 ]] || { echo "Invalid usdb login" >&2; exit 1; }
  HOME="$(python3 -IB -c 'import os,pwd; print(pwd.getpwuid(os.geteuid()).pw_dir)')"
  export HOME
  cd "$HOME"
  echo "Node operator: $(id -un) (UID $(id -u), HOME=$HOME)"
  echo "Run the following commands in the operator shell: sudo -iu usdb"
  install_root="$HOME/.local/share/usdb/releases"
  release_dir="$install_root/$release_id"
  bin_dir="$HOME/.local/bin"
  mkdir -p "$install_root"
  temporary="$(mktemp -d "${install_root}/.${release_id}.install.XXXXXX")"
  trap cleanup EXIT
  cat > "$temporary/$archive"
  verify_release_bound_checksum "$archive" "$2"
  unpack_kit "$3"
  publish_kit
}
"${switch[@]}" /usr/bin/env -i USER=usdb LOGNAME=usdb \
  PATH=/usr/local/bin:/usr/bin:/bin /bin/bash -c \
  "$(declare -f cleanup verify_release_bound_checksum unpack_kit publish_kit receive_kit); receive_kit \"\$@\"" \
  usdb-install "$release_id" "$expected_node_kit_sha256" "$expected_manifest_sha256" < "$temporary/$archive"
