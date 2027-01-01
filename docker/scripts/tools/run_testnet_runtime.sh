#!/usr/bin/env bash
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
docker_dir="$(cd "${script_dir}/../.." && pwd)"
bundle_dir="${USDB_TESTNET_BUNDLE_DIR:-${docker_dir}/networks/testnet-v0}"
node_env="${USDB_TESTNET_NODE_ENV:-${bundle_dir}/node.env}"
project_name="${USDB_TESTNET_PROJECT_NAME:-usdb-testnet-v0}"
validator="${script_dir}/validate_network_bundle.py"
bitcoin_runner="${script_dir}/run_testnet_bitcoin.sh"
readiness_checker="${script_dir}/check_json_rpc_readiness.py"

usage() {
  cat <<EOF
Usage:
  docker/scripts/tools/run_testnet_runtime.sh <action> [args]

Actions:
  init-env       Create the private per-node node.env from the example.
  validate       Validate only the checked-in immutable network bundle.
  validate-node  Validate the bundle and this machine's node.env.
  up-data <minimum-tip-height> [anchor-height btc-block-hash]
                 Wait for the BTC data-start anchor, then start snapshot-loader
                 and balance-history without waiting for full Bitcoin readiness.
  managed-start-snapshot <minimum-tip-height> [anchor-height btc-block-hash]
  managed-start-data <minimum-tip-height> [anchor-height btc-block-hash]
                 Start one managed stage without waiting for a snapshot import.
  native-start-data
                 Start native BH/indexer after Core baseline and UTXO preparation.
  up-ord         Start the optional Ord supervisor; never wait for its dependencies.
  up-console     Start only the private console, without upstream readiness gates.
  quiesce-ord    Gracefully stop Ord before changing its memory budget.
  quiesce-data   Gracefully stop dependent services for a managed resource transition.
  quiesce-services <service> [service ...]
                 Gracefully stop only the listed runtime services in dependency order.
  container-ids  Print this project's container IDs for resource inspection.
  data-status    Print the current balance-history readiness response.
  wait-data-origin [height] [timeout]
                 Wait for query-ready balance-history state at the USDB origin.
  wait-data      Wait for balance-history consensus readiness; timeout is the first argument.
  up-indexer [height]
                 Start usdb-indexer after balance-history commits the USDB origin.
  install-registry
                 Start or retry the release-approved optional registry installer.
  wait-indexer   Wait for usdb-indexer consensus readiness; timeout is the first argument.
  up-chain       Recheck all final readiness gates, then start the USDB chain.
  stop-chain     Gracefully stop only chain and disable its automatic restart.
  recreate-chain Apply a checked role change to chain with --no-deps.
  up             Complete all final gates and start indexer/chain for compatibility.
  indexer-status Print the current usdb-indexer readiness response.
  down           Stop containers without deleting bind-mounted node data.
  ps             Show service state.
  logs           Follow service logs.
  pull           Pull the explicitly configured release images.

The helper composes docker/compose.runtime.yml with the testnet-v0 network
overlay. Bitcoin Core has an independent lifecycle managed by
run_testnet_bitcoin.sh. This helper never builds images or deletes node data.
EOF
}

action="${1:-}"
if [[ -z "${action}" || "${action}" == "help" || "${action}" == "--help" || "${action}" == "-h" ]]; then
  usage
  exit 0
fi
shift || true

# Keep the initial Compose create and subsequent policy repair consistent.
# The managed controller owns dependency order, including after a daemon restart.
if [[ "${USDB_CONTROLLER_MANAGED:-0}" == 1 ]]; then
  export USDB_CONTAINER_RESTART=no
else
  export USDB_CONTAINER_RESTART=unless-stopped
fi

init_node_env() {
  if [[ -f "${node_env}" ]]; then
    echo "Node env already exists: ${node_env}" >&2
    return
  fi
  mkdir -p "$(dirname "${node_env}")"
  cp "${bundle_dir}/node.env.example" "${node_env}"
  chmod 600 "${node_env}"
  echo "Created ${node_env}; fill image references, BTC credentials and node role before startup."
}

require_node_env() {
  if [[ ! -f "${node_env}" ]]; then
    echo "Missing node env: ${node_env}" >&2
    echo "Run docker/scripts/tools/run_testnet_runtime.sh init-env first." >&2
    exit 1
  fi
}

