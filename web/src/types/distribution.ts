export interface IdentityGroup {
  id: string
  name: string
  description: string
  discord_role_ids: string[]
  allowed_models: string[]
  rpm_limit: number
  max_concurrency: number
  daily_request_limit: number
  enabled: boolean
  created_at: number
  updated_at: number
}

export interface CreateGroupPayload {
  id?: string | null
  name: string
  description?: string
  discord_role_ids?: string[]
  allowed_models?: string[]
  rpm_limit?: number
  max_concurrency?: number
  daily_request_limit?: number
  enabled?: boolean
}

export type UpdateGroupPayload = Partial<Omit<CreateGroupPayload, 'id'>>

export type TokenSource = 'user' | 'config' | 'admin' | 'lottery'
export type TokenStorage = 'config_yaml' | 'sqlite'

export interface TokenGrant {
  id: string
  discord_id: string
  pool_id: string | null
  title: string
  allowed_models: string[]
  quota_requests: number
  used_requests: number
  model_quotas: Record<string, number>
  used_model_quotas: Record<string, number>
  rpm_limit: number
  max_concurrency: number
  created_at: number
  expires_at: number | null
  is_exhausted: boolean
  // 统一发放中心与玩家抽屉扩展字段
  is_next_deduct?: boolean
  remaining_requests?: number
  source_type?: string
  batch_id?: string | null
  revoked_at?: number | null
}

export interface UnifiedToken {
  player_id: string
  key: string
  masked_key: string
  name: string
  source: TokenSource
  storage: TokenStorage
  pool_id: string | null
  pool_title: string | null
  discord_id: string | null
  discord_username?: string | null
  discord_display_name?: string | null
  group_id: string
  allowed_models: string[] | null
  unlimited_quota: boolean
  quota_requests: number
  used_requests: number
  model_quotas: Record<string, number>
  used_model_quotas: Record<string, number>
  rpm_limit: number
  max_concurrency: number
  enabled: boolean
  created_at: number
  created_at_text?: string | null
  expires_at: number | null
  is_expired: boolean
  active_grants?: TokenGrant[]
}

export interface CreateTokenPayload {
  name: string
  key?: string | null
  group_id?: string
  allowed_models?: string[] | null
  unlimited_quota?: boolean
  quota_requests?: number
  model_quotas?: Record<string, number>
  rpm_limit?: number
  max_concurrency?: number
  enabled?: boolean
  expires_at?: number | string | null
  ttl_hours?: number | null
  persist_to_config?: boolean
}

export interface UpdateTokenPayload {
  name?: string
  group_id?: string
  allowed_models?: string[] | null
  unlimited_quota?: boolean
  quota_requests?: number
  model_quotas?: Record<string, number>
  rpm_limit?: number
  max_concurrency?: number
  enabled?: boolean
  expires_at?: number | string | null
  reset_usage?: boolean
}

export interface GeSyncResult {
  ok: boolean
  skipped: boolean
  synced: number
  reason: string | null
}

export type ModelChannel = 'pg' | 'ge' | 'ext'

export interface ExternalConfig {
  name: string
  model_id: string
  target_model: string
  base_url: string
  outbound_mode: 'direct' | 'proxy'
  rpm_limit: number
  max_concurrency: number
  max_requests: number
  used_requests: number
  max_tokens: number
  used_tokens: number
  expires_at: number | null
  enabled: boolean
}

export interface ExternalUpstream extends ExternalConfig {
  id: string
  masked_key: string
  inflight: number
  rpm: number
  status: 'ok' | 'exhausted' | 'tripped' | 'expired' | 'disabled'
  tripped_at: number | null
  tripped_reason: string
}

export interface ExternalCreate extends ExternalConfig {
  api_key: string
  public_pool_credit: number
  public_pool_expires_at: number | null
  public_note: string
}

export type ExternalUpdate = Partial<ExternalConfig & { api_key: string; clear_trip: boolean }>

