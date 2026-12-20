export interface SystemConfig {
  port: number
  signer_mode?: string
  signer_ready?: boolean
  signer_running?: boolean
  proxy_configured: boolean
  auth_enabled: boolean
  yaml_content: string
  log_level?: string
  dump_requests?: boolean
  debug_env_active?: boolean
  dump_to_file?: boolean
  dump_dir?: string
}
export interface UpdateLoggingConfigRequest {
  level?: string
  dump_requests?: boolean
  dump_to_file?: boolean
  dump_dir?: string
}
export interface UpdateLoggingConfigResponse {
  ok: boolean
  log_level: string
  dump_requests: boolean
  debug_env_active: boolean
  dump_to_file: boolean
  dump_dir: string
}

export interface HealthCheckResponse {
  status: string
}
export interface ApiKeyItem {
  name: string
  key: string
  created_at?: string | null
}

export interface CreateApiKeyRequest {
  name?: string
  key?: string
}

export interface UpdateApiKeyRequest {
  name: string
}

export interface CallRecordItem {
  id: string
  timestamp: string
  endpoint: string
  model: string
  account_id: string
  account_name: string
  auth_user: string
  tier: string
  status: 'success' | 'rate_limited' | 'error' | string
  http_status: number
  stream: boolean
  duration_ms: number
  ttft_ms?: number | null
  prompt_tokens: number
  completion_tokens: number
  reasoning_tokens: number
  cached_tokens: number
  total_tokens: number
  finish_reason?: string | null
  error_message: string
  cooldown_seconds?: number | null
  limit_unit: string
  limit_value?: number | null
  dimension?: string
}

export interface CallRecordsSummary {
  total: number
  success: number
  rate_limited: number
  error: number
  total_tokens: number
  avg_duration_ms: number
  avg_ttft_ms?: number | null
}

export interface CallRecordsAccountOption {
  id: string
  name: string
  auth_user: string
}

export interface CallRecordsResponse {
  total: number
  limit: number
  offset: number
  items: CallRecordItem[]
  summary: CallRecordsSummary
  models: string[]
  accounts: CallRecordsAccountOption[]
}

export interface CallRecordsQuery {
  limit?: number
  offset?: number
  status?: string
  model?: string
  account_id?: string
  search?: string
}

export interface CookieKeepaliveConfig {
  enabled: boolean
  interval_minutes: number
  extension_interval_minutes: number
  refresh_on_expired: boolean
}

export interface CookieKeepaliveAccountRow {
  id: string
  name?: string | null
  email?: string | null
  auth_user: string
  enabled: boolean
  needs_verification: boolean
  rotated_at?: number | null
  age_minutes?: number | null
  ok?: boolean
  changed?: boolean
  status?: number | null
  error?: string | null
  note?: string | null
  checked_at?: number | null
  checked_at_text?: string | null
}

export interface PoolCookiesResponse {
  config: CookieKeepaliveConfig
  running: boolean
  last_run?: number | null
  last_run_text?: string | null
  last_duration_ms?: number | null
  ok: number
  failed: number
  changed: number
  rows: CookieKeepaliveAccountRow[]
}

export interface UpdatePoolCookiesRequest {
  enabled?: boolean
  interval_minutes?: number
  extension_interval_minutes?: number
  refresh_on_expired?: boolean
}

export interface UpdatePoolCookiesResponse {
  ok: boolean
  config: CookieKeepaliveConfig
  status: Omit<PoolCookiesResponse, 'config'>
}

export interface PoolCookiesRefreshResponse {
  ok: boolean
  ok_count?: number
  failed_count?: number
  changed_count?: number
  summary?: string | null
  error?: string | null
}

export interface ExtensionInstanceInfo {
  instance_id: string
  browser_hint?: string | null
  browser_label?: string | null
  extension_version?: string | null
  last_seen_age_seconds?: number | null
}

export interface ExtensionLastSyncResult {
  ok?: boolean
  message?: string | null
  error?: string | null
  updated_count?: number
  imported_count?: number
  changed_count?: number
}

export interface ExtensionStatusResponse {
  connected: boolean
  connected_count: number
  connected_instances: ExtensionInstanceInfo[]
  last_seen_at?: number | null
  last_seen_age_seconds?: number | null
  extension_id: string
  extension_version?: string | null
  browser_hint?: string | null
  last_sync_at?: number | null
  last_sync_result?: ExtensionLastSyncResult | null
  pg_url: string
}

export interface ExtensionTriggerRequest {
  account_id?: string | null
  instance_id?: string | null
  force_tab?: boolean
  mode?: 'update_only' | 'import_all'
  name_prefix?: string
  group?: string
  reason?: string
}

export interface ExtensionInstanceFailure {
  instance_id: string
  browser_label?: string | null
  error: string
  needs_login?: boolean
  timed_out?: boolean
}

export interface ExtensionTriggerResponse {
  ok: boolean
  via?: string
  updated_count?: number
  imported_count?: number
  changed_count?: number
  failed_count?: number
  failures?: ExtensionInstanceFailure[]
  error_summary?: string | null
  partial_timeout?: boolean
  timed_out_count?: number
  message?: string | null
  error?: string | null
}