validate_bundle() {
  python3 "${validator}" --bundle-dir "${bundle_dir}" "$@"
}

node_env_value() {
  local key="$1"
  awk -F= -v key="${key}" '$1 == key { print substr($0, length($1) + 2) }' "${node_env}"
}

staged_tip_probe() {
  # Defer on temporary readiness loss only. Never trust exit status alone.
  local observation rc=0
  observation="$(USDB_TESTNET_BUNDLE_DIR="${bundle_dir}" USDB_TESTNET_NODE_ENV="${node_env}" \
    "${bitcoin_runner}" progress)" || rc=$?
  python3 "${script_dir}/node_bootstrap_schedule.py" "${rc}" <<<"${observation}"
}

# Never accept a caller-provided durability switch as an authorization.
export USDB_MINER_DURABLE_HEAD=0
validate_miner_start() {
  if [[ "$(node_env_value USDB_NODE_ROLE)" == "miner" ]]; then
    USDB_MINER_DURABLE_HEAD="$(python3 "${script_dir}/usdb_node.py" --node-env "${node_env}" mining validate-start --print-durable-head)"
    if [[ ! "${USDB_MINER_DURABLE_HEAD}" =~ ^[01]$ ]]; then
      echo "Missing validated first-node durability policy" >&2
      return 1
    fi
  fi
}

wait_chain_tip() {
  if [[ "$(node_env_value USDB_BOOTSTRAP_SCHEDULE)" == "staged" ]]; then
    staged_tip_probe
  else
    USDB_TESTNET_BUNDLE_DIR="${bundle_dir}" USDB_TESTNET_NODE_ENV="${node_env}" \
      "${bitcoin_runner}" wait
  fi
}

host_rpc_url() {
  local port_key="$1"
  local default_port="$2"
  local port
  port="$(node_env_value "${port_key}")"
  printf 'http://127.0.0.1:%s\n' "${port:-${default_port}}"
}

check_readiness() {
  local url="$1"
  local service="$2"
  shift 2
  python3 "${readiness_checker}" \
    --url "${url}" \
    --expected-service "${service}" \
    --progress-interval-secs "${USDB_READINESS_PROGRESS_INTERVAL_SECS:-30}" \
    "$@"
}

compose() {
  USDB_CONSOLE_STATE_DIR="$(dirname "$(realpath "${node_env}")")/console"
  USDB_NOTIFICATION_CONFIG_DIR="$(dirname "$(realpath "${node_env}")")/monitor/notifications"
  export USDB_CONSOLE_STATE_DIR USDB_NOTIFICATION_CONFIG_DIR
  export USDB_NETWORK_ARTIFACTS_DIR="${bundle_dir}/artifacts"
  export BH_SNAPSHOT_TRUST_HOST_DIR="${bundle_dir}/trust"
  # Consensus selectors come from the frozen bundle, never the caller's shell.
  unset USDB_RULES_SCOPE BTC_ACTIVATION_REGISTRY_ID BTC_ACTIVATION_REGISTRY_CATALOG_FILE
  local family
  local -a transport_files=()
  local -a native_files=()
  if [[ "$(node_env_value USDB_MINTING_ENABLED)" == "1" ]]; then
    native_files+=(-f "${docker_dir}/compose.runtime-ord.yml")
  fi
  if [[ "$(node_env_value SNAPSHOT_MODE)" == "assumeutxo" ]]; then
    native_files+=(-f "${docker_dir}/compose.runtime-assumeutxo.yml")
  fi
  family="$(node_env_value USDB_P2P_IP_FAMILY)"
  case "${family:-ipv4}" in
    ipv4) ;;
    ipv6|dual)
      transport_files+=(-f "${docker_dir}/compose.p2p-dual.yml")
      if [[ "${family}" == "ipv6" ]]; then
        transport_files+=(-f "${docker_dir}/compose.p2p-ipv6.yml")
      fi
      ;;
    *) echo "Invalid USDB_P2P_IP_FAMILY=${family}" >&2; return 1 ;;
  esac
  docker compose \
    --progress "${USDB_IMAGE_PULL_PROGRESS:-auto}" \
    --project-name "${project_name}" \
    --env-file "${bundle_dir}/network.env" \
    --env-file "${node_env}" \
    -f "${docker_dir}/compose.runtime.yml" \
    -f "${bundle_dir}/compose.network.yml" \
    "${native_files[@]}" \
    "${transport_files[@]}" \
    "$@"
}

