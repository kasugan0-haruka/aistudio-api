import { request } from './client.ts'
import type {
  AvailableModelsCatalog,
  ClearNotes,
  NoteStatus,
  PublicClaimWindow,
  PublicClaimsResponse,
  PublicNote,
  PublicNoteInput,
  PublicPool,
  PublicPoolSettings,
  CallAdmissionPauseState,
  CalibrateCapacityPayload,
  CapacitySettingsPayload,
  CapacitySnapshot,
  CreateGroupPayload,
  CreateRedeemCodePayload,
  CreateTokenPayload,
  DirectIssuancePayload,
  DirectIssuanceResponse,
  ExternalCreate,
  ExternalUpdate,
  ExternalUpstream,
  FailureSlotDetail,
  FailureSlotsResponse,
  GeSyncResult,
  IdentityGroup,
  IssuanceBatchItem,
  IssuancePreviewPayload,
  IssuancePreviewResponse,
  LotteryPool,
  LotteryPoolDetail,
  MethodBudgetsConfig,
  OverviewResponse,
  OverviewWindow,
  CompareRequest,
  EvidenceComparison,
  EvidenceReview,
  PayloadsRequest,
  ReviewRequest,
  RpComparison,
  RpLocation,
  PlayerDetailResponse,
  PlayerRpSampleDetail,
  PlayerSimulatePayload,
  PlayerSimulateResponse,
  PlayersListQuery,
  PlayersListResponse,
  RedeemCodeCampaign,
  RevokeQuotaResponse,
  SaveLotteryPoolPayload,
  UnifiedCallsQuery,
  UnifiedCallsResponse,
  UnifiedToken,
  UpdateGroupPayload,
  UpdateRedeemCodePayload,
  UpdateTokenPayload,
  UsageAnalyticsResponse,
} from '@/types/distribution.ts'

function buildQueryString(params: Record<string, string | number | boolean | null | undefined>): string {
  const usp = new URLSearchParams()
  for (const [k, v] of Object.entries(params)) {
    if (v === undefined || v === null || v === '') continue
    usp.set(k, String(v))
  }
  const qs = usp.toString()
  return qs ? `?${qs}` : ''
}

const notesUrl = '/api/distribution/public-pool/notes'
const externalUrl = '/api/distribution/external-upstreams'