export interface AvailableModelItem {
  id: string
  bare_id?: string
  channel: ModelChannel
  display_name: string
}

export interface AvailableModelsCatalog {
  patterns: string[]
  pg_models: AvailableModelItem[]
  ge_models: AvailableModelItem[]
  external_models?: AvailableModelItem[]
  items: AvailableModelItem[]
}

export type LotteryPoolMode = 'scheduled' | 'instant'
export type LotteryPoolStatus = 'upcoming' | 'open' | 'drawn' | 'cancelled'
export type LotteryEntryStatus = 'registered' | 'won' | 'lost'
export type LotteryPoolVisibility = 'auto' | 'hidden' | 'visible'

export interface LotteryDisplaySettings {
  history_hide_after_hours: number
}

export interface LotteryEntry {
  pool_evidence_peers?: Array<Omit<EvidencePeer, 'shared_gateways' | 'level'> & {
    level: 'strong' | 'suspected'
  }>
  pool_id: string
  discord_id: string
  username: string
  display_name: string
  joined_at: number
  join_ip: string | null
  join_country: string
  same_ip_in_pool: number
  status: LotteryEntryStatus
  issued_key: string | null
}

export interface LotteryPool {
  id: string
  title: string
  description: string
  mode: LotteryPoolMode
  status: LotteryPoolStatus
  signup_start_at: number | null
  draw_at: number
  winner_count: number
  win_probability: number | null
  allowed_role_ids: string[]
  allowed_models: string[]
  reward_total_requests: number
  reward_model_quotas: Record<string, number>
  reward_quota_day?: boolean
  reward_key_ttl_hours: number
  reward_rpm: number
  reward_max_concurrency: number
  created_at: number
  updated_at: number
  drawn_at: number | null
  public_visibility?: LotteryPoolVisibility
  public_visible?: boolean
  public_auto_hide_at?: number | null
  signup_count: number
  won_count: number
  remaining_slots: number
  winners?: LotteryEntry[]
}

export interface LotteryPoolDetail extends LotteryPool {
  entries: LotteryEntry[]
  winners: LotteryEntry[]
}

export interface SaveLotteryPoolPayload {
  title: string
  description: string
  mode: LotteryPoolMode
  signup_start_at: string | number | null
  draw_at: string | number
  winner_count: number
  win_probability?: number | null
  allowed_role_ids: string[]
  allowed_models: string[]
  reward_total_requests: number
  reward_model_quotas: Record<string, number>
  reward_quota_day?: boolean
  reward_key_ttl_hours: number
  reward_rpm: number
  reward_max_concurrency: number
}

export interface AnalyticsTotals {
  requests: number
  ok: number
  error: number
  prompt_tokens: number
  completion_tokens: number
  reasoning_tokens: number
  total_tokens: number
}

export interface ChannelAnalyticsBucket {
  requests: number
  ok: number
  error: number
  total_tokens: number
}

export interface CallerAnalyticsRow {
  caller: string
  requests: number
  ok: number
  error: number
  total_tokens: number
}

export interface ModelAnalyticsRow {
  channel: ModelChannel
  model: string
  requests: number
  ok: number
  error: number
  total_tokens: number
}

export interface DailyAnalyticsRow {
  date: string
  pg_requests: number
  ge_requests: number
  ext_requests: number
  total_tokens: number
}

export interface UsageAnalyticsResponse {
  days: number
  generated_at: string
  totals: AnalyticsTotals
  by_channel: {
    pg: ChannelAnalyticsBucket
    ge: ChannelAnalyticsBucket
    ext: ChannelAnalyticsBucket
  }
  by_caller: CallerAnalyticsRow[]
  by_model: ModelAnalyticsRow[]
  daily_series: DailyAnalyticsRow[]
}

export interface FailureSlotErrorContext {
  http_status: number
  error_code: string | null
  error_message: string | null
  finish_reason: string | null
  account_id: string | null
  upstream_body: string | null
}

