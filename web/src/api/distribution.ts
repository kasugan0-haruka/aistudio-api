import { request } from './client.ts'
import type {
  AvailableModelsCatalog,
  CreateGroupPayload,
  CreateTokenPayload,
  FailureSlotDetail,
  FailureSlotsResponse,
  GeSyncResult,
  IdentityGroup,
  LotteryPool,
  LotteryPoolDetail,
  SaveLotteryPoolPayload,
  UnifiedToken,
  UpdateGroupPayload,
  UpdateTokenPayload,
  UsageAnalyticsResponse,
} from '@/types/distribution.ts'

export const distributionApi = {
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
}