export const distributionApi = {
  listExternal: () => request<{ items: ExternalUpstream[] }>(externalUrl),
  createExternal: (payload: ExternalCreate) =>
    request<ExternalUpstream>(externalUrl, { method: 'POST', body: JSON.stringify(payload) }),
  updateExternal: (id: string, payload: ExternalUpdate) =>
    request<ExternalUpstream>(externalUrl + '/' + id, { method: 'PUT', body: JSON.stringify(payload) }),
  deleteExternal: (id: string) => request<{ ok: boolean }>(externalUrl + '/' + id, { method: 'DELETE' }),
  probeExternal: (id: string) =>
    request<{ ok: boolean; http_status: number; duration_ms: number; error: string }>(
      externalUrl + '/' + id + '/probe', { method: 'POST' }
    ),

  getPublicPool: () => request<PublicPool>('/api/distribution/public-pool'),
  savePublicPool: (settings: PublicPoolSettings) => request<PublicPool>('/api/distribution/public-pool', {
    method: 'PUT', body: JSON.stringify(settings),
  }),
  addPublicCredit: (model: string, amount: number, expires_at: string | null) =>
    request<PublicPool>('/api/distribution/public-pool/add', {
      method: 'POST', body: JSON.stringify({ model, amount, expires_at }),
    }),
  clearPublicCredit: (model: string) => request<PublicPool>('/api/distribution/public-pool/clear', {
    method: 'POST', body: JSON.stringify({ model }),
  }),
  topupPublicGroup: (id: string) =>
    request<PublicPool>(`/api/distribution/public-pool/groups/${encodeURIComponent(id)}/topup`, { method: 'POST' }),
  clearPublicGroup: (id: string) =>
    request<PublicPool>(`/api/distribution/public-pool/groups/${encodeURIComponent(id)}/clear`, { method: 'POST' }),
  getPublicClaims: (window: PublicClaimWindow = 'quota_day', q = '', model = '') =>
    request<PublicClaimsResponse>(
      '/api/distribution/public-pool/claims' + buildQueryString({ window, q, model })
    ),
  getPublicNotes: (q = '', status: NoteStatus = 'all') =>
    request<{ items: PublicNote[] }>(notesUrl + buildQueryString({ q, status })),
  addPublicNote: (note: PublicNoteInput) =>
    request<PublicNote>(notesUrl, { method: 'POST', body: JSON.stringify(note) }),
  editPublicNote: (id: number, note: Partial<PublicNoteInput>) =>
    request<PublicNote>(notesUrl + '/' + id, { method: 'PUT', body: JSON.stringify(note) }),
  deletePublicNote: (id: number) => request<{ deleted: number }>(notesUrl + '/' + id, { method: 'DELETE' }),
  clearPublicNotes: (target: ClearNotes) =>
    request<{ deleted: number }>(notesUrl + '/clear', { method: 'POST', body: JSON.stringify(target) }),

  // ─── Identity Groups ───
  async listGroups(): Promise<IdentityGroup[]> {
    const res = await request<{ items: IdentityGroup[] }>('/api/distribution/groups')
    return res.items || []
  },

  createGroup(payload: CreateGroupPayload): Promise<IdentityGroup> {
    return request<IdentityGroup>('/api/distribution/groups', {
      method: 'POST',
      body: JSON.stringify(payload),
    })
  },

  updateGroup(groupId: string, payload: UpdateGroupPayload): Promise<IdentityGroup> {
    return request<IdentityGroup>(`/api/distribution/groups/${encodeURIComponent(groupId)}`, {
      method: 'PUT',
      body: JSON.stringify(payload),
    })
  },

  deleteGroup(groupId: string): Promise<{ ok: boolean }> {
    return request<{ ok: boolean }>(`/api/distribution/groups/${encodeURIComponent(groupId)}`, {
      method: 'DELETE',
    })
  },

  // ─── Unified Tokens & GE Sync ───
  async listTokens(): Promise<UnifiedToken[]> {
    const res = await request<{ items: UnifiedToken[] }>('/api/distribution/tokens')
    return res.items || []
  },

  createToken(payload: CreateTokenPayload): Promise<UnifiedToken> {
    return request<UnifiedToken>('/api/distribution/tokens', {
      method: 'POST',
      body: JSON.stringify(payload),
    })
  },

  getAccount(playerId: string): Promise<UnifiedToken> {
    return request<UnifiedToken>(`/api/distribution/accounts/${encodeURIComponent(playerId)}`)
  },

  updateAccount(playerId: string, payload: UpdateTokenPayload): Promise<UnifiedToken> {
    return request<UnifiedToken>(`/api/distribution/accounts/${encodeURIComponent(playerId)}`, {
      method: 'PUT',
      body: JSON.stringify(payload),
    })
  },

  deleteAccount(playerId: string): Promise<{ ok: boolean }> {
    return request<{ ok: boolean }>(`/api/distribution/accounts/${encodeURIComponent(playerId)}`, {
      method: 'DELETE',
    })
  },

  rotateAccount(playerId: string): Promise<UnifiedToken> {
    return request<UnifiedToken>(`/api/distribution/accounts/${encodeURIComponent(playerId)}/rotate`, {
      method: 'POST',
    })
  },

  updateToken(tokenKey: string, payload: UpdateTokenPayload): Promise<UnifiedToken> {
    return request<UnifiedToken>(`/api/distribution/tokens/${encodeURIComponent(tokenKey)}`, {
      method: 'PUT',
      body: JSON.stringify(payload),
    })
  },

  deleteToken(tokenKey: string): Promise<{ ok: boolean }> {
    return request<{ ok: boolean }>(`/api/distribution/tokens/${encodeURIComponent(tokenKey)}`, {
      method: 'DELETE',
    })
  },

  rotateToken(tokenKey: string): Promise<UnifiedToken> {
    return request<UnifiedToken>(
      `/api/distribution/tokens/${encodeURIComponent(tokenKey)}/rotate`,
      {
        method: 'POST',
      }
    )
  },

  deleteGrant(grantId: string): Promise<{ ok: boolean }> {
    return request<{ ok: boolean }>(
      `/api/distribution/grants/${encodeURIComponent(grantId)}`,
      {
        method: 'DELETE',
      }
    )
  },

  revokeGrant(grantId: string): Promise<RevokeQuotaResponse> {
    return request<RevokeQuotaResponse>(
      `/api/distribution/grants/${encodeURIComponent(grantId)}/revoke`,
      {
        method: 'POST',
      }
    )
  },

  syncGeKeys(): Promise<GeSyncResult> {
    return request<GeSyncResult>('/api/distribution/ge/sync', {
      method: 'POST',
    })
  },

  // ─── Model Catalog (PG + GE) ───
  getAvailableModels(): Promise<AvailableModelsCatalog> {
    return request<AvailableModelsCatalog>('/api/distribution/available-models')
  },

  // ─── Lottery Pools ───
  async listPools(): Promise<LotteryPool[]> {
    const res = await request<{ items: LotteryPool[] }>('/api/distribution/pools')
    return res.items || []
  },

  getLotterySettings(): Promise<{ history_hide_after_hours: number }> {
    return request<{ history_hide_after_hours: number }>('/api/distribution/pools/settings')
  },

  updateLotterySettings(payload: {
    history_hide_after_hours: number
  }): Promise<{ history_hide_after_hours: number }> {
    return request<{ history_hide_after_hours: number }>('/api/distribution/pools/settings', {
      method: 'PUT',
      body: JSON.stringify(payload),
    })
  },

  setPoolVisibility(
    poolId: string,
    payload: { hidden?: boolean; visibility?: 'auto' | 'hidden' | 'visible' }
  ): Promise<LotteryPool> {
    return request<LotteryPool>(
      `/api/distribution/pools/${encodeURIComponent(poolId)}/visibility`,
      {
        method: 'POST',
        body: JSON.stringify(payload),
      }
    )
  },

  getPoolDetail(poolId: string): Promise<LotteryPoolDetail> {
    return request<LotteryPoolDetail>(`/api/distribution/pools/${encodeURIComponent(poolId)}`)
  },

  createPool(payload: SaveLotteryPoolPayload): Promise<LotteryPool> {
    return request<LotteryPool>('/api/distribution/pools', {
      method: 'POST',
      body: JSON.stringify(payload),
    })
  },

  updatePool(poolId: string, payload: Partial<SaveLotteryPoolPayload>): Promise<LotteryPool> {
    return request<LotteryPool>(`/api/distribution/pools/${encodeURIComponent(poolId)}`, {
      method: 'PUT',
      body: JSON.stringify(payload),
    })
  },

  drawPoolNow(poolId: string): Promise<LotteryPoolDetail> {
    return request<LotteryPoolDetail>(`/api/distribution/pools/${encodeURIComponent(poolId)}/draw-now`, {
      method: 'POST',
    })
  },

  cancelPool(poolId: string): Promise<LotteryPool> {
    return request<LotteryPool>(`/api/distribution/pools/${encodeURIComponent(poolId)}/cancel`, {
      method: 'POST',
    })
  },

  deletePool(poolId: string): Promise<{ ok: boolean }> {
    return request<{ ok: boolean }>(`/api/distribution/pools/${encodeURIComponent(poolId)}`, {
      method: 'DELETE',
    })
  },

  // ─── Analytics & Failure Slots ───
  getAnalytics(days = 7): Promise<UsageAnalyticsResponse> {
    return request<UsageAnalyticsResponse>(`/api/distribution/analytics?days=${days}`)
  },

  getFailureSlots(): Promise<FailureSlotsResponse> {
    return request<FailureSlotsResponse>('/api/pool/failure-slots')
  },

  getFailureSlotDetail(slotId: string): Promise<FailureSlotDetail> {
    return request<FailureSlotDetail>(`/api/pool/failure-slots/${encodeURIComponent(slotId)}`)
  },

  clearFailureSlots(caller?: string): Promise<{ ok: boolean; cleared: number }> {
    const qs = caller ? `?caller=${encodeURIComponent(caller)}` : ''
    return request<{ ok: boolean; cleared: number }>(`/api/pool/failure-slots${qs}`, {
      method: 'DELETE',
    })
  },

  // ─── 2.1 容量评估与供需账本 ───
  getCapacity(params?: { k503?: number; reserve_ratio?: number }): Promise<CapacitySnapshot> {
    const qs = buildQueryString({
      k503: params?.k503,
      reserve_ratio: params?.reserve_ratio,
    })
    return request<CapacitySnapshot>(`/api/distribution/capacity${qs}`)
  },

  updateCapacitySettings(payload: CapacitySettingsPayload): Promise<CapacitySnapshot> {
    return request<CapacitySnapshot>('/api/distribution/capacity/settings', {
      method: 'POST',
      body: JSON.stringify(payload),
    })
  },

  calibrateCapacity(payload: CalibrateCapacityPayload): Promise<{ ok: boolean }> {
    return request<{ ok: boolean }>('/api/distribution/capacity/calibrate', {
      method: 'POST',
      body: JSON.stringify(payload),
    })
  },

  // ─── 2.2 额度发放中心（预演、直充/补偿、批次、口令兑换码、预算闸） ───
  previewIssuance(payload: IssuancePreviewPayload): Promise<IssuancePreviewResponse> {
    return request<IssuancePreviewResponse>('/api/distribution/issuance/preview', {
      method: 'POST',
      body: JSON.stringify(payload),
    })
  },

  issueDirect(payload: DirectIssuancePayload): Promise<DirectIssuanceResponse> {
    return request<DirectIssuanceResponse>('/api/distribution/issuance/direct', {
      method: 'POST',
      body: JSON.stringify(payload),
    })
  },

  async listIssuanceBatches(limit = 50): Promise<IssuanceBatchItem[]> {
    const res = await request<{ items: IssuanceBatchItem[] }>(
      `/api/distribution/issuance/batches?limit=${limit}`
    )
    return res.items || []
  },

  revokeIssuanceBatch(batchId: string): Promise<RevokeQuotaResponse> {
    return request<RevokeQuotaResponse>(
      `/api/distribution/issuance/batches/${encodeURIComponent(batchId)}/revoke`,
      {
        method: 'POST',
      }
    )
  },

  async listRedeemCodes(): Promise<RedeemCodeCampaign[]> {
    const res = await request<{ items: RedeemCodeCampaign[] }>('/api/distribution/redeem-codes')
    return res.items || []
  },

  createRedeemCode(payload: CreateRedeemCodePayload): Promise<RedeemCodeCampaign> {
    return request<RedeemCodeCampaign>('/api/distribution/redeem-codes', {
      method: 'POST',
      body: JSON.stringify(payload),
    })
  },

  updateRedeemCode(campaignId: string, payload: UpdateRedeemCodePayload): Promise<RedeemCodeCampaign> {
    return request<RedeemCodeCampaign>(
      `/api/distribution/redeem-codes/${encodeURIComponent(campaignId)}`,
      {
        method: 'PATCH',
        body: JSON.stringify(payload),
      }
    )
  },

  deleteRedeemCode(campaignId: string): Promise<{ ok: boolean }> {
    return request<{ ok: boolean }>(
      `/api/distribution/redeem-codes/${encodeURIComponent(campaignId)}`,
      {
        method: 'DELETE',
      }
    )
  },

  getMethodBudgets(): Promise<MethodBudgetsConfig> {
    return request<MethodBudgetsConfig>('/api/distribution/issuance/method-budgets')
  },

  updateMethodBudgets(payload: MethodBudgetsConfig): Promise<MethodBudgetsConfig> {
    return request<MethodBudgetsConfig>('/api/distribution/issuance/method-budgets', {
      method: 'PUT',
      body: JSON.stringify(payload),
    })
  },

  // ─── 2.3 玩家一等公民管理、模拟调用与 RP 原文检视 ───
  comparePlayers(body: CompareRequest) {
    return request<EvidenceComparison>('/api/distribution/evidence/compare', {
      method: 'POST', body: JSON.stringify(body),
    })
  },

  async comparePayloads(body: PayloadsRequest, signal?: AbortSignal) {
    const result = await request<RpComparison>('/api/distribution/evidence/compare/payloads', {
      method: 'POST', body: JSON.stringify(body), signal, cache: 'no-store',
    })
    // Stage A also serializes Block.location as a compact code-point triple.
    function location(value: RpLocation | [number, number, number]): RpLocation {
      if (!Array.isArray(value)) return value
      const [message_index, start, end] = value
      return { message_index, start, end }
    }
    for (const block of result.intervals) {
      block.left = block.left.map(location)
      block.right = block.right.map(location)
    }
    return result
  },

  saveEvidenceReview(body: ReviewRequest) {
    return request<EvidenceReview>('/api/distribution/evidence/reviews', {
      method: 'POST', body: JSON.stringify(body),
    })
  },

  releaseEvidencePin(pinId: number) {
    return request<{ pin_id: number; released_at: number }>(
      `/api/distribution/evidence/pins/${pinId}/release`, { method: 'POST' }
    )
  },

  listPlayers(query: PlayersListQuery = {}, signal?: AbortSignal): Promise<PlayersListResponse> {
    const qs = buildQueryString({
      q: query.q,
      filter: query.filter,
      limit: query.limit ?? 200,
      offset: query.offset ?? 0,
    })
    return request<PlayersListResponse>(`/api/distribution/players${qs}`, { signal })
  },

  getPlayerDetail(playerId: string): Promise<PlayerDetailResponse> {
    return request<PlayerDetailResponse>(
      `/api/distribution/players/${encodeURIComponent(playerId)}`
    )
  },

  getPlayerRpSampleDetail(playerId: string, sampleId: string): Promise<PlayerRpSampleDetail> {
    return request<PlayerRpSampleDetail>(
      `/api/distribution/players/${encodeURIComponent(playerId)}/rp-samples/${encodeURIComponent(sampleId)}`
    )
  },

  simulatePlayerCall(playerId: string, payload: PlayerSimulatePayload): Promise<PlayerSimulateResponse> {
    return request<PlayerSimulateResponse>(
      `/api/distribution/players/${encodeURIComponent(playerId)}/simulate`,
      {
        method: 'POST',
        body: JSON.stringify(payload),
      }
    )
  },

  // ─── 2.4 PG + GE 统一调用记录与运营总览 ───
  getOverview(window: OverviewWindow = 'quota_day'): Promise<OverviewResponse> {
    return request<OverviewResponse>(
      `/api/distribution/overview${buildQueryString({ window })}`
    )
  },

  listUnifiedCalls(query: UnifiedCallsQuery = {}): Promise<UnifiedCallsResponse> {
    const qs = buildQueryString({
      window: query.window ?? 'quota_day',
      channel: query.channel,
      model: query.model,
      caller: query.caller,
      account_id: query.account_id,
      status: query.status,
      settlement: query.settlement,
      group_by: query.group_by ?? 'none',
      limit: query.limit ?? 100,
      offset: query.offset ?? 0,
    })
    return request<UnifiedCallsResponse>(`/api/distribution/calls${qs}`)
  },

  getCallAdmissionPause(): Promise<CallAdmissionPauseState> {
    return request<CallAdmissionPauseState>('/api/distribution/calls/pause')
  },

  updateCallAdmissionPause(payload: {
    paused: boolean
    message: string
  }): Promise<CallAdmissionPauseState> {
    return request<CallAdmissionPauseState>('/api/distribution/calls/pause', {
      method: 'PUT',
      body: JSON.stringify(payload),
    })
  },
}