export interface FailureSlotInspection {
  requested_model: string
  resolved_model: string | null
  gateway_flags: {
    stream: boolean
    fake_stream: boolean
    anti_truncation: boolean
    auto_yield_reason: string | null
  }
  client_params: Record<string, unknown>
  tools_and_schema: {
    tool_count: number
    tool_names: string[]
    tool_choice: unknown
    response_format_type: unknown
    json_schema_name: unknown
  }
  message_topology: {
    message_count: number
    role_preview: string[]
    text_chars: number
    image_count: number
    detected_markers: string[]
  }
}

export interface FailureSlotSummary {
  slot_id: string
  ts: number
  time: string
  caller: string
  protocol: string
  path: string
  failure_kind: string
  duration_ms: number
  inspection: FailureSlotInspection
  error_context: FailureSlotErrorContext
  truncation?: {
    original_bytes: number
    omitted_messages: number
  }
}

export interface FailureSlotDetail extends FailureSlotSummary {
  request_payload?: Record<string, unknown>
}

export interface FailureSlotGroup {
  caller: string
  items: FailureSlotSummary[]
}

export interface FailureSlotsResponse {
  capacity: number
  groups: FailureSlotGroup[]
}

// ═══════════════════════════════════════════════════════════════════════════
// 统一管理面板新增类型契约（容量引擎 / 发放中心 / 玩家账本 / 统一调用与总览）
// ═══════════════════════════════════════════════════════════════════════════

export type QuotaResetMode = 'fixed_bjt_16' | 'pacific_midnight'
export type CapacityVerdict = 'green' | 'yellow' | 'red'
export type BottleneckKind = 'tokens' | 'requests' | 'none'

export interface PgResetInfo {
  mode: QuotaResetMode | string
  timezone: string
  hour: number
  minute: number
  quota_date: string
  next_reset_at: number
  seconds_remaining: number
}

export interface GeStatusInfo {
  online: boolean
  reachable: boolean
  source: string
  quota_daily: number
  used_today: number
  answered_today: number
  skipped_today: number
  remaining_today: number
  inflight: number
  next_reset_at: number
  seconds_remaining: number
  stale: boolean
}

export interface CapacityModelSupply {
  unlimited?: boolean
  unlimited_requests?: boolean
  accounts_total: number
  accounts_healthy: number
  accounts_locked: number
  accounts_offline: number
  request_limit_total: number
  token_limit_total: number
  used_requests_today: number
  used_tokens_today: number
  count_503_today: number
  loss_503_requests: number
  loss_locked_requests: number
  remaining_requests_raw: number
  remaining_tokens_raw: number
  breakeven_tokens: number
  avg_tokens_per_call: number
  p75_tokens_per_call: number
  sample_count: number
  effective_remaining: number
  single_account_avg_effective: number
  bottleneck: BottleneckKind | string
}

export interface CapacityModelLiabilities {
  granted_unspent: number
  permanent_unspent: number
  shared_max_exposure: number
  pending_lottery: number
  pending_schedule: number
  next_window_pending: number
  pending_redeem: number
  public_pool_unspent: number
  outstanding_total: number
  player_consumed_today: number
  redemption_rate: number
  expected_pressure_today: number
}

export interface CapacityModelEvaluation {
  safe_capacity: number
  safe_to_issue: number
  full_utilization_ratio: number
  expected_utilization_ratio: number
  verdict: CapacityVerdict | string
}

export interface CapacityAccountBreakdown {
  account_id: string
  name: string
  tier: string
  enabled: boolean
  healthy: boolean
  status: 'healthy' | 'locked' | 'offline' | 'disabled' | string
  status_reason: string
  extension_connected: boolean
  proxy_ok: boolean
  last_used: number | null
  inflight: number
  req_limit: number
  req_used: number
  count_503: number
  loss_503: number
  calibrated_req_offset: number
  req_remaining: number
  tok_limit: number
  tok_used: number
  tok_remaining: number
  effective_remaining: number
  bottleneck: BottleneckKind | string
  is_calibrated: boolean
}

