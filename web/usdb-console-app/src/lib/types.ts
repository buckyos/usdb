export interface HostResources {
  schema_version: 'usdb-console-resources:v1'
  status?: string
  observed_at_ms?: number
  host?: { status: string; observed_at_ms?: number; cpu_percent?: number | null; cpu_count?: number; cpu_interval_ms?: number
    memory_total_bytes?: number; memory_available_bytes?: number; memory_used_bytes?: number; memory_used_percent?: number
    swap_total_bytes?: number | null; swap_used_bytes?: number | null }
  containers?: { status: string; observed_at_ms?: number; items: Array<{ service: string; state: string; status: string
    cpu_percent?: number; memory_used_bytes?: number; memory_limit_bytes?: number }> }
  directories?: Array<{ service: string; path?: string; status: string; used_bytes?: number; observed_at_ms?: number
    checked_at_ms?: number; filesystem_id?: string; filesystem_status?: string }>
  filesystems?: Array<{ id: string; mount_path: string; status: string; observed_at_ms: number
    total_bytes: number; used_bytes: number; available_bytes: number; warning: string }>
  disk_scan_in_progress?: boolean
  disk_scan_interval_secs?: number
}

export interface NodeObservation {
  schema_version: 'usdb-node-observation:v1'
  status: 'available' | 'not_observed' | 'invalid'
  observed_at: string | null
  services: Record<string, {
    probe_status?: 'available' | 'unavailable' | 'not_observed'
    readiness?: { status: string; observed_at: string | null; rpc_alive: boolean | null
      query_ready: boolean | null; consensus_ready: boolean | null; blockers: string[] | null
      failure: { code: string; severity: string; recovery: string } | null }
    runtime?: { status: string; details_available: boolean; state: string; health: string | null
      container_id: string | null; restart_count: number | null; oom_killed: boolean | null
      exit_code: number | null; started_at: string | null; finished_at: string | null }
    head?: { number: number; hash: string; timestamp: number | null }
    peer_count?: number | null
  }>
  incidents: { status: 'available' | 'unavailable' | 'not_configured'; events: Array<{
    event_id: string | null; service: string; code: string; severity: string; recovery: string
    latched: boolean; source: string; detected_at: string | null; evidence_status: string
    reason?: string; baseline_epoch?: number | null; observed_epoch?: number | null
  }> }
}

export interface ResourceRecoveryInfo {
  reason: 'RESOURCE_REBUDGET_REQUIRED' | 'RESOURCE_CAPACITY_INSUFFICIENT' | 'RESOURCE_TRANSITION_PENDING'
    | 'RESOURCE_INVENTORY_UNAVAILABLE' | 'RESOURCE_PLAN_INVALID'
  action: 'stop_then_up' | 'up' | 'review'
  recorded_bytes: number
  current_bytes: number
  active_services?: string[]
}

export interface MonitorSnapshot {
  status: 'available' | 'missing' | 'stale' | 'unavailable' | 'invalid'
  age_ms?: number | null
  report?: {
    observed_at_ms: number
    overall_state: string
    release_id?: string
    node_role?: string
    network?: { name?: string; chain_id?: string | number; genesis_hash?: string; bitcoin_network?: string }
    node_identity?: { configured_miner_address?: string }
    host_resources?: HostResources
    observations?: NodeObservation
    monitor?: {
      schema_version: 'usdb-node-monitor:v1' | 'usdb-node-monitor:v2'; state: string; storage: string; node_id?: string
      updated_at_ms: number; notifications: string | import('../components/NotificationSettings').DeliveryStatus
      disk_health?: { status: string; at_ms?: number; reason_code?: string; truncated?: boolean
        errors?: Array<{ code: string; count: number }> }
      alerts: Array<{ alert_id: string; service: string; code: string; state: string; severity: string
        first_seen_ms: number; last_seen_ms: number; latched: boolean; condition: string }>
      events: Array<{ event_id: string; at_ms: number; service: string; code: string; severity: string
        alert_id?: string | null; evidence: Record<string, unknown> }>
    }
    controller?: { state?: string; runtime_state?: string }
    resources?: { recovery?: ResourceRecoveryInfo; mode?: string; phase?: string; transition_pending?: boolean; configured_limits_bytes?: Record<string, number>; host_memory_bytes?: number }
    mining?: { state?: string }
    minting?: {
      enabled?: boolean; state?: string; backend_ready?: boolean; transactions_enabled?: boolean; observed_at_ms?: number
      core_height?: number; history_height?: number; txindex_height?: number; ord_height?: number; ord_gap?: number
      history_validated?: boolean; txindex_synced?: boolean; canonical?: boolean
      disk_free_bytes?: number; disk_required_bytes?: number; index_file_bytes?: number
    }
    components: Array<{
      id: string; label?: string; state: string; display_state?: string; progress_phase?: string
      observation_unavailable?: boolean
      current?: number; total?: number; progress_percent?: number; unit?: string
      file_preparation?: { state?: string }
      background_validation?: { height?: number; target?: number; validated?: boolean; available?: boolean }
    }>
  } | null
}