check_p2p_transport() {
  if [[ "$(node_env_value USDB_P2P_IP_FAMILY)" == "ipv6" || "$(node_env_value USDB_P2P_IP_FAMILY)" == "dual" ]]; then
    python3 "${script_dir}/usdb_p2p.py" check --node-env "${node_env}"
  fi
}

restore_runtime_restart_policy() {
  local service container_id
  for service in "$@"; do
    container_id="$(compose ps --all --quiet "${service}")"
    if [[ -n "${container_id}" ]]; then
      docker update --restart="${USDB_CONTAINER_RESTART}" "${container_id}" >/dev/null
    fi
  done
}

quiesce_runtime_services() {
  local service container_id state elapsed
  # Stop consumers first. A controller interruption leaves restart disabled so
  # Docker cannot race the durable resource transition on its own.
  for service in "$@"; do
    container_id="$(compose ps --all --quiet "${service}")"
    [[ -n "${container_id}" ]] || continue
    state="$(docker inspect --format '{{.State.Status}}' "${container_id}")"
    if [[ "${state}" == "paused" ]]; then
      echo "Cannot quiesce paused service ${service}; operator intervention is required" >&2
      return 1
    fi
    if [[ "${state}" == "running" || "${state}" == "restarting" ]]; then
      docker update --restart=no "${container_id}" >/dev/null
      state="$(docker inspect --format '{{.State.Status}}' "${container_id}")"
      if [[ "${state}" == "running" ]]; then
        docker kill --signal=SIGTERM "${container_id}" >/dev/null
      fi
      elapsed=0
      while true; do
        state="$(docker inspect --format '{{.State.Status}}' "${container_id}")"
        [[ "${state}" == "running" || "${state}" == "restarting" ]] || break
        sleep 1
        elapsed=$((elapsed + 1))
        if ((elapsed % 15 == 0)); then
          if [[ "${service}" == "usdb-control-plane" ]]; then
            echo "Resource transition: waiting for ${service} to finish active HTTP requests and stop (${elapsed}s); inspect control-plane logs for shutdown progress" >&2
          else
            echo "Resource transition: waiting for ${service} to flush and stop (${elapsed}s)" >&2
          fi
        fi
      done
    fi
  done
}