export interface CapacityModelRow {
  channel: ModelChannel
  model: string
  display_name: string
  supply: CapacityModelSupply
  liabilities: CapacityModelLiabilities
  evaluation: CapacityModelEvaluation
  accounts: CapacityAccountBreakdown[]
}

export interface CapacitySnapshot {
  as_of: number
  k503: number
  reserve_ratio: number
  inflight_total: number
  pg_inflight: number
  ge_inflight: number
  ext_inflight: number
  pg_reset: PgResetInfo
  ge_status: GeStatusInfo
  attention_accounts_count: number
  models: CapacityModelRow[]
}

export interface CapacitySettingsPayload {
  k503?: number
  reserve_ratio?: number
  reset_mode?: QuotaResetMode
}

export interface CalibrateCapacityPayload {
  account_id: string
  model: string
  actual_remaining_requests?: number | null
  actual_remaining_tokens?: number | null
  clear?: boolean
}

// ─── 2.2 额度发放中心 ───

export type IssuanceMethod = 'lottery' | 'direct' | 'redeem' | 'game'

export interface IssuancePreviewPayload {
  method: IssuanceMethod | string
  recipient_count: number
  quota_requests: number
  allowed_models: string[]
  model_quotas?: Record<string, number>
  ttl_hours?: number | null
  expires_at?: number | string | null
  draw_at?: number | string | null
  exclude_pool_id?: string | null
  exclude_public_group_id?: string | null
}

export interface IssuancePreviewTarget {
  channel: ModelChannel
  unlimited?: boolean
  model: string
  display_name: string
  effective_remaining: number
  safe_capacity: number
  existing_outstanding: number
  projected_outstanding: number
  full_utilization_ratio: number
  expected_pressure: number
  expected_utilization_ratio: number
  after_safe_to_issue: number
  max_safe_recipients: number
  additional_safe_recipients: number
  n_minus_1_account_margin: number
  verdict: CapacityVerdict | string
}

export interface IssuancePreviewResponse {
  projected_issuance: number
  evaluates_next_period: boolean
  period_note: string | null
  crosses_reset: boolean
  today_window_fraction: number
  cross_reset_note: string | null
  throughput_warning: string | null
  targets: IssuancePreviewTarget[]
  warnings: string[]
}

export type DirectTargetMode = 'players' | 'group' | 'fault_window'

export interface DirectIssuancePayload {
  source_type?: 'direct' | 'compensation' | 'game' | string
  title: string
  target_mode: DirectTargetMode
  player_identifiers?: string[]
  group_id?: string | null
  fault_window_start?: number | string | null
  fault_window_end?: number | string | null
  allowed_models: string[]
  quota_requests: number
  model_quotas?: Record<string, number>
  ttl_hours?: number | null
  expires_at?: number | string | null
  rpm_limit?: number
  max_concurrency?: number
  idempotency_key?: string | null
}

export interface DirectIssuanceResponse {
  ok: boolean
  batch_id: string
  recipient_count: number
  total_quota_issued: number
  grants_created: number
}

export interface IssuanceBatchItem {
  batch_id: string
  source_type: 'lottery' | 'direct' | 'redeem' | 'compensation' | 'game' | string
  source_id: string | null
  title: string
  created_at: number
  allowed_models: string[]
  per_recipient_quota: number
  recipient_count: number
  total_issued: number
  total_used: number
  total_revoked: number
  active_remaining: number
  expires_at: number | null
  revoked: boolean
}

export interface RevokeQuotaResponse {
  ok: boolean
  revoked_requests: number
}

export interface RedeemCodeCampaign {
  id: string
  code: string
  title: string
  max_claims: number
  claimed_count: number
  remaining_claims: number
  allowed_models: string[]
  quota_requests: number
  model_quotas?: Record<string, number>
  reward_quota_day?: boolean
  reward_ttl_hours: number
  expires_at: number | null
  enabled: boolean
  created_at: number
}

