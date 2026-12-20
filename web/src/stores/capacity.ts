import { defineStore } from 'pinia'
import { computed, ref } from 'vue'
import { distributionApi } from '@/api/distribution.ts'
import type {
  CalibrateCapacityPayload,
  CapacityModelRow,
  CapacitySettingsPayload,
  CapacitySnapshot,
} from '@/types/distribution.ts'
import { formatHmsCountdown } from '@/utils/beijingTime.ts'
import { usePrivacyStore } from './privacy.ts'

export const useCapacityStore = defineStore('capacity', () => {
  const snapshot = ref<CapacitySnapshot | null>(null)
  const loading = ref(false)
  const savingSettings = ref(false)
  const lastFetchedMs = ref(0)
  const nowSec = ref(Date.now() / 1000)

  let clockStarted = false
  function ensureClock() {
    if (clockStarted || typeof window === 'undefined') return
    clockStarted = true
    window.setInterval(() => {
      nowSec.value = Date.now() / 1000
    }, 1000)
  }
  ensureClock()

  let inflightPromise: Promise<CapacitySnapshot | null> | null = null

  async function fetchCapacity(): Promise<CapacitySnapshot | null> {
    if (inflightPromise) return inflightPromise
    loading.value = true
    inflightPromise = (async () => {
      try {
        const data = await distributionApi.getCapacity()
        applySnapshot(data)
        return data
      } catch (err) {
        console.debug('[capacityStore] fetchCapacity failed:', err)
        return snapshot.value
      } finally {
        loading.value = false
        inflightPromise = null
      }
    })()
    return inflightPromise
  }

  function applySnapshot(data: CapacitySnapshot) {
    snapshot.value = data
    lastFetchedMs.value = Date.now()
    // 将第一个有账号列表的模型顺序同步至隐私打码槽，确保 PG-01..07 全站一致
    const firstPgWithAccs = data.models?.find((m) => m.channel === 'pg' && m.accounts?.length)
    if (firstPgWithAccs?.accounts?.length) {
      const privacyStore = usePrivacyStore()
      privacyStore.registerAccountsOrder(
        firstPgWithAccs.accounts.map((a) => ({
          id: a.account_id,
          name: a.name,
        }))
      )
    }
  }

  async function updateSettings(payload: CapacitySettingsPayload): Promise<CapacitySnapshot> {
    savingSettings.value = true
    try {
      const updated = await distributionApi.updateCapacitySettings(payload)
      applySnapshot(updated)
      return updated
    } finally {
      savingSettings.value = false
    }
  }

  async function calibrateAccount(payload: CalibrateCapacityPayload): Promise<void> {
    await distributionApi.calibrateCapacity(payload)
    await fetchCapacity()
  }

  const pgSecondsRemaining = computed(() => {
    const reset = snapshot.value?.pg_reset
    if (!reset) return 0
    if (reset.next_reset_at && reset.next_reset_at > 0) {
      return Math.max(0, Math.floor(reset.next_reset_at - nowSec.value))
    }
    const elapsed = lastFetchedMs.value > 0 ? (Date.now() - lastFetchedMs.value) / 1000 : 0
    return Math.max(0, Math.floor((reset.seconds_remaining || 0) - elapsed))
  })

  const geSecondsRemaining = computed(() => {
    const ge = snapshot.value?.ge_status
    if (!ge) return 0
    if (ge.next_reset_at && ge.next_reset_at > 0) {
      return Math.max(0, Math.floor(ge.next_reset_at - nowSec.value))
    }
    const elapsed = lastFetchedMs.value > 0 ? (Date.now() - lastFetchedMs.value) / 1000 : 0
    return Math.max(0, Math.floor((ge.seconds_remaining || 0) - elapsed))
  })

  const pgCountdownText = computed(() => formatHmsCountdown(pgSecondsRemaining.value))
  const geCountdownText = computed(() => formatHmsCountdown(geSecondsRemaining.value))

  const attentionCount = computed(() => snapshot.value?.attention_accounts_count || 0)
  const inflightTotal = computed(() => snapshot.value?.inflight_total || 0)

  const pgModels = computed<CapacityModelRow[]>(() =>
    (snapshot.value?.models || []).filter((m) => m.channel === 'pg')
  )

  const geModelRow = computed<CapacityModelRow | null>(
    () => (snapshot.value?.models || []).find((m) => m.channel === 'ge') || null
  )

  return {
    snapshot,
    loading,
    savingSettings,
    nowSec,
    pgSecondsRemaining,
    geSecondsRemaining,
    pgCountdownText,
    geCountdownText,
    attentionCount,
    inflightTotal,
    pgModels,
    geModelRow,
    fetchCapacity,
    updateSettings,
    calibrateAccount,
  }
})