case "${action}" in
  up-ord)
    require_node_env
    if [[ "$(node_env_value USDB_MINTING_ENABLED)" == "1" ]]; then
      python3 "${script_dir}/node_resource_guard.py" "${node_env}" ord-server
      compose up -d --no-deps ord-server
      restore_runtime_restart_policy ord-server
    fi
    ;;
  up-console)
    require_node_env
    USDB_TESTNET_BUNDLE_DIR="${bundle_dir}" USDB_TESTNET_NODE_ENV="${node_env}" "${bitcoin_runner}" ensure-network
    python3 "${script_dir}/node_resource_guard.py" "${node_env}" usdb-control-plane
    compose up -d --no-deps usdb-control-plane
    restore_runtime_restart_policy usdb-control-plane
    ;;
  native-start-data)
    require_node_env
    [[ "$(node_env_value SNAPSHOT_MODE)" == "assumeutxo" ]] || exit 1
    validate_bundle --node-env "${node_env}" --require-runtime --require-bitcoin-runtime
    if [[ "$(node_env_value USDB_RESOURCE_MODE)" == "auto" && "$(node_env_value USDB_RESOURCE_PHASE)" == "bitcoin" ]]; then
      echo "Native services require committed overlap or steady resource allocations" >&2
      exit 1
    fi
    if [[ "$(node_env_value USDB_BOOTSTRAP_SCHEDULE)" == "staged" ]]; then
      staged_tip_probe
    else
      USDB_TESTNET_BUNDLE_DIR="${bundle_dir}" USDB_TESTNET_NODE_ENV="${node_env}" \
        "${bitcoin_runner}" bootstrap-progress >/dev/null
    fi
    USDB_TESTNET_BUNDLE_DIR="${bundle_dir}" USDB_TESTNET_NODE_ENV="${node_env}" \
      "${bitcoin_runner}" bootstrap-prepared
    python3 "${script_dir}/node_resource_guard.py" "${node_env}" balance-history usdb-indexer
    compose up -d --no-deps balance-history usdb-indexer
    restore_runtime_restart_policy balance-history usdb-indexer
    ;;
  init-env)
    init_node_env
    ;;
  validate)
    validate_bundle
    ;;
  validate-node)
    require_node_env
    validate_bundle --node-env "${node_env}"
    ;;
  up-data)
    require_node_env
    if [[ "$(node_env_value SNAPSHOT_MODE)" == "assumeutxo" ]]; then
      echo "Native bootstrap requires usdb-node up to coordinate Core and service startup" >&2
      exit 1
    fi
    command -v docker >/dev/null 2>&1 || {
      echo "docker is required" >&2
      exit 1
    }
    validate_bundle --node-env "${node_env}" --require-runtime --require-bitcoin-runtime
    if [[ "$(node_env_value USDB_RESOURCE_MODE)" == "auto" ]]; then
      echo "Automatic resources require usdb-node up to coordinate the data-start transition" >&2
      exit 1
    fi
    btc_minimum_tip_height="${1:-}"
    btc_anchor_height="${2:-}"
    btc_data_hash="${3:-}"
    if [[ ! "${btc_minimum_tip_height}" =~ ^[0-9]+$ ]]; then
      echo "up-data requires the minimum BTC tip height" >&2
      exit 2
    fi
    USDB_TESTNET_BUNDLE_DIR="${bundle_dir}" \
      USDB_TESTNET_NODE_ENV="${node_env}" \
      "${bitcoin_runner}" wait-data \
        "${btc_minimum_tip_height}" "${btc_anchor_height}" "${btc_data_hash}"
    compose config --quiet
    compose up -d snapshot-loader balance-history script-registry-installer
    ;;
  managed-start-snapshot|managed-start-data)
    require_node_env
    if [[ "$(node_env_value SNAPSHOT_MODE)" == "assumeutxo" ]]; then
      echo "Native bootstrap requires native-start-data after the resource transition" >&2
      exit 1
    fi
    validate_bundle --node-env "${node_env}" --require-runtime --require-bitcoin-runtime
    if [[ "$(node_env_value USDB_RESOURCE_MODE)" != "auto" || "$(node_env_value USDB_RESOURCE_PHASE)" == "bitcoin" ]]; then
      echo "Managed data startup requires a committed overlap or steady resource plan" >&2
      exit 1
    fi
    USDB_TESTNET_BUNDLE_DIR="${bundle_dir}" USDB_TESTNET_NODE_ENV="${node_env}" \
      BTC_READY_WAIT_TIMEOUT_SECS=0 "${bitcoin_runner}" wait-data "$@"
    if [[ "${action}" == "managed-start-snapshot" ]]; then
      python3 "${script_dir}/node_resource_guard.py" "${node_env}" snapshot-loader
      compose up -d --no-deps snapshot-loader
    else
      loader_id="$(compose ps --all --quiet snapshot-loader)"
      if [[ -z "${loader_id}" || "$(docker inspect --format '{{.State.Status}}:{{.State.ExitCode}}' "${loader_id}")" != "exited:0" ]]; then
        echo "Snapshot loader must finish successfully before balance-history starts" >&2
        exit 1
      fi
      python3 "${script_dir}/node_resource_guard.py" "${node_env}" balance-history script-registry-installer
      compose up -d --no-deps balance-history script-registry-installer
      restore_runtime_restart_policy balance-history
    fi
    ;;
  quiesce-ord)
    require_node_env
    quiesce_runtime_services ord-server
    ;;
  quiesce-data)
    require_node_env
    quiesce_runtime_services usdb-chain usdb-indexer balance-history
    ;;
  quiesce-services)
    require_node_env
    [[ $# -gt 0 ]] || exit 1
    for service in "$@"; do
      case "${service}" in
        usdb-chain|usdb-indexer|balance-history|ord-server|usdb-control-plane) ;;
        *) echo "Unsupported resource transition service: ${service}" >&2; exit 1 ;;
      esac
    done
    quiesce_runtime_services "$@"
    ;;
  data-status)
    require_node_env
    check_readiness "$(host_rpc_url BH_BIND_PORT 28010)" "balance-history"
    ;;
  wait-data)
    require_node_env
    timeout_secs="${1:-86400}"
    check_readiness \
      "$(host_rpc_url BH_BIND_PORT 28010)" \
      "balance-history" \
      --require-consensus-ready \
      --wait-timeout-secs "${timeout_secs}"
    ;;
  wait-data-origin)
    require_node_env
    origin_height="${1:-$(node_env_value USDB_GENESIS_BLOCK_HEIGHT)}"
    timeout_secs="${2:-86400}"
    if [[ ! "${origin_height}" =~ ^[0-9]+$ ]]; then
      echo "wait-data-origin requires a non-negative origin height" >&2
      exit 2
    fi
    check_readiness \
      "$(host_rpc_url BH_BIND_PORT 28010)" \
      "balance-history" \
      --minimum-stable-height "${origin_height}" \
      --wait-timeout-secs "${timeout_secs}"
    ;;
  up-indexer)
    require_node_env
    command -v docker >/dev/null 2>&1 || {
      echo "docker is required" >&2
      exit 1
    }
    validate_bundle --node-env "${node_env}" --require-runtime --require-bitcoin-runtime
    compose config --quiet
    origin_height="${1:-$(node_env_value USDB_GENESIS_BLOCK_HEIGHT)}"
    if [[ ! "${origin_height}" =~ ^[0-9]+$ ]]; then
      echo "up-indexer requires a non-negative origin height" >&2
      exit 2
    fi
    check_readiness \
      "$(host_rpc_url BH_BIND_PORT 28010)" \
      "balance-history" \
      --minimum-stable-height "${origin_height}"
    python3 "${script_dir}/node_resource_guard.py" "${node_env}" usdb-indexer
    compose up -d --no-deps usdb-indexer
    restore_runtime_restart_policy usdb-indexer
    ;;
  install-registry)
    require_node_env
    if [[ "$(node_env_value SNAPSHOT_MODE)" == "assumeutxo" ]]; then
      echo "Native bootstrap does not install a registry sidecar" >&2
      exit 1
    fi
    command -v docker >/dev/null 2>&1 || {
      echo "docker is required" >&2
      exit 1
    }
    validate_bundle --node-env "${node_env}" --require-runtime --require-bitcoin-runtime
    compose config --quiet
    if [[ "$(node_env_value USDB_RESOURCE_MODE)" == "auto" ]]; then
      loader_id="$(compose ps --all --quiet snapshot-loader)"
      if [[ -z "${loader_id}" || "$(docker inspect --format '{{.State.Status}}:{{.State.ExitCode}}' "${loader_id}")" != "exited:0" ]]; then
        echo "Snapshot loader must finish successfully before registry installation" >&2
        exit 1
      fi
      python3 "${script_dir}/node_resource_guard.py" "${node_env}" script-registry-installer
      compose up -d --no-deps --force-recreate script-registry-installer
    else
      compose up -d --force-recreate script-registry-installer
    fi
    ;;
  wait-indexer)
    require_node_env
    timeout_secs="${1:-${WAIT_FOR_USDB_INDEXER_READY_TIMEOUT_SECS:-1800}}"
    check_readiness \
      "$(host_rpc_url USDB_INDEXER_BIND_PORT 28020)" \
      "usdb-indexer" \
      --require-consensus-ready \
      --wait-timeout-secs "${timeout_secs}"
    ;;
  up-chain)
    require_node_env
    check_p2p_transport
    command -v docker >/dev/null 2>&1 || {
      echo "docker is required" >&2
      exit 1
    }
    validate_bundle --node-env "${node_env}" --require-runtime --require-bitcoin-runtime
    validate_miner_start
    wait_chain_tip
    check_readiness \
      "$(host_rpc_url BH_BIND_PORT 28010)" \
      "balance-history" \
      --require-consensus-ready
    check_readiness \
      "$(host_rpc_url USDB_INDEXER_BIND_PORT 28020)" \
      "usdb-indexer" \
      --require-consensus-ready
    if [[ "$(node_env_value USDB_RESOURCE_MODE)" == "auto" || "$(node_env_value SNAPSHOT_MODE)" == "assumeutxo" ]]; then
      # Check the final group before stopping an existing writer. Each job below
      # must still recheck the inventory after the old writer has actually exited.
      python3 "${script_dir}/node_resource_guard.py" "${node_env}" usdb-chain usdb-control-plane
      # A retry may find only one chain service running. Release the chain's
      # allocation and database before chain-init reuses the same budget slot.
      quiesce_runtime_services usdb-chain
      # Run only the release's initialization jobs after releasing chain memory.
      jobs=(usdb-chain-init)
      if [[ "$(node_env_value SNAPSHOT_MODE)" != "assumeutxo" ]]; then
        jobs+=(paired-checkpoint-recovery)
      fi
      for job in "${jobs[@]}"; do
        python3 "${script_dir}/node_resource_guard.py" "${node_env}" "${job}"
        compose up -d --no-deps "${job}"
        job_id="$(compose ps --all --quiet "${job}")"
        if [[ -z "${job_id}" || "$(docker wait "${job_id}")" != "0" ]]; then
          echo "Managed chain startup gate failed: ${job}" >&2
          exit 1
        fi
      done
      wait_chain_tip
      check_readiness "$(host_rpc_url BH_BIND_PORT 28010)" balance-history --require-consensus-ready
      check_readiness "$(host_rpc_url USDB_INDEXER_BIND_PORT 28020)" usdb-indexer --require-consensus-ready
      python3 "${script_dir}/node_resource_guard.py" "${node_env}" usdb-chain usdb-control-plane
      compose up -d --no-deps usdb-chain usdb-control-plane
    else
      compose up -d usdb-chain-init usdb-chain usdb-control-plane
    fi
    restore_runtime_restart_policy usdb-chain usdb-control-plane
    ;;
  stop-chain)
    require_node_env
    quiesce_runtime_services usdb-chain
    ;;
  recreate-chain)
    require_node_env
    check_p2p_transport
    validate_bundle --node-env "${node_env}" --require-runtime --require-bitcoin-runtime
    validate_miner_start
    # Wait for the old writer to exit before Compose can create its replacement.
    python3 "${script_dir}/node_resource_guard.py" "${node_env}" usdb-chain
    quiesce_runtime_services usdb-chain
    python3 "${script_dir}/node_resource_guard.py" "${node_env}" usdb-chain
    compose up -d --no-deps --force-recreate usdb-chain
    restore_runtime_restart_policy usdb-chain
    ;;
  up)
    require_node_env
    origin_height="$(node_env_value USDB_GENESIS_BLOCK_HEIGHT)"
    "${BASH_SOURCE[0]}" up-indexer "${origin_height}"
    "${BASH_SOURCE[0]}" up-chain
    ;;
  indexer-status)
    require_node_env
    check_readiness "$(host_rpc_url USDB_INDEXER_BIND_PORT 28020)" "usdb-indexer"
    ;;
  down)
    require_node_env
    # Release consensus consumers before the optional address-index flush. Keep
    # Core available for both BH's final work and Ord's outstanding transaction.
    echo "Stopping USDB services in dependency order; Bitcoin Core remains available for Ord."
    quiesce_runtime_services usdb-control-plane usdb-chain usdb-indexer balance-history
    # Keep Core available until Ord finishes its outstanding transaction. The
    # regular Compose grace period must not kill a long address-index commit.
    if [[ "$(node_env_value USDB_MINTING_ENABLED)" == "1" ]]; then
      ord_container="$(compose ps --all --quiet ord-server)"
      if [[ -n "${ord_container}" ]]; then
        python3 "${script_dir}/ord_shutdown.py" --container "${ord_container}" \
          --data-dir "$(node_env_value ORD_DATA_HOST_DIR)"
      fi
    fi
    compose down --remove-orphans "$@"
    ;;
  ps)
    require_node_env
    compose ps "$@"
    ;;
  container-ids)
    require_node_env
    compose ps --all --quiet
    ;;
  logs)
    require_node_env
    compose logs -f "$@"
    ;;
  pull)
    require_node_env
    validate_bundle --node-env "${node_env}"
    compose pull "$@"
    ;;
  *)
    echo "Unknown action: ${action}" >&2
    usage >&2
    exit 1
    ;;
esac