export interface CreateRedeemCodePayload {
  title: string
  code?: string | null
  max_claims: number
  allowed_models: string[]
  quota_requests: number
  model_quotas?: Record<string, number>
  reward_quota_day?: boolean
  reward_ttl_hours?: number
  expires_at?: number | string | null
}

export interface UpdateRedeemCodePayload {
  enabled?: boolean
  max_claims?: number
  title?: string
}

export interface MethodBudgetRule {
  enabled: boolean
  daily_model_caps: Record<string, number>
}

export type MethodBudgetsConfig = Record<string, MethodBudgetRule>

// ─── 2.3 玩家管理、模拟排障与去重全量 RP 请求原文 ───

export type PlayerListFilter = 'all' | 'external' | 'discord' | 'has_quota' | 'exhausted' | 'recent_error' | 'disabled' | 'shared_ip' | 'strong' | 'suspected' | 'pending_review'

export interface PlayerAvailableSummaryItem {
  model: string
  remaining: number
  expires_at: number | null
}

export interface PlayerListItem {
  evidence_summary: EvidenceSummary
  player_id: string
  discord_id: string | null
  display_name: string
  discord_username: string | null
  token_enabled: boolean
  unlimited_quota: boolean
  last_ip: string | null
  last_ip_at: number | null
  last_ip_country: string
  last_ip_source: string
  last_ua_summary: string
  distinct_ip_count: number
  shared_ip_user_count: number
  device_count: number
  shared_device_user_count: number
  related_user_count: number
  group_id: string
  group_name: string
  token_key: string
  key_Mask?: string
  key_mask?: string
  masked_key?: string
  key_suffix: string
  enabled: boolean
  source: string
  inflight: number
  max_concurrency: number
  rpm_limit: number
  used_today: number
  used_total: number
  errors_24h: number
  last_used_at: number | null
  nearest_expires_at: number | null
  available_summary: PlayerAvailableSummaryItem[]
  active_grants_count: number
}

export interface PlayersListQuery {
  q?: string
  filter?: PlayerListFilter
  limit?: number
  offset?: number
}

export interface PlayersListResponse {
  total: number
  items: PlayerListItem[]
}

export interface PlayerFailureSlotDigest {
  slot_id: string
  time: string | number
  ts?: number
  model: string
  status: number | string
  http_status?: number
  error_message: string | null
  settlement_label?: string
}

export interface PlayerRpSampleSummary {
  sample_id: string
  content_hash: string
  captured_at: number
  updated_at: number
  hit_count: number
  channel: 'pg' | 'ge' | string
  model: string
  protocol: string
  stream: boolean
  http_status: number
  message_count: number
  char_count: number
  detected_presets: string[]
}

export interface PlayerRpSampleDetail extends PlayerRpSampleSummary {
  request_payload: Record<string, unknown> | unknown
}

interface PlayerObservation {
  first_seen_at: number
  last_seen_at: number
  hit_count: number
  last_source: string
  last_ua: string
  ua_summary: string
}

interface RelatedAccount {
  discord_id: string
  display_name: string | null
  discord_username: string | null
  last_seen_at: number
}

export interface PlayerDetailResponse {
  evidence_summary: EvidenceSummary
  evidence_peers: EvidencePeers
  network_profiles: NetworkProfile[]
  environment_snapshots: Array<SnapshotMeta & { fields: Record<string, unknown>; observed: string[] }>
  rp_slots: RpSlotItem[]
  pin_overflows: number
  player: PlayerListItem
  ip_records: Array<PlayerObservation & { ip: string; country: string }>
  device_records: Array<PlayerObservation & {
    device_id: string
    last_ip: string
    last_country: string
  }>
  shared_ip_accounts: Array<RelatedAccount & {
    shared_ips: string[]
    shared_ip_countries: Record<string, string>
  }>
  shared_device_accounts: Array<RelatedAccount & {
    shared_devices: Array<{ device_id: string; last_seen_at: number }>
  }>
  visible_models: string[]
  grants: TokenGrant[]
  recent_calls: UnifiedCallItem[]
  failure_slots: PlayerFailureSlotDigest[]
  rp_samples: PlayerRpSampleSummary[]
}