export interface ServiceProbe<T> {
  name: string
  rpc_url: string
  reachable: boolean
  latency_ms?: number | null
  error?: string | null
  data?: T | null
}

export interface ArtifactSummary {
  path: string
  exists: boolean
  error?: string | null
  data?: Record<string, unknown> | null
}

export interface BootstrapStepSummary {
  step: string
  state: string
  artifact_path?: string | null
  error?: string | null
}

export interface BtcNodeSummary {
  chain?: string | null
  blocks?: number | null
  headers?: number | null
  best_block_hash?: string | null
  best_block_time?: number | null
  verification_progress?: number | null
  initial_block_download?: boolean | null
}

export interface BalanceHistorySummary {
  network?: string | null
  rpc_alive?: boolean | null
  query_ready?: boolean | null
  consensus_ready?: boolean | null
  phase?: string | null
  message?: string | null
  current?: number | null
  total?: number | null
  stable_height?: number | null
  stable_block_hash?: string | null
  latest_block_commit?: string | null
  snapshot_verification_state?: string | null
  snapshot_signing_key_id?: string | null
  script_registry?: BalanceHistoryScriptRegistryStatus | null
  blockers?: string[]
}

export interface BalanceHistoryScriptRegistryStatus {
  state: 'absent' | 'disabled' | 'downloading' | 'verifying' | 'ready' | 'failed' | 'conflict'
  coverage_mode: 'full_replay' | 'snapshot_plus_sidecar' | 'post_snapshot_only'
  capabilities: {
    script_registry_lookup: boolean
    script_registry_complete_coverage: boolean
  }
  overlay_estimated_count?: number | null
  base_height?: number | null
  base_block_hash?: string | null
  core_snapshot_id?: string | null
  registry_artifact_id?: string | null
  expected_count?: number | null
  policy: string
  last_error?: string | null
}

export interface ScriptHashResolutionItem {
  script_hash: string
  status: 'found_overlay' | 'found_base' | 'not_found' | 'unresolved' | 'conflict'
  source?: 'overlay' | 'base_sidecar' | null
  script_pubkey?: string | null
  address?: string | null
  address_type?: string | null
  standard: boolean
}

export interface ScriptHashResolutionResponse {
  network: string
  registry: BalanceHistoryScriptRegistryStatus
  items: ScriptHashResolutionItem[]
}

export interface UsdbIndexerSummary {
  service?: string | null
  network?: string | null
  api_version?: string | null
  features: string[]
  economic_state_view_version?: string | null
  candidate_set_selection_rule?: string | null
  economic_page_max_limit?: number | null
  rpc_alive?: boolean | null
  query_ready?: boolean | null
  consensus_ready?: boolean | null
  message?: string | null
  current?: number | null
  total?: number | null
  synced_block_height?: number | null
  balance_history_stable_height?: number | null
  upstream_snapshot_id?: string | null
  local_state_commit?: string | null
  system_state_id?: string | null
  blockers?: string[]
}

export interface UsdbChainSummary {
  client_version?: string | null
  chain_id?: string | null
  genesis_hash?: string | null
  network_id?: string | null
  block_number?: number | null
  latest_block_hash?: string | null
  latest_block_time?: number | null
  syncing?: boolean | Record<string, unknown> | null
  query_ready?: boolean | null
  consensus_ready?: boolean | null
}

export interface OrdSummary {
  http_status?: number | null
  backend_ready?: boolean | null
  query_ready?: boolean | null
  synced_block_height?: number | null
  btc_tip_height?: number | null
  sync_gap?: number | null
}

export interface ServicesSummary {
  observed_at_ms?: number
  btc_node: ServiceProbe<BtcNodeSummary>
  balance_history: ServiceProbe<BalanceHistorySummary>
  usdb_indexer: ServiceProbe<UsdbIndexerSummary>
  usdb_chain: ServiceProbe<UsdbChainSummary>
  ord: ServiceProbe<OrdSummary>
}

export interface CapabilitiesSummary {
  ord_available: boolean
  btc_console_mode: string
  btc_runtime_profile: string
  usdb_chain_runtime_profile: string
  usdb_economic_state_view: UsdbEconomicStateViewCapabilitySummary
}

export interface UsdbEconomicStateViewCapabilitySummary {
  available: boolean
  view_version?: string | null
  candidate_set_selection_rule?: string | null
  economic_page_max_limit?: number | null
  missing_features: string[]
}

