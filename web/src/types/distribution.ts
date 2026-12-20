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
}

export interface UnifiedToken {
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

export interface AvailableModelItem {
  id: string
  bare_id?: string
  channel: 'pg' | 'ge'
  display_name: string
}

export interface AvailableModelsCatalog {
  patterns: string[]
  pg_models: AvailableModelItem[]
  ge_models: AvailableModelItem[]
  items: AvailableModelItem[]
}

export type LotteryPoolMode = 'scheduled' | 'instant'
export type LotteryPoolStatus = 'upcoming' | 'open' | 'drawn' | 'cancelled'
export type LotteryEntryStatus = 'registered' | 'won' | 'lost'

export interface LotteryEntry {
  pool_id: string
  discord_id: string
  username: string
  display_name: string
  joined_at: number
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
  reward_key_ttl_hours: number
  reward_rpm: number
  reward_max_concurrency: number
  created_at: number
  updated_at: number
  drawn_at: number | null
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
  channel: 'pg' | 'ge'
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
  total_tokens: number
}

export interface UsageAnalyticsResponse {
  days: number
  generated_at: string
  totals: AnalyticsTotals
  by_channel: {
    pg: ChannelAnalyticsBucket
    ge: ChannelAnalyticsBucket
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