export interface PlayerSimulatePayload {
  model: string
}

export interface PlayerSimulateResponse {
  allowed: boolean
  model: string
  base_model: string
  channel: 'pg' | 'ge' | string
  funding_source: string | null
  grant_id: string | null
  grant_title: string | null
  remaining_in_source: number | null
  reason_code: string
  explanation: string
}

// ─── 2.4 运营总览与统一调用流水 ───

export type OverviewWindow = 'quota_day' | 'bjt_day' | '1h' | '24h' | '7d'
export type CallsWindow = OverviewWindow | 'all'

export interface OverviewKpis {
  total_requests: number
  success_requests: number
  error_requests: number
  success_rate: number
  active_players: number
  charged_quota_total: number
  free_fault_total: number
  equivalent_cost_usd?: number
  pg_cost_usd?: number
  ge_cost_usd?: number
  ext_cost_usd?: number
  inflight_total: number
  pg_requests: number
  ge_requests: number
  ext_requests: number
  total_tokens: number
}

export interface OverviewHourlyPoint {
  hour_ts: number
  label: string
  pg_ok: number
  ge_ok: number
  ext_ok: number
  errors: number
}

export interface OverviewAlertItem {
  level: 'info' | 'warning' | 'error' | string
  code: string
  message: string
  target_route: string
}

export interface OverviewTopPlayerItem {
  player_id: string
  display_name: string
  requests: number
  charged: number
  errors: number
  total_tokens: number
}

export interface OverviewRecentFailureItem {
  request_id: string
  ts: number
  caller: string
  discord_id: string | null
  channel: 'pg' | 'ge' | string
  account_id: string | null
  account_name?: string | null
  model: string
  http_status: number
  error_message: string | null
  settlement_status: string
  settlement_label: string
}

export interface OverviewResponse {
  window: OverviewWindow | string
  window_start: number
  window_end: number
  headline: string
  kpis: OverviewKpis
  hourly_series: OverviewHourlyPoint[]
  alerts: OverviewAlertItem[]
  top_players: OverviewTopPlayerItem[]
  recent_failures: OverviewRecentFailureItem[]
}

export interface InflightCallItem {
  request_id: string
  caller: string
  discord_id: string | null
  channel: 'pg' | 'ge' | string
  account_id: string
  account_name?: string | null
  model: string
  elapsed_ms: number
  stage: string
  stream: boolean
}

export interface CallAttemptItem {
  seq: number
  account_id: string | null
  account_name: string | null
  http_status: number
  error_message: string | null
  duration_ms: number
}

export interface UnifiedCallItem {
  request_id: string
  started_at: number
  finished_at: number
  ttft_ms: number | null
  duration_ms: number
  caller: string
  discord_id: string | null
  key_suffix: string | null
  channel: 'pg' | 'ge' | string
  account_id: string | null
  account_name: string | null
  requested_model: string
  base_model: string
  protocol: string
  stream: boolean
  status: 'ok' | 'error' | 'aborted' | 'rejected' | string
  http_status: number
  error_message: string | null
  prompt_tokens: number
  reasoning_tokens: number
  completion_tokens: number
  cached_tokens: number
  total_tokens: number
  settlement_status: string
  settlement_delta: number
  settlement_label: string
  grant_id: string | null
  grant_title: string | null
  attempt_count: number
  attempts: CallAttemptItem[]
  failure_slot_id: string | null
}

export interface CallPlayerGroupRow {
  caller: string
  discord_id: string | null
  requests: number
  ok_count: number
  error_count: number
  charged_count: number
  free_count: number
  total_tokens: number
  last_call_at: number
}

export interface UnifiedCallsQuery {
  window?: CallsWindow
  channel?: '' | ModelChannel
  model?: string
  caller?: string
  account_id?: string
  status?: '' | 'ok' | 'error' | 'aborted' | 'rejected'
  settlement?: '' | 'charged' | 'free'
  group_by?: 'none' | 'player'
  limit?: number
  offset?: number
}