export interface BootstrapSummary {
  bootstrap_manifest: ArtifactSummary
  snapshot_marker: ArtifactSummary
  usdb_init_marker: ArtifactSummary
  usdb_genesis: ArtifactSummary
  sourcedao_bootstrap_state: ArtifactSummary
  sourcedao_bootstrap_marker: ArtifactSummary
  steps: BootstrapStepSummary[]
  overall_state: string
}

export interface SourceDaoBootstrapOperation {
  name: string
  status: string
  tx_hash?: string | null
  details?: string | null
}

export interface SourceDaoBootstrapModule {
  address?: string | null
  source?: string | null
  implementation_address?: string | null
  proxy_tx_hash?: string | null
  implementation_tx_hash?: string | null
  wiring_tx_hash?: string | null
}

export interface SourceDaoBootstrapState {
  state_version?: string | null
  generated_at?: string | null
  completed_at?: string | null
  status?: string | null
  scope?: string | null
  message?: string | null
  current_step?: string | null
  last_error?: string | null
  rpc_url?: string | null
  repo_dir?: string | null
  config_path?: string | null
  artifacts_dir?: string | null
  chain_id?: number | null
  dao_address?: string | null
  dividend_address?: string | null
  bootstrap_admin?: string | null
  warnings?: string[]
  operations?: SourceDaoBootstrapOperation[]
  final_wiring?: Record<string, string | null>
  modules?: Record<string, SourceDaoBootstrapModule | null>
}

export interface ExplorerLinks {
  control_console: string
  balance_history: string
  usdb_indexer: string
  sourcedao_web: string
}

export interface AppEntry {
  id: string
  kind: string
  url: string
  target: string
  runtime_profile: string
  network?: string | null
  service_id?: string | null
  available: boolean
  status: string
  status_message?: string | null
  depends_on: string[]
}

export interface OverviewResponse {
  node_monitor?: MonitorSnapshot
  development_enabled?: boolean
  service: string
  generated_at_ms: number
  services: ServicesSummary
  capabilities: CapabilitiesSummary
  bootstrap: BootstrapSummary
  explorers: ExplorerLinks
  apps: AppEntry[]
}

export interface BalanceHistorySyncStatus {
  phase: string
  current: number
  total: number
  message?: string | null
}

export interface AddressBalanceRow {
  block_height: number
  balance: number
  delta: number
}

export interface UsdbRpcInfo {
  service: string
  api_version: string
  network: string
  features: string[]
  economic_state_view_version: string
  candidate_set_selection_rule: string
  economic_page_max_limit: number
}

export interface UsdbIndexerSyncStatus {
  genesis_block_height: number
  synced_block_height?: number | null
  balance_history_stable_height?: number | null
  current: number
  total: number
  message?: string | null
}

export interface PassStatsAtHeight {
  resolved_height: number
  total_count: number
  active_count: number
  dormant_count: number
  consumed_count: number
  burned_count: number
  invalid_count: number
}

export interface MinerEconomicAggregateView {
  view_version: string
  external_state: {
    btc_height: number
  }
  miner_aggregate: {
    total_miner_btc_sats: string
    active_miner_owner_count: number
  }
}

export interface PassBlockCommitInfo {
  block_height: number
  balance_history_block_height: number
  balance_history_block_commit: string
  mutation_root: string
  block_commit: string
  commit_protocol_version: string
  commit_hash_algo: string
}

export interface PassSnapshot {
  inscription_id: string
  inscription_number: number
  mint_txid: string
  mint_block_height: number
  mint_owner: string
  mint_version: number
  pass_kind: 'standard' | 'collab'
  usdb_main: string
  leader_pass_id?: string | null
  leader_btc_addr?: string | null
  prev: string[]
  invalid_code?: string | null
  invalid_reason?: string | null
  owner: string
  state: string
  satpoint: string
  last_event_id: number
  last_event_type: string
  resolved_height: number
}

export interface PassHistoryEvent {
  event_id: number
  inscription_id: string
  block_height: number
  event_type: string
  state: string
  owner: string
  satpoint: string
}

export interface PassHistoryPage {
  resolved_height: number
  total: number
  items: PassHistoryEvent[]
}

export interface PassEnergySnapshot {
  inscription_id: string
  query_block_height: number
  record_block_height: number
  state: string
  active_block_height: number
  owner_address: string
  owner_balance: number
  owner_delta: number
  raw_energy: string
  collab_contribution: string
  effective_energy: string
  level: number
  difficulty_factor_bps: number
}

export interface PassEnergyRangeItem {
  inscription_id: string
  record_block_height: number
  state: string
  active_block_height: number
  owner_address: string
  owner_balance: number
  owner_delta: number
  energy: string
}