export interface CallAdmissionPauseState {
  paused: boolean
  message: string
  updated_at: number
}

export interface UnifiedCallsResponse {
  total: number
  inflight: InflightCallItem[]
  items: UnifiedCallItem[]
  player_groups?: CallPlayerGroupRow[]
  admission_pause?: CallAdmissionPauseState
}

export type EvidenceLevel = 'strong' | 'suspected' | 'public_overlap'
export type EvidenceGroup = 'identity' | 'network' | 'browser' | 'display' | 'graphics' | 'media' | 'locale' | 'runtime' | 'rp'
export type HitKind = 'gateway_echo' | 'dynamic_growth' | 'static_overlap'
export type Side = 'left' | 'right'

export interface Frequency {
  k: number
  n: number
  N: number
}

export interface EvidenceRuleHit extends Frequency {
  rule_code: 'R1' | 'R2' | 'R3' | 'M1' | 'M2' | 'M3' | 'M4'
  label: string
  field?: string
  reason?: HitKind | 'personal_quota'
  window?: [number, number]
  delta?: number
  note?: string
  markers?: string[]
  snapshots?: [number, number]
  blocks?: string[]
  requests?: Record<string, string>
  components?: string[]
  component_details?: Array<Pick<Frequency, 'k' | 'n'>>
  verified_direct?: boolean
}

export interface EvidenceSummary {
  strong_peer_count: number
  suspected_peer_count: number
  dismissed_peer_count: number
  shared_gateway_peer_count: number
  top_reasons: string[]
  pending_review_count: number
}

export interface EvidenceReview {
  subject_a: number
  subject_b: number
  verdict: string
  note: string
  updated_at: number
}

export type EvidencePeers = Record<EvidenceLevel | 'dismissed', EvidencePeer[]>

export interface EvidencePeer {
  display_name: string | null
  discord_username: string | null
  player_id: string
  level: EvidenceLevel
  rule_codes: string[]
  rules: EvidenceRuleHit[]
  shared_gateways: string[]
  review?: EvidenceReview | null
  pending_review: boolean
  dismissed: boolean
}

interface Observation {
  source: string
  first_at: number
  last_at: number
}
export interface NetworkProfile extends Frequency, Observation {
  ip: string
  ptr?: string
  snapshot_id?: number
  network_type?: 'fixed' | 'cgnat' | 'cellular' | 'education' | 'cloud' | 'unknown'
  known_proxy: boolean
  province?: string | null
  city?: string | null
  isp?: string | null
  country?: string | null
}

export interface SnapshotMeta extends Observation {
  snapshot_id: number
  hits: number
}

export interface RpSlotItem extends Partial<PlayerRpSampleSummary> {
  request_id: string
  sample_id: string
  content_hash: string
  captured_at: number
  updated_at: number
  hit_count: number
  flow_id: number | null
  branch_of: string | null
  has_body: number | boolean
  has_output: number | boolean
  state: string | null
  out_flags: number
  pins: Array<{ peer_player_id: string; pin_id: number; rule_code: string; expires_at: number; created_at: number }>
}

export interface PlayerPair {
  left_player_id: string
  right_player_id: string
}
export interface CompareRequest extends PlayerPair {
  left_snapshot_id?: number | null
  right_snapshot_id?: number | null
}
export interface PayloadsRequest extends PlayerPair {
  left_request_id?: string | null
  right_request_id?: string | null
  left_sample_id?: string | null
  right_sample_id?: string | null
}
export type ReviewRequest = PlayerPair & Pick<EvidenceReview, 'verdict' | 'note'>

export interface ComparedField {
  field: string
  left: (Observation & Frequency & { value: unknown }) | null
  right: (Observation & Frequency & { value: unknown }) | null
  classification: 'rare' | 'common' | 'different' | 'unobserved'
}

export interface EvidenceComparison {
  summary: { level: EvidenceLevel; rules: EvidenceRuleHit[] }
  groups: Array<{ group: EvidenceGroup; fields: ComparedField[] }>
  left_snapshot_id: number | null
  right_snapshot_id: number | null
  snapshots: Record<Side, SnapshotMeta[]>
  rp_slots: Record<Side, RpSlotItem[]>
  recommendations: Array<Record<string, string>>
  review: EvidenceReview | null
  pending_review: boolean
  dismissed: boolean
}

export interface RpPayload {
  player_id: string
  request_id: string
  sample_id: string
  request_payload: Record<string, unknown> | null
  out_text: string
  out_flags: number
}
export interface RpLocation {
  message_index: number
  start: number
  end: number
}
export interface RpInterval extends Frequency {
  kind: number
  classification: HitKind
  left: RpLocation[]
  right: RpLocation[]
}
export interface RpComparison {
  left: RpPayload
  right: RpPayload
  alignment: Array<{
    left: number | null
    right: number | null
    classification: HitKind | 'modified' | 'single_side'
  }>
  intervals: RpInterval[]
  blocks: Array<Frequency & { kind: number; classification: string }>
}

export interface PoolLimits {
  rpm_limit: number
  max_concurrency: number
}

export interface PublicClaimPolicy {
  window_minutes: number
  window_limit: number
  hold_limit: number
}

export interface PublicPoolGroup extends PublicClaimPolicy {
  id: string
  name: string
  models: string[]
  auto_drop_enabled: boolean
  drop_time_bjt: string
  daily_amount: number
  model_amounts: Record<string, number>
  last_drop_date: string
}

export interface PublicPoolSettings extends PoolLimits {
  enabled: boolean
  model_limits: Record<string, PoolLimits>
  groups: PublicPoolGroup[]
  ungrouped_policy: PublicClaimPolicy
}

export interface PublicPool extends PublicPoolSettings {
  inflight: number
  models: { model: string; remaining: number; used: number; total: number; inflight: number }[]
}

export type NoteStatus = 'all' | 'active' | 'expired'
export type ClearNotes = { ids: number[] } | { scope: NoteStatus }

export interface PublicNoteInput {
  content: string
  author?: string
  model?: string
  amount?: number
  expires_at?: number | null
}

export interface PublicNote extends Required<PublicNoteInput> {
  id: number
  discord_id: string | null
  created_at: number
  updated_at: number
}

export type PublicClaimWindow = 'quota_day' | '24h' | '7d' | 'all'

export interface PublicClaimModelTotal {
  model: string
  amount: number
}

export interface PublicClaimFullRound {
  round_index: number
  amount: number
  claim_count: number
  started_at: number
  ended_at: number
  duration_sec: number
  fast_full: boolean
  streak: number
  continues_prev_full: boolean
  in_consecutive_full: boolean
}

export interface PublicClaimEventItem {
  id: number
  model: string
  amount: number
  claimed_at: number
  interval_prev_sec: number | null
  full_round_index: number | null
  fast_full: boolean
  in_consecutive_full: boolean
  continues_prev_full: boolean
}

export interface PublicClaimUserGroup {
  discord_id: string
  display_name: string
  discord_username: string
  total_amount: number
  claim_count: number
  first_claimed_at: number
  last_claimed_at: number
  min_interval_sec: number | null
  full_round_count: number
  fast_full_count: number
  consecutive_full_count: number
  max_consecutive_full: number
  has_fast_full: boolean
  has_consecutive_full: boolean
  is_red_flagged: boolean
  models: PublicClaimModelTotal[]
  full_rounds: PublicClaimFullRound[]
  claims: PublicClaimEventItem[]
}

export interface PublicClaimsResponse {
  window: PublicClaimWindow
  window_start: number
  as_of: number
  user_count: number
  total_claims: number
  total_amount: number
  red_flagged_user_count: number
  fast_full_user_count: number
  consecutive_full_user_count: number
  users: PublicClaimUserGroup[]
}