export interface PassEnergyRangePage {
  resolved_height: number
  total: number
  items: PassEnergyRangeItem[]
}

export interface PassEnergyLeaderboardItem {
  inscription_id: string
  owner: string
  record_block_height: number
  state: string
  energy: string
}

export interface PassEnergyLeaderboardPage {
  resolved_height: number
  total: number
  items: PassEnergyLeaderboardItem[]
}

export interface BtcMintPrepareRuntimeSummary {
  btc_network: string
  btc_runtime_profile: string
  btc_console_mode: string
  ord_available: boolean
  ord_query_ready: boolean
  balance_history_ready: boolean
  usdb_indexer_ready: boolean
  ord_synced_block_height?: number | null
  btc_tip_height?: number | null
  ord_sync_gap?: number | null
}

export interface BtcMintPrepareActivePassSummary {
  inscription_id: string
  state: string
  owner: string
  mint_version: number
  pass_kind: 'standard' | 'collab'
  usdb_main: string
  leader_pass_id?: string | null
  leader_btc_addr?: string | null
  prev: string[]
}

export type BtcMintIdentityFields =
  | {
      usdb_main: string
      leader_pass_id?: never
      leader_btc_addr?: never
    }
  | {
      usdb_main?: never
      leader_pass_id: string
      leader_btc_addr?: never
    }
  | {
      usdb_main?: never
      leader_pass_id?: never
      leader_btc_addr: string
    }

export type BtcMintPrepareRequest = BtcMintIdentityFields & {
  source_address: string
  recipient_address: string
  prev: string[]
}

export type BtcMintExecuteRequest = BtcMintPrepareRequest & {
  wallet_name: string
}

export interface BtcMintPrepareResponse {
  source_address: string
  source_script_hash: string
  recipient_address: string
  operation_path: 'first_opening' | 'same_owner' | 'cross_owner' | null
  observation: { height: number; source_balance_sats: string; recipient_balance_sats: string; recipient_ever_valid_owner: boolean; state: Record<string, unknown> } | null
  source_passes: Array<{ inscription_id: string; state: string; owner: string; pass_kind: string; satpoint: string }>
  retained_pass_ids: string[]
  execution_available: boolean
  eligible: boolean
  prepare_mode: string
  blockers: string[]
  warnings: string[]
  runtime: BtcMintPrepareRuntimeSummary
  owner_address: string
  owner_script_hash: string
  pass_kind: 'standard' | 'collab'
  usdb_main?: string | null
  leader_pass_id?: string | null
  leader_btc_addr?: string | null
  prev: string[]
  suggested_prev: string[]
  active_pass?: BtcMintPrepareActivePassSummary | null
  inscription_payload: Record<string, unknown>
  inscription_payload_json: string
  prepare_request: Record<string, unknown>
}

export interface BtcMintVerifyResponse {
  verified: boolean
  blockers: string[]
  observed_height: number
  confirmations: number
  required_confirmations: number
  source_balance_sats: string
  remaining_source_pass_ids: string[]
  source: { source_owner?: string; source_outpoint?: string } | null
  snapshot: Record<string, unknown> | null
  state: Record<string, unknown>
}

export interface BtcMintExecuteResponse {
  source_address: string
  recipient_address: string
  source_outpoint: string
  btc_network: string
  btc_runtime_profile: string
  wallet_name: string
  owner_address: string
  inscription_payload_json: string
  inscription_id: string
  txid?: string | null
  ord_output: string
}

export interface BtcWorldSimIdentity {
  agent_id: number
  wallet_name: string
  owner_address: string
  is_usdb_chain_miner_aligned: boolean
}

export interface BtcWorldSimIdentitiesResponse {
  btc_network?: string | null
  btc_runtime_profile: string
  available: boolean
  marker_path: string
  identities: BtcWorldSimIdentity[]
  error?: string | null
}

export interface BtcWorldSimDevSignerResponse {
  btc_network?: string | null
  btc_runtime_profile: string
  available: boolean
  wallet_name: string
  owner_address?: string | null
  wif?: string | null
  error?: string | null
}

export interface UsdbChainDevIdentityResponse {
  usdb_chain_id?: string | null
  usdb_network_id?: string | null
  usdb_chain_runtime_profile: string
  available: boolean
  marker_path: string
  address?: string | null
  identity_mode?: string | null
  identity_scheme?: string | null
  identity_fingerprint?: string | null
  error?: string | null
}

export interface UsdbChainAddressStatusResponse {
  usdb_chain_id?: string | null
  usdb_genesis_hash?: string | null
  usdb_network_id?: string | null
  usdb_chain_runtime_profile: string
  address: string
  balance_atoms_hex?: string | null
  latest_block_number?: string | null
  available: boolean
  error?: string | null
}
