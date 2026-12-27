<script setup lang="ts">
import { computed, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { useRoute } from 'vue-router'
import { useLotteryExpiry } from '@/composables/useLotteryExpiry.ts'
import { rewardModels } from '@/utils/distributionModels.ts'
import { distributionApi } from '@/api/distribution.ts'
import type {
  AvailableModelsCatalog,
  CapacityAccountBreakdown,
  CapacityModelRow,
  DirectTargetMode,
  IdentityGroup,
  IssuanceBatchItem,
  IssuancePreviewPayload,
  LotteryPool,
  LotteryPoolDetail,
  LotteryPoolMode,
  LotteryPoolStatus,
  PlayerListItem,
  QuotaResetMode,
  RedeemCodeCampaign,
  SaveLotteryPoolPayload,
} from '@/types/distribution.ts'
import {
  beijingDatetimeLocalToIso,
  beijingDatetimeLocalToUnix,
  buildBeijingQuickPreset,
  drawPresets,
  formatBeijingTime,
  formatRemainingCountdown,
  getHoursUntilBeijing16,
  unixToBeijingDatetimeLocal,
} from '@/utils/beijingTime.ts'
import { formatLargeTokens, shortModelTag } from '@/utils/modelNames.ts'
import { useCapacityStore } from '@/stores/capacity.ts'
import { usePrivacyStore } from '@/stores/privacy.ts'
import { useToastStore } from '@/stores/toast.ts'
import { useConfirm } from '@/composables/useConfirm.ts'
import { useClipboard } from '@/composables/useClipboard.ts'
import { usePolling } from '@/composables/usePolling.ts'
import Button from '@/components/ui/Button.vue'
import Badge from '@/components/ui/Badge.vue'
import PoolEvidenceBadges from '@/components/players/PoolEvidenceBadges.vue'
import FootprintIp from '@/components/players/FootprintIp.vue'
import Modal from '@/components/ui/Modal.vue'
import ModelSelectorField from '@/components/distribution/ModelSelectorField.vue'
import ModelQuotaBucketsField from '@/components/distribution/ModelQuotaBucketsField.vue'
import DualQuotaBar from '@/components/channels/DualQuotaBar.vue'
import CalibrateQuotaModal from '@/components/channels/CalibrateQuotaModal.vue'
import PublicPoolPanel from '@/components/issuance/PublicPoolPanel.vue'
import IssuancePreviewCard from '@/components/issuance/IssuancePreviewCard.vue'
import MethodBudgetsModal from '@/components/issuance/MethodBudgetsModal.vue'
import {
  Ban,
  Check,
  ChevronDown,
  ChevronRight,
  Copy,
  Edit3,
  ExternalLink,
  Eye,
  EyeOff,
  History,
  Lock,
  Play,
  RefreshCw,
  Settings2,
  Sparkles,
  Ticket,
  Trash2,
  Trophy,
  Undo2,
  Users,
  Zap,
} from 'lucide-vue-next'

type HubTab = 'public' | 'lottery' | 'direct' | 'redeem' | 'batches'

const route = useRoute()
const capacityStore = useCapacityStore()
const privacyStore = usePrivacyStore()
const toast = useToastStore()
const { confirm } = useConfirm()
const { copy, copied } = useClipboard()

const activeTab = ref<HubTab>('lottery')
const expandedModels = ref<Set<string>>(new Set())
const publicModel = ref('')
const selectedQuickModel = ref<string>('gemini-4-carbon')

const catalog = ref<AvailableModelsCatalog | null>(null)
const catalogLoading = ref(false)
const pools = ref<LotteryPool[]>([])
const groups = ref<IdentityGroup[]>([])
const redeemCampaigns = ref<RedeemCodeCampaign[]>([])
const batches = ref<IssuanceBatchItem[]>([])
const knownPlayers = ref<PlayerListItem[]>([])
const loadingSubData = ref(false)

// 预算闸弹窗 & 单号校准弹窗
const budgetsModalOpen = ref(false)
const calibrateModalOpen = ref(false)
const calibratingAccount = ref<CapacityAccountBreakdown | null>(null)
const calibratingModel = ref('')
const calibratingModelName = ref('')

// ─── 上半区：容量评估快捷参数 ───
const selectedK503 = ref<number>(3)
const selectedReserveRatio = ref<number>(0.1)
const selectedResetMode = ref<QuotaResetMode>('fixed_bjt_16')

watch(
  () => capacityStore.snapshot,
  (snap) => {
    if (!snap) return
    selectedK503.value = snap.k503 ?? 3
    selectedReserveRatio.value = snap.reserve_ratio ?? 0.1
    selectedResetMode.value =
      snap.pg_reset?.mode === 'pacific_midnight' ? 'pacific_midnight' : 'fixed_bjt_16'
  },
  { immediate: true }
)

async function handleCapacitySettingChange() {
  try {
    await capacityStore.updateSettings({
      k503: Number(selectedK503.value),
      reserve_ratio: Number(selectedReserveRatio.value),
      reset_mode: selectedResetMode.value,
    })
    toast.success('容量核算参数已更新')
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '更新容量参数失败')
  }
}

function openCalibrateModal(acc: CapacityAccountBreakdown, row: CapacityModelRow) {
  calibratingAccount.value = acc
  calibratingModel.value = row.model
  calibratingModelName.value = row.display_name
  calibrateModalOpen.value = true
}

function toggleModelAccordionOnly(modelId: string) {
  const next = new Set(expandedModels.value)
  if (next.has(modelId)) next.delete(modelId)
  else next.add(modelId)
  expandedModels.value = next
}

/**
 * 点击任意模型行：① 切换展开查看 7 个 PG 号位双维进度；② 自动将下方当前发放表单的模型选中为该模型！
 */
function handleModelRowClick(row: CapacityModelRow) {
  if (row.channel === 'pg' && row.accounts?.length) {
    toggleModelAccordionOnly(row.model)
  }
  applyModelToActiveForm(row.model)
}

function applyModelToActiveForm(modelId: string) {
  if (activeTab.value === 'public') {
    publicModel.value = modelId === 'ge/*' ? '' : modelId
    return
  }
  selectedQuickModel.value = modelId
  if (activeTab.value === 'batches') {
    activeTab.value = 'lottery'
  }
  if (activeTab.value === 'lottery') {
    lotteryForm.allowedModels = [modelId]
  } else if (activeTab.value === 'direct') {
    directForm.allowedModels = [modelId]
  } else if (activeTab.value === 'redeem') {
    redeemForm.allowedModels = [modelId]
  }
}

// ─── Tab 1: 定时/即时抽奖池 ───
const editingPoolId = ref<string | null>(null)
const savingPool = ref(false)
const poolActionBusyId = ref<string | null>(null)
const savedHistoryHideHours = ref<number>(12)
const historyHideHoursInput = ref<number>(12)
const historyHideEditing = ref(false)
const savingHistoryHide = ref(false)
const poolDetailModalOpen = ref(false)
const poolDetailLoading = ref(false)
const activePoolDetail = ref<LotteryPoolDetail | null>(null)

const lotteryForm = reactive({
  title: '',
  description: '',
  mode: 'scheduled' as LotteryPoolMode,
  drawAtLocal: buildBeijingQuickPreset('plus15m'),
  signupStartLocal: '',
  winnerCount: 20,
  winProbabilityText: '',
  allowedModels: ['gemini-4-carbon'] as string[],
  rewardTotalRequests: 15,
  rewardModelQuotas: {} as Record<string, number>,
  rewardKeyTtlHours: 0,
  rewardRpm: 3,
  rewardMaxConcurrency: 2,
  allowedRoleIdsText: '',
})
const expiry = useLotteryExpiry(lotteryForm)

const editingPool = computed(() =>
  editingPoolId.value ? pools.value.find((p) => p.id === editingPoolId.value) || null : null
)

const isPoolModeLocked = computed(() =>
  Boolean(
    editingPool.value &&
      ((editingPool.value.signup_count || 0) > 0 || (editingPool.value.won_count || 0) > 0)
  )
)

function resetLotteryForm() {
  editingPoolId.value = null
  lotteryForm.title = ''
  lotteryForm.description = ''
  lotteryForm.mode = 'scheduled'
  lotteryForm.drawAtLocal = buildBeijingQuickPreset('plus15m')
  lotteryForm.signupStartLocal = ''
  lotteryForm.winnerCount = 20
  lotteryForm.winProbabilityText = ''
  lotteryForm.allowedModels = [selectedQuickModel.value || 'gemini-4-carbon']
  lotteryForm.rewardTotalRequests = 15
  lotteryForm.rewardModelQuotas = {}
  expiry.align()
  lotteryForm.rewardRpm = 3
  lotteryForm.rewardMaxConcurrency = 2
  lotteryForm.allowedRoleIdsText = ''
}

function copyLastPoolParams() {
  if (!pools.value.length) {
    toast.warning('暂无历史奖池可供复制')
    return
  }
  const latest = pools.value[0]
  editingPoolId.value = null
  applyPoolParams(latest)
  toast.success(`已带入上次奖池「${latest.title}」的配置参数`)
}

function applyPoolParams(latest: LotteryPool) {
  lotteryForm.title = latest.title
  lotteryForm.description = latest.description || ''
  lotteryForm.mode = latest.mode
  lotteryForm.drawAtLocal = unixToBeijingDatetimeLocal(latest.draw_at)
  lotteryForm.signupStartLocal = unixToBeijingDatetimeLocal(latest.signup_start_at)
  if (latest.reward_quota_day) expiry.align()
  else expiry.fixed(latest.reward_key_ttl_hours ?? 24)
  lotteryForm.winnerCount = latest.winner_count
  lotteryForm.winProbabilityText = latest.win_probability == null ? '' : String(latest.win_probability)
  lotteryForm.allowedModels = latest.allowed_models?.length ? [...latest.allowed_models] : ['*']
  lotteryForm.rewardTotalRequests = latest.reward_total_requests
  lotteryForm.rewardModelQuotas = { ...latest.reward_model_quotas }
  lotteryForm.rewardRpm = latest.reward_rpm
  lotteryForm.rewardMaxConcurrency = latest.reward_max_concurrency
  lotteryForm.allowedRoleIdsText = (latest.allowed_role_ids || []).join(', ')
}

function loadPoolForEdit(pool: LotteryPool) {
  activeTab.value = 'lottery'
  editingPoolId.value = pool.id
  applyPoolParams(pool)
  window.scrollTo({ top: 320, behavior: 'smooth' })
}

async function handleSavePool() {
  const cleanTitle = lotteryForm.title.trim()
  if (!cleanTitle) {
    toast.error('请填写奖池标题')
    return
  }
  const drawAtIso = beijingDatetimeLocalToIso(lotteryForm.drawAtLocal)
  if (!drawAtIso) {
    toast.error('请指定开奖/截止时间（北京时间 UTC+8）')
    return
  }
  if ((beijingDatetimeLocalToUnix(lotteryForm.drawAtLocal) ?? 0) <= Date.now() / 1000) {
    toast.error('开奖或截止时间已过，请选择未来的北京时间')
    return
  }
  if (!rewardModels(lotteryForm.allowedModels, lotteryForm.rewardModelQuotas).length) {
    toast.error('请至少选择 1 个开放模型')
    return
  }
  if (!Number.isFinite(lotteryForm.winnerCount) || lotteryForm.winnerCount < 1) {
    toast.error('中奖份数必须为 ≥ 1 的整数')
    return
  }
  const totalReq = Math.max(0, Math.floor(Number(lotteryForm.rewardTotalRequests) || 0))
  const hasBucket = Object.values(lotteryForm.rewardModelQuotas).some((v) => Number(v) > 0)
  if (totalReq <= 0 && !hasBucket) {
    toast.error('每份奖励必须设置正整数次数或分模型限额（严禁 0 值无限活动包）')
    return
  }

  let winProb: number | null = null
  if (lotteryForm.mode === 'instant' && lotteryForm.winProbabilityText.trim() !== '') {
    const parsed = Number(lotteryForm.winProbabilityText.trim())
    if (!Number.isFinite(parsed) || parsed <= 0 || parsed > 1) {
      toast.error('单次中签概率必须满足 0 < p <= 1')
      return
    }
    winProb = parsed
  }

  const payload: SaveLotteryPoolPayload = {
    title: cleanTitle,
    description: lotteryForm.description.trim(),
    mode: lotteryForm.mode,
    signup_start_at: beijingDatetimeLocalToIso(lotteryForm.signupStartLocal),
    draw_at: drawAtIso,
    winner_count: Math.floor(lotteryForm.winnerCount),
    win_probability: lotteryForm.mode === 'instant' ? winProb : null,
    allowed_role_ids: lotteryForm.allowedRoleIdsText
      .split(',')
      .map((s) => s.trim())
      .filter(Boolean),
    allowed_models: lotteryForm.allowedModels,
    reward_total_requests: totalReq,
    reward_model_quotas: lotteryForm.rewardModelQuotas,
    reward_quota_day: expiry.automatic.value,
    reward_key_ttl_hours: Number(lotteryForm.rewardKeyTtlHours),
    reward_rpm: Math.max(0, Math.floor(Number(lotteryForm.rewardRpm) || 0)),
    reward_max_concurrency: Math.max(0, Math.floor(Number(lotteryForm.rewardMaxConcurrency) || 0)),
  }

  savingPool.value = true
  try {
    if (editingPoolId.value) {
      await distributionApi.updatePool(editingPoolId.value, payload)
      toast.success('抽奖池已更新')
    } else {
      await distributionApi.createPool(payload)
      toast.success('抽奖池已发布')
    }
    resetLotteryForm()
    await refreshAll()
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '保存抽奖池失败')
  } finally {
    savingPool.value = false
  }
}

async function openParticipantsModal(pool: LotteryPool) {
  poolDetailModalOpen.value = true
  poolDetailLoading.value = true
  activePoolDetail.value = null
  try {
    activePoolDetail.value = await distributionApi.getPoolDetail(pool.id)
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '加载报名与中签名单失败')
    poolDetailModalOpen.value = false
  } finally {
    poolDetailLoading.value = false
  }
}

async function handleDrawNow(pool: LotteryPool) {
  const ok = await confirm({
    title: '立即手动开奖',
    message:
      pool.mode === 'scheduled'
        ? `确定立即为「${pool.title}」执行随机开奖并充入中签玩家额度包吗？（当前已报名 ${pool.signup_count} 人，至多抽取 ${pool.winner_count} 份）`
        : `确定立即结束即抽即开奖池「${pool.title}」吗？`,
    confirmText: '立即开奖',
    variant: 'primary',
  })
  if (!ok) return
  poolActionBusyId.value = pool.id
  try {
    const res = await distributionApi.drawPoolNow(pool.id)
    toast.success(`「${pool.title}」开奖完成，共中签 ${res.won_count} 人`)
    await refreshAll()
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '手动开奖失败')
  } finally {
    poolActionBusyId.value = null
  }
}

async function handleCancelPool(pool: LotteryPool) {
  const ok = await confirm({
    title: '取消抽奖池',
    message: `确定取消奖池「${pool.title}」吗？取消后释放待开奖承诺算力，不再自动开奖。`,
    confirmText: '确认取消',
    variant: 'danger',
  })
  if (!ok) return
  poolActionBusyId.value = pool.id
  try {
    await distributionApi.cancelPool(pool.id)
    toast.success('已取消奖池')
    await refreshAll()
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '取消奖池失败')
  } finally {
    poolActionBusyId.value = null
  }
}

async function handleTogglePoolVisibility(pool: LotteryPool) {
  const nextHidden = Boolean(pool.public_visible)
  poolActionBusyId.value = pool.id
  try {
    await distributionApi.setPoolVisibility(pool.id, { hidden: nextHidden })
    toast.success(
      nextHidden
        ? `已从用户前端隐藏「${pool.title}」`
        : `已在用户前端恢复显示「${pool.title}」`
    )
    await refreshAll()
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '更新奖池前端可见性失败')
  } finally {
    poolActionBusyId.value = null
  }
}

async function handleSaveHistoryHideHours() {
  const val = Number(historyHideHoursInput.value)
  if (!Number.isFinite(val) || val < 0 || val > 87600) {
    toast.error('隐藏时长需在 0 到 87600 小时之间（0 表示开奖即隐藏）')
    return
  }
  savingHistoryHide.value = true
  try {
    const res = await distributionApi.updateLotterySettings({
      history_hide_after_hours: val,
    })
    savedHistoryHideHours.value = res.history_hide_after_hours
    historyHideHoursInput.value = res.history_hide_after_hours
    historyHideEditing.value = false
    toast.success(
      res.history_hide_after_hours === 0
        ? '已设置为开奖后立即从用户前端隐藏'
        : `已设置开奖 ${res.history_hide_after_hours} 小时后自动从用户前端隐藏`
    )
    await refreshAll()
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '保存自动隐藏设置失败')
  } finally {
    savingHistoryHide.value = false
  }
}

async function handleDeletePool(pool: LotteryPool) {
  const ok = await confirm({
    title: '删除抽奖池记录',
    message: `确定永久删除奖池「${pool.title}」记录吗？`,
    confirmText: '永久删除',
    variant: 'danger',
  })
  if (!ok) return
  poolActionBusyId.value = pool.id
  try {
    await distributionApi.deletePool(pool.id)
    toast.success('奖池记录已删除')
    if (editingPoolId.value === pool.id) resetLotteryForm()
    await refreshAll()
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '删除奖池失败')
  } finally {
    poolActionBusyId.value = null
  }
}

function poolStatusMeta(status: LotteryPoolStatus): {
  label: string
  variant: 'green' | 'blue' | 'gray' | 'red'
} {
  switch (status) {
    case 'upcoming':
      return { label: '待开放', variant: 'blue' }
    case 'open':
      return { label: '报名中', variant: 'green' }
    case 'drawn':
      return { label: '已开奖', variant: 'gray' }
    case 'cancelled':
      return { label: '已取消', variant: 'red' }
    default:
      return { label: status, variant: 'gray' }
  }
}

// ─── Tab 2: 定向与批量直充（含故障补偿） ───
const issuingDirect = ref(false)
const playerQuickPickQuery = ref('')
const estimatedFaultPlayers = ref<number>(0)
const estimatingFault = ref(false)

const directForm = reactive({
  title: '定向福利直充',
  targetMode: 'players' as DirectTargetMode,
  playersText: '',
  groupId: 'default',
  faultStartLocal: unixToBeijingDatetimeLocal(Date.now() / 1000 - 3600),
  faultEndLocal: unixToBeijingDatetimeLocal(Date.now() / 1000),
  allowedModels: ['gemini-4-carbon'] as string[],
  quotaRequests: 15,
  modelQuotas: {} as Record<string, number>,
  expiryMode: 'datetime' as 'ttl' | 'datetime',
  ttlHours: getHoursUntilBeijing16('next16'),
  expiresAtLocal: buildBeijingQuickPreset('next16'),
  rpmLimit: 0,
  maxConcurrency: 0,
  idempotencyKey: `direct-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`,
})

const parsedPlayerIdentifiers = computed(() => {
  return Array.from(
    new Set(
      directForm.playersText
        .split(/[\n,;，；]+/)
        .map((s) => s.trim())
        .filter(Boolean)
    )
  )
})

const quickFilteredPlayers = computed(() => {
  const q = playerQuickPickQuery.value.trim().toLowerCase()
  if (!q) return knownPlayers.value.slice(0, 6)
  return knownPlayers.value
    .filter(
      (p) =>
        (p.display_name || '').toLowerCase().includes(q) ||
        (p.discord_username || '').toLowerCase().includes(q) ||
        (p.discord_id || '').toLowerCase().includes(q) ||
        (p.key_suffix || '').toLowerCase().includes(q)
    )
    .slice(0, 8)
})

function appendPlayerToDirect(p: PlayerListItem) {
  const id = p.discord_id || p.display_name
  if (!id) return
  const existing = parsedPlayerIdentifiers.value
  if (existing.includes(id)) return
  directForm.playersText = existing.length ? `${directForm.playersText.trim()}\n${id}` : id
}

function applyFaultWindowPreset(minutes: number) {
  const now = Date.now() / 1000
  directForm.faultStartLocal = unixToBeijingDatetimeLocal(now - minutes * 60)
  directForm.faultEndLocal = unixToBeijingDatetimeLocal(now)
}

async function estimateFaultAffectedPlayers() {
  if (directForm.targetMode !== 'fault_window') return
  const startSec = beijingDatetimeLocalToUnix(directForm.faultStartLocal)
  const endSec = beijingDatetimeLocalToUnix(directForm.faultEndLocal)
  if (!startSec || !endSec || endSec < startSec) {
    estimatedFaultPlayers.value = 0
    return
  }
  estimatingFault.value = true
  try {
    const res = await distributionApi.listUnifiedCalls({
      window: '7d',
      status: 'error',
      limit: 500,
    })
    const affected = new Set<string>()
    for (const c of res.items || []) {
      if (c.started_at >= startSec && c.started_at <= endSec) {
        const key = c.discord_id || c.caller
        if (key && key !== '-') affected.add(key)
      }
    }
    estimatedFaultPlayers.value = affected.size
  } catch {
    estimatedFaultPlayers.value = 0
  } finally {
    estimatingFault.value = false
  }
}

watch(
  () => [directForm.targetMode, directForm.faultStartLocal, directForm.faultEndLocal] as const,
  ([mode]) => {
    if (mode === 'fault_window') {
      void estimateFaultAffectedPlayers()
    }
  }
)

function setDirectExpiry16(kind: 'next16' | 'tomorrow16') {
  directForm.expiryMode = 'datetime'
  directForm.expiresAtLocal = buildBeijingQuickPreset(kind)
  directForm.ttlHours = getHoursUntilBeijing16(kind)
}

async function handleIssueDirect() {
  const cleanTitle = directForm.title.trim()
  if (!cleanTitle) {
    toast.error('请填写发放/补偿标题')
    return
  }
  if (!rewardModels(directForm.allowedModels, directForm.modelQuotas).length) {
    toast.error('请至少选择 1 项奖励模型')
    return
  }
  const qty = Math.max(0, Math.floor(Number(directForm.quotaRequests) || 0))
  const hasBuckets = Object.values(directForm.modelQuotas).some((v) => Number(v) > 0)
  if (qty <= 0 && !hasBuckets) {
    toast.error('每人发放额度必须为正整数（严禁创建 0 值无限包）')
    return
  }

  let faultStart: number | null = null
  let faultEnd: number | null = null
  if (directForm.targetMode === 'players') {
    if (parsedPlayerIdentifiers.value.length === 0) {
      toast.error('请填写至少 1 名目标玩家的昵称或 Discord ID')
      return
    }
  } else if (directForm.targetMode === 'group') {
    if (!directForm.groupId) {
      toast.error('请选择目标身份组')
      return
    }
  } else if (directForm.targetMode === 'fault_window') {
    faultStart = beijingDatetimeLocalToUnix(directForm.faultStartLocal)
    faultEnd = beijingDatetimeLocalToUnix(directForm.faultEndLocal)
    if (!faultStart || !faultEnd || faultEnd <= faultStart) {
      toast.error('请填写有效的故障起始与截止时间窗')
      return
    }
  }

  const expiresIso =
    directForm.expiryMode === 'datetime'
      ? beijingDatetimeLocalToIso(directForm.expiresAtLocal)
      : null

  issuingDirect.value = true
  try {
    const res = await distributionApi.issueDirect({
      source_type: directForm.targetMode === 'fault_window' ? 'compensation' : 'direct',
      title: cleanTitle,
      target_mode: directForm.targetMode,
      player_identifiers:
        directForm.targetMode === 'players' ? parsedPlayerIdentifiers.value : undefined,
      group_id: directForm.targetMode === 'group' ? directForm.groupId : null,
      fault_window_start: faultStart,
      fault_window_end: faultEnd,
      allowed_models: directForm.allowedModels,
      quota_requests: qty,
      model_quotas: directForm.modelQuotas,
      ttl_hours:
        directForm.expiryMode === 'ttl' ? Number(directForm.ttlHours) : null,
      expires_at: expiresIso,
      rpm_limit: Math.max(0, Math.floor(Number(directForm.rpmLimit) || 0)),
      max_concurrency: Math.max(0, Math.floor(Number(directForm.maxConcurrency) || 0)),
      idempotency_key: directForm.idempotencyKey,
    })
    toast.success(
      `发放完成：命中 ${res.recipient_count} 名玩家，共发放 ${res.total_quota_issued} 次额度`
    )
    // 刷新幂等键防止误重复点击，并清空单人粘贴框
    directForm.idempotencyKey = `direct-${Date.now()}-${Math.random().toString(36).slice(2, 8)}`
    if (directForm.targetMode === 'players') {
      directForm.playersText = ''
    }
    await refreshAll()
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '执行定向发放失败')
  } finally {
    issuingDirect.value = false
  }
}

// ─── Tab 3: 群口令福利兑换码 ───
const creatingRedeem = ref(false)
const redeemBusyId = ref<string | null>(null)

const redeemForm = reactive({
  title: '社区口令福利',
  code: '',
  maxClaims: 30,
  allowedModels: ['gemini-4-carbon'] as string[],
  quotaRequests: 10,
  modelQuotas: {} as Record<string, number>,
  rewardTtlHours: getHoursUntilBeijing16('next16'),
  rewardQuotaDay: true,
  expiresAtLocal: buildBeijingQuickPreset('next16'),
})

function generateRandomRedeemCode() {
  const chars = 'ABCDEFGHJKLMNPQRSTUVWXYZ23456789'
  let out = ''
  for (let i = 0; i < 8; i++) {
    out += chars[Math.floor(Math.random() * chars.length)]
  }
  redeemForm.code = out
}

async function handleCreateRedeemCode() {
  const cleanTitle = redeemForm.title.trim()
  if (!cleanTitle) {
    toast.error('请填写口令活动标题')
    return
  }
  if (!rewardModels(redeemForm.allowedModels, redeemForm.modelQuotas).length) {
    toast.error('请选择奖励模型')
    return
  }
  const qty = Math.max(0, Math.floor(Number(redeemForm.quotaRequests) || 0))
  const hasBuckets = Object.values(redeemForm.modelQuotas).some((v) => Number(v) > 0)
  if (qty <= 0 && !hasBuckets) {
    toast.error('单份口令奖励次数必须 ≥ 1')
    return
  }
  if (redeemForm.maxClaims < 1) {
    toast.error('总库存份数必须 ≥ 1')
    return
  }

  creatingRedeem.value = true
  try {
    const created = await distributionApi.createRedeemCode({
      title: cleanTitle,
      code: redeemForm.code.trim().toUpperCase() || null,
      max_claims: Math.floor(redeemForm.maxClaims),
      allowed_models: redeemForm.allowedModels,
      quota_requests: qty,
      model_quotas: redeemForm.modelQuotas,
      reward_quota_day: redeemForm.rewardQuotaDay,
      reward_ttl_hours: Number(redeemForm.rewardTtlHours),
      expires_at: beijingDatetimeLocalToIso(redeemForm.expiresAtLocal),
    })
    toast.success(`口令码「${created.code}」已发布`)
    redeemForm.code = ''
    await refreshAll()
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '创建口令兑换码失败')
  } finally {
    creatingRedeem.value = false
  }
}

function buildDiscordRedeemCopyText(c: RedeemCodeCampaign): string {
  const origin = typeof window !== 'undefined' ? window.location.origin : ''
  const modelsText = c.allowed_models.includes('*')
    ? '全模型开放'
    : c.allowed_models.join(', ')
  const quotaText =
    c.quota_requests > 0
      ? `${c.quota_requests} 次`
      : Object.entries(c.model_quotas || {})
          .map(([k, v]) => `${k}×${v}`)
          .join(' / ')
  const duration = c.reward_quota_day ? '领取当个额度日 16:00 到期' : '领到后有效 ' + c.reward_ttl_hours + ' 小时'
  const expText = c.expires_at
    ? `截止 ${formatBeijingTime(c.expires_at)} (UTC+8)`
    : '口令长期有效'
  return [
    `🎟️ **【${c.title}】群口令福利发放！**`,
    `• 兑换口令：\`${c.code}\``,
    `• 奖励内容：\`${modelsText}\` × **${quotaText}**（${duration}）`,
    `• 剩余份数：**${c.remaining_claims} / ${c.max_claims}** 份（一人一领，先到先得 · ${expText}）`,
    `👉 核销入口：${origin}/claim`,
  ].join('\n')
}

async function handleToggleRedeem(c: RedeemCodeCampaign) {
  redeemBusyId.value = c.id
  try {
    await distributionApi.updateRedeemCode(c.id, { enabled: !c.enabled })
    toast.success(c.enabled ? '已暂停口令兑换' : '已恢复口令兑换')
    await refreshAll()
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '更新口令状态失败')
  } finally {
    redeemBusyId.value = null
  }
}

async function handleDeleteRedeem(c: RedeemCodeCampaign) {
  const ok = await confirm({
    title: '删除口令兑换活动',
    message: `确定删除口令活动「${c.title}」(${c.code}) 吗？`,
    confirmText: '确认删除',
    variant: 'danger',
  })
  if (!ok) return
  redeemBusyId.value = c.id
  try {
    await distributionApi.deleteRedeemCode(c.id)
    toast.success('口令活动已删除')
    await refreshAll()
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '删除口令失败')
  } finally {
    redeemBusyId.value = null
  }
}

// ─── Tab 4: 发放批次流水与一键撤回未用 ───
const revokingBatchId = ref<string | null>(null)

async function handleRevokeBatch(b: IssuanceBatchItem) {
  const ok = await confirm({
    title: '撤回整批未用额度',
    message: `确定撤回批次「${b.title}」尚未被玩家消耗的剩余额度（当前剩余有效 ${b.active_remaining} 次）吗？玩家已跑过的历史记录不受影响。`,
    confirmText: '撤回未用额度',
    variant: 'danger',
  })
  if (!ok) return
  revokingBatchId.value = b.batch_id
  try {
    const res = await distributionApi.revokeIssuanceBatch(b.batch_id)
    toast.success(`已从该批次安全撤回 ${res.revoked_requests} 次未用额度`)
    await refreshAll()
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '撤回批次未用额度失败')
  } finally {
    revokingBatchId.value = null
  }
}

function batchSourceMeta(st: string): { label: string; variant: 'blue' | 'green' | 'amber' | 'purple' | 'gray' } {
  switch (st) {
    case 'lottery':
      return { label: '🎯 抽奖开奖', variant: 'blue' }
    case 'direct':
      return { label: '⚡ 定向直充', variant: 'green' }
    case 'compensation':
      return { label: '🛠️ 故障补偿', variant: 'amber' }
    case 'redeem':
      return { label: '🎟️ 口令福利', variant: 'purple' }
    case 'game':
      return { label: '🎮 自动活动', variant: 'gray' }
    default:
      return { label: st, variant: 'gray' }
  }
}

// ─── 右侧实时预演载荷聚合（Tab 1 / 2 / 3 自动响应） ───
const directEstimatedRecipients = computed(() => {
  if (directForm.targetMode === 'players') {
    return Math.max(1, parsedPlayerIdentifiers.value.length)
  }
  if (directForm.targetMode === 'group') {
    const count = knownPlayers.value.filter(
      (p) => p.enabled && p.group_id === directForm.groupId
    ).length
    return Math.max(1, count || 10)
  }
  return Math.max(1, estimatedFaultPlayers.value || 1)
})

const activePreviewPayload = computed<IssuancePreviewPayload>(() => {
  if (activeTab.value === 'direct') {
    return {
      method: 'direct',
      recipient_count: directEstimatedRecipients.value,
      quota_requests: Math.max(0, Math.floor(Number(directForm.quotaRequests) || 0)),
      allowed_models: directForm.allowedModels,
      model_quotas: directForm.modelQuotas,
      ttl_hours:
        directForm.expiryMode === 'ttl' ? Number(directForm.ttlHours) : null,
      expires_at:
        directForm.expiryMode === 'datetime'
          ? beijingDatetimeLocalToIso(directForm.expiresAtLocal)
          : null,
    }
  }
  if (activeTab.value === 'redeem') {
    return {
      method: 'redeem',
      recipient_count: Math.max(1, Math.floor(Number(redeemForm.maxClaims) || 1)),
      quota_requests: Math.max(0, Math.floor(Number(redeemForm.quotaRequests) || 0)),
      allowed_models: redeemForm.allowedModels,
      model_quotas: redeemForm.modelQuotas,
      ttl_hours: Number(redeemForm.rewardTtlHours),
      expires_at: beijingDatetimeLocalToIso(redeemForm.expiresAtLocal),
    }
  }
  // 默认 lottery
  return {
    method: 'lottery',
    recipient_count: Math.max(1, Math.floor(Number(lotteryForm.winnerCount) || 1)),
    quota_requests: Math.max(0, Math.floor(Number(lotteryForm.rewardTotalRequests) || 0)),
    allowed_models: lotteryForm.allowedModels,
    model_quotas: lotteryForm.rewardModelQuotas,
    ttl_hours: Number(lotteryForm.rewardKeyTtlHours),
    draw_at: beijingDatetimeLocalToIso(lotteryForm.mode === 'instant' ? lotteryForm.signupStartLocal : lotteryForm.drawAtLocal),
    exclude_pool_id: editingPoolId.value,
  }
})

const previewContextLabel = computed(() => {
  if (activeTab.value === 'direct') {
    if (directForm.targetMode === 'fault_window') {
      return `故障时间窗预计命中 ${estimatedFaultPlayers.value} 名受损玩家`
    }
    if (directForm.targetMode === 'group') {
      return `按身份组「${directForm.groupId}」活跃人数预演`
    }
    return `按已填写的 ${parsedPlayerIdentifiers.value.length} 名目标玩家预演`
  }
  if (activeTab.value === 'redeem') {
    return `按口令最大库存 ${redeemForm.maxClaims} 份全部领完预演`
  }
  return editingPoolId.value ? '编辑奖池实时增量预演（已排除原池旧承诺）' : '新建奖池满额中签压力预演'
})

// ─── 数据加载与路由参数初始化 ───
async function ensureCatalogLoaded() {
  if (catalog.value || catalogLoading.value) return
  catalogLoading.value = true
  try {
    catalog.value = await distributionApi.getAvailableModels()
  } catch {
    // ignore
  } finally {
    catalogLoading.value = false
  }
}

async function fetchSubData() {
  loadingSubData.value = true
  try {
    const [poolRes, lotteryCfgRes, grpRes, redeemRes, batchRes, playersRes] =
      await Promise.allSettled([
        distributionApi.listPools(),
        distributionApi.getLotterySettings(),
        distributionApi.listGroups(),
        distributionApi.listRedeemCodes(),
        distributionApi.listIssuanceBatches(80),
        distributionApi.listPlayers({ limit: 300 }),
      ])
    if (poolRes.status === 'fulfilled') pools.value = poolRes.value
    if (lotteryCfgRes.status === 'fulfilled') {
      savedHistoryHideHours.value = lotteryCfgRes.value.history_hide_after_hours
      if (!historyHideEditing.value) {
        historyHideHoursInput.value = lotteryCfgRes.value.history_hide_after_hours
      }
    }
    if (grpRes.status === 'fulfilled') groups.value = grpRes.value
    if (redeemRes.status === 'fulfilled') redeemCampaigns.value = redeemRes.value
    if (batchRes.status === 'fulfilled') batches.value = batchRes.value
    if (playersRes.status === 'fulfilled') knownPlayers.value = playersRes.value.items || []
  } finally {
    loadingSubData.value = false
  }
}

async function refreshAll() {
  await Promise.all([capacityStore.fetchCapacity(), fetchSubData()])
}

usePolling(() => refreshAll(), 12000, { key: 'issuance_hub_poll' })

function applyRouteQueryParams() {
  const qTab = String(route.query.tab || '').trim()
  if (qTab === 'public' || qTab === 'direct' || qTab === 'redeem' || qTab === 'batches' || qTab === 'lottery') {
    activeTab.value = qTab
  }

  const qModel = String(route.query.model || '').trim()
  if (qModel) {
    applyModelToActiveForm(qModel)
  }

  const faultStartRaw = route.query.fault_start
  const faultEndRaw = route.query.fault_end
  if (faultStartRaw || faultEndRaw) {
    activeTab.value = 'direct'
    directForm.targetMode = 'fault_window'
    directForm.title = '故障时段受损玩家自动补偿'
    const sNum = Number(faultStartRaw)
    const eNum = Number(faultEndRaw)
    if (Number.isFinite(sNum) && sNum > 0) {
      directForm.faultStartLocal = unixToBeijingDatetimeLocal(sNum)
    } else if (typeof faultStartRaw === 'string' && faultStartRaw) {
      directForm.faultStartLocal = faultStartRaw.slice(0, 16)
    }
    if (Number.isFinite(eNum) && eNum > 0) {
      directForm.faultEndLocal = unixToBeijingDatetimeLocal(eNum)
    } else if (typeof faultEndRaw === 'string' && faultEndRaw) {
      directForm.faultEndLocal = faultEndRaw.slice(0, 16)
    }
    void estimateFaultAffectedPlayers()
  }
}

function onGlobalRefresh() {
  void refreshAll()
}

watch(() => route.query, applyRouteQueryParams)

onMounted(() => {
  void ensureCatalogLoaded()
  applyRouteQueryParams()
  window.addEventListener('asp:global-refresh', onGlobalRefresh)
})

onUnmounted(() => {
  window.removeEventListener('asp:global-refresh', onGlobalRefresh)
})

function isRowSelectedInForm(modelId: string): boolean {
  if (activeTab.value === 'lottery') return lotteryForm.allowedModels.includes(modelId)
  if (activeTab.value === 'direct') return directForm.allowedModels.includes(modelId)
  if (activeTab.value === 'redeem') return redeemForm.allowedModels.includes(modelId)
  if (activeTab.value === 'public') return publicModel.value === modelId
  return selectedQuickModel.value === modelId
}

function verdictPill(verdict: string) {
  if (verdict === 'red') return { text: '🔴 缺口', cls: 'bg-rose-50 text-rose-700 border-rose-200' }
  if (verdict === 'yellow') return { text: '🟡 偏紧', cls: 'bg-amber-50 text-amber-800 border-amber-200' }
  return { text: '🟢 充裕', cls: 'bg-emerald-50 text-emerald-700 border-emerald-200' }
}
</script>

<template>
  <div class="space-y-6">
    <!-- ═════════════════════════════════════════════════════════════════════ -->
    <!-- 上半区：各模型今日算力余量 vs 已发额度评估表                            -->
    <!-- ═════════════════════════════════════════════════════════════════════ -->
    <section class="bg-white border border-gray-200/85 rounded-2xl shadow-xs overflow-hidden">
      <!-- Top Bar & Inline Capacity Calibration Parameters -->
      <div class="px-5 py-4 border-b border-gray-100 bg-gray-50/50 flex flex-col xl:flex-row xl:items-center justify-between gap-3">
        <div class="space-y-0.5">
          <div class="flex items-center gap-2.5 flex-wrap">
            <h2 class="text-base font-bold text-gray-900">
              各模型今日算力余量 vs 已发额度评估表
            </h2>
            <span class="px-2.5 py-0.5 rounded-full bg-brand-50 text-brand-700 border border-brand-200/70 text-xs font-mono font-semibold">
              配额日 {{ capacityStore.snapshot?.pg_reset?.quota_date || '今日' }} · 距重置 {{ capacityStore.pgCountdownText }}
            </span>
          </div>
          <p class="text-xs text-gray-500">
            逐号取「剩余次数 / 剩余 Token」短板汇总；点击任意模型行可展开 7 个 PG 号位明细并自动选中至下方发放表单。
          </p>
        </div>

        <!-- Inline Quick Tuning Controls -->
        <div class="flex flex-wrap items-center gap-2 text-xs">
          <label class="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-xl bg-white border border-gray-200/90">
            <span class="text-gray-500">503 折损系数</span>
            <select
              v-model.number="selectedK503"
              :disabled="capacityStore.savingSettings"
              class="font-mono font-bold text-gray-900 bg-transparent focus:outline-none cursor-pointer"
              @change="handleCapacitySettingChange"
            >
              <option :value="0">×0 (不折损)</option>
              <option :value="1">×1</option>
              <option :value="2">×2</option>
              <option :value="3">×3 (默认)</option>
              <option :value="4">×4</option>
              <option :value="5">×5 (保守)</option>
            </select>
          </label>

          <label class="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-xl bg-white border border-gray-200/90">
            <span class="text-gray-500">安全留底</span>
            <select
              v-model.number="selectedReserveRatio"
              :disabled="capacityStore.savingSettings"
              class="font-mono font-bold text-gray-900 bg-transparent focus:outline-none cursor-pointer"
              @change="handleCapacitySettingChange"
            >
              <option :value="0">0%</option>
              <option :value="0.05">5%</option>
              <option :value="0.1">10% (默认)</option>
              <option :value="0.15">15%</option>
              <option :value="0.2">20%</option>
              <option :value="0.25">25%</option>
            </select>
          </label>

          <label class="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-xl bg-white border border-gray-200/90">
            <span class="text-gray-500">重置基准</span>
            <select
              v-model="selectedResetMode"
              :disabled="capacityStore.savingSettings"
              class="font-semibold text-gray-900 bg-transparent focus:outline-none cursor-pointer"
              @change="handleCapacitySettingChange"
            >
              <option value="fixed_bjt_16">北京时间 16:00</option>
              <option value="pacific_midnight">太平洋午夜 (00:00 PT)</option>
            </select>
          </label>

          <a
            href="/claim"
            target="_blank"
            rel="noopener"
            class="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-xl bg-white hover:bg-gray-50 border border-gray-200 text-gray-700 font-medium transition-colors"
          >
            <ExternalLink class="w-3.5 h-3.5 text-brand-600" />
            <span>领卡页 (/claim)</span>
          </a>
        </div>
      </div>

      <!-- Supply vs Liabilities Table -->
      <div class="overflow-x-auto">
        <table class="w-full text-left border-collapse text-xs">
          <thead>
            <tr class="bg-gray-50/80 border-b border-gray-100 text-[11px] font-semibold text-gray-500 whitespace-nowrap">
              <th class="py-2.5 px-4">
                模型 / 渠道
              </th>
              <th class="py-2.5 px-3 text-center">
                健康号位
              </th>
              <th class="py-2.5 px-3 text-right">
                剩余次数
              </th>
              <th class="py-2.5 px-3 text-right">
                剩余 Token
              </th>
              <th class="py-2.5 px-3">
                真实等效容量 (瓶颈)
              </th>
              <th class="py-2.5 px-3">
                折损明细
              </th>
              <th class="py-2.5 px-3 text-right">
                已发未用
              </th>
              <th class="py-2.5 px-3 text-right">
                待开奖承诺
              </th>
              <th class="py-2.5 px-3 text-right">
                预计压力
              </th>
              <th class="py-2.5 px-3 text-right">
                安全可再发
              </th>
              <th class="py-2.5 px-4 text-center">
                状态灯
              </th>
            </tr>
          </thead>

          <tbody class="divide-y divide-gray-100">
            <!-- Empty / Loading State -->
            <tr v-if="!capacityStore.snapshot?.models?.length">
              <td
                colspan="11"
                class="py-10 text-center text-gray-400"
              >
                {{ capacityStore.loading ? '正在汇总 7 个 PG 号位与 GE 共享池配额账本…' : '暂无活跃模型配额数据' }}
              </td>
            </tr>

            <!-- PG Active Models + Trailing GE Shared Pool Row -->
            <template
              v-for="row in capacityStore.snapshot?.models || []"
              :key="`${row.channel}:${row.model}`"
            >
              <!-- GE Divider Banner -->
              <tr
                v-if="row.channel === 'ge'"
                class="bg-blue-50/45 border-t-2 border-blue-100"
              >
                <td
                  colspan="11"
                  class="px-4 py-1.5 text-[11px] font-semibold text-blue-800 flex items-center gap-2"
                >
                  <span>⚡ GE 企业共享池 (:8800)</span>
                  <span
                    v-if="capacityStore.snapshot?.ge_status"
                    class="font-mono font-normal text-blue-700"
                  >
                    · 今日已耗 {{ capacityStore.snapshot.ge_status.used_today }} / {{ capacityStore.snapshot.ge_status.quota_daily }}
                    （成功回答 {{ capacityStore.snapshot.ge_status.answered_today }} + 跳过 {{ capacityStore.snapshot.ge_status.skipped_today }}）
                  </span>
                </td>
              </tr>

              <tr
                class="transition-colors cursor-pointer"
                :class="[
                  isRowSelectedInForm(row.model)
                    ? 'bg-brand-50/45 hover:bg-brand-50/70'
                    : row.channel === 'ge'
                      ? 'bg-blue-50/15 hover:bg-blue-50/35'
                      : 'hover:bg-gray-50/80',
                ]"
                @click="handleModelRowClick(row)"
              >
                <!-- 1. 模型 / 渠道 -->
                <td class="py-3 px-4 whitespace-nowrap">
                  <div class="flex items-center gap-2">
                    <button
                      v-if="row.channel === 'pg' && row.accounts?.length"
                      type="button"
                      class="p-0.5 rounded hover:bg-gray-200/70 text-gray-400 hover:text-gray-700"
                      title="展开/收起单号双维配额明细"
                      @click.stop="toggleModelAccordionOnly(row.model)"
                    >
                      <ChevronDown
                        v-if="expandedModels.has(row.model)"
                        class="w-3.5 h-3.5"
                      />
                      <ChevronRight
                        v-else
                        class="w-3.5 h-3.5"
                      />
                    </button>
                    <span
                      v-else
                      class="w-4 inline-block"
                    />

                    <div>
                      <div class="flex items-center gap-1.5">
                        <span class="font-bold text-gray-900">{{ row.display_name || row.model }}</span>
                        <span
                          v-if="isRowSelectedInForm(row.model)"
                          class="px-1.5 py-0.2 rounded bg-brand-600 text-white text-[10px] font-bold"
                        >
                          当前选中
                        </span>
                      </div>
                      <div class="text-[11px] font-mono text-gray-400">
                        {{ row.model }}
                      </div>
                    </div>
                  </div>
                </td>

                <!-- 2. 健康号位 -->
                <td class="py-3 px-3 text-center font-mono whitespace-nowrap">
                  <template v-if="row.channel !== 'ge'">
                    <span
                      class="px-2 py-0.5 rounded-md font-bold tabular-nums"
                      :class="
                        row.supply.accounts_healthy === row.supply.accounts_total
                          ? 'bg-emerald-50 text-emerald-700'
                          : row.supply.accounts_healthy > 0
                            ? 'bg-amber-50 text-amber-800'
                            : 'bg-rose-50 text-rose-700'
                      "
                    >
                      {{ row.supply.accounts_healthy }}/{{ row.supply.accounts_total }}
                    </span>
                  </template>
                  <template v-else>
                    <Badge
                      size="sm"
                      :variant="capacityStore.snapshot?.ge_status?.online ? 'blue' : 'red'"
                    >
                      {{ capacityStore.snapshot?.ge_status?.online ? '在线' : '离线' }}
                    </Badge>
                  </template>
                </td>

                <!-- 3. 剩余次数 -->
                <td class="py-3 px-3 text-right font-mono tabular-nums whitespace-nowrap">
                  <div class="font-semibold text-gray-900">
                    {{ row.supply.unlimited_requests ? '不限' : row.supply.remaining_requests_raw + ' 次' }}
                  </div>
                  <div
                    v-if="!row.supply.unlimited_requests"
                    class="text-[10px] text-gray-400"
                  >
                    总 {{ row.supply.request_limit_total }}
                  </div>
                </td>

                <!-- 4. 剩余 Token -->
                <td class="py-3 px-3 text-right font-mono tabular-nums whitespace-nowrap">
                  <template v-if="row.channel !== 'ge' && row.supply.token_limit_total > 0">
                    <div class="font-semibold text-gray-900">
                      {{ formatLargeTokens(row.supply.remaining_tokens_raw) }}
                    </div>
                    <div
                      class="text-[10px] text-gray-400"
                      :title="`盈亏平衡点: ${formatLargeTokens(row.supply.breakeven_tokens)}/次 · 当前玩家 P75: ${formatLargeTokens(row.supply.p75_tokens_per_call)}/次`"
                    >
                      P75 {{ formatLargeTokens(row.supply.p75_tokens_per_call) }}/次
                    </div>
                  </template>
                  <span
                    v-else
                    class="text-gray-300"
                  >—</span>
                </td>

                <!-- 5. 真实等效容量 + 瓶颈胶囊 -->
                <td class="py-3 px-3 whitespace-nowrap">
                  <div class="flex items-center gap-1.5">
                    <strong class="font-mono text-sm font-bold text-gray-900 tabular-nums">
                      {{ row.supply.unlimited ? '不限' : '≈' + row.supply.effective_remaining + ' 次' }}
                    </strong>
                    <span
                      v-if="row.channel === 'ge'"
                      class="px-1.5 py-0.5 rounded text-[10px] font-semibold bg-blue-50 text-blue-700 border border-blue-200/70"
                    >
                      全局共享池
                    </span>
                    <Badge
                      v-else-if="row.channel === 'ext'"
                      variant="purple"
                      size="sm"
                    >
                      手动预算
                    </Badge>
                    <span
                      v-else-if="row.supply.bottleneck === 'tokens'"
                      class="px-1.5 py-0.5 rounded text-[10px] font-semibold bg-purple-50 text-purple-700 border border-purple-200/70"
                      :title="`单次 Token 高于平衡点 (${formatLargeTokens(row.supply.breakeven_tokens)})，Token 将早于次数耗尽`"
                    >
                      瓶颈: Token
                    </span>
                    <span
                      v-else
                      class="px-1.5 py-0.5 rounded text-[10px] font-semibold bg-gray-100 text-gray-700 border border-gray-200/70"
                    >
                      瓶颈: 次数
                    </span>
                  </div>
                </td>

                <!-- 6. 折损明细 -->
                <td class="py-3 px-3 whitespace-nowrap">
                  <div class="flex items-center gap-1 flex-wrap">
                    <span
                      v-if="row.supply.accounts_locked > 0"
                      class="inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded bg-rose-50 text-rose-700 border border-rose-200/70 text-[10px] font-mono font-semibold"
                    >
                      <Lock class="w-2.5 h-2.5" />
                      {{ row.supply.accounts_locked }}号日锁
                    </span>
                    <span
                      v-if="row.supply.accounts_offline > 0"
                      class="px-1.5 py-0.5 rounded bg-gray-100 text-gray-600 text-[10px] font-mono"
                    >
                      {{ row.supply.accounts_offline }}号离线
                    </span>
                    <span
                      v-if="row.supply.loss_503_requests > 0"
                      class="px-1.5 py-0.5 rounded bg-amber-50 text-amber-800 border border-amber-200/70 text-[10px] font-mono"
                    >
                      503暗扣 -{{ row.supply.loss_503_requests }}
                    </span>
                    <span
                      v-if="row.channel === 'ge' && (capacityStore.snapshot?.ge_status?.skipped_today || 0) > 0"
                      class="px-1.5 py-0.5 rounded bg-amber-50 text-amber-800 border border-amber-200/70 text-[10px] font-mono"
                    >
                      跳过耗损 -{{ capacityStore.snapshot?.ge_status?.skipped_today }}
                    </span>
                    <span
                      v-if="
                        row.supply.accounts_locked === 0 &&
                          row.supply.accounts_offline === 0 &&
                          row.supply.loss_503_requests === 0 &&
                          !(row.channel === 'ge' && (capacityStore.snapshot?.ge_status?.skipped_today || 0) > 0)
                      "
                      class="text-gray-300 font-mono"
                    >
                      —
                    </span>
                  </div>
                </td>

                <!-- 7. 已发未用 -->
                <td class="py-3 px-3 text-right font-mono tabular-nums whitespace-nowrap">
                  <span class="font-semibold text-gray-800">{{ row.liabilities.granted_unspent }} 次</span>
                  <div
                    v-if="row.liabilities.public_pool_unspent"
                    class="text-[10px] text-sky-600"
                  >
                    +公共池 {{ row.liabilities.public_pool_unspent }}
                  </div>
                  <div
                    v-if="row.liabilities.shared_max_exposure > 0"
                    class="text-[10px] text-amber-600"
                    title="多模型通配共享包可能流入的最大敞口"
                  >
                    +共享 {{ row.liabilities.shared_max_exposure }}
                  </div>
                </td>

                <!-- 8. 待开奖承诺 -->
                <td class="py-3 px-3 text-right font-mono tabular-nums whitespace-nowrap">
                  <span class="text-gray-700">{{ row.liabilities.pending_lottery }} 次</span>
                  <div
                    v-if="row.liabilities.pending_schedule > 0"
                    class="text-[10px] text-sky-700"
                  >
                    +自动补齐 {{ row.liabilities.pending_schedule }} 次
                  </div>
                  <div
                    v-if="row.liabilities.next_window_pending > 0"
                    class="text-[10px] text-gray-500"
                  >
                    下周期已排 {{ row.liabilities.next_window_pending }} 次
                  </div>
                  <div
                    v-if="row.liabilities.pending_redeem > 0"
                    class="text-[10px] text-purple-600"
                  >
                    +口令 {{ row.liabilities.pending_redeem }}
                  </div>
                </td>

                <!-- 9. 预计压力 -->
                <td class="py-3 px-3 text-right font-mono tabular-nums whitespace-nowrap">
                  <div class="text-gray-700">
                    ≈{{ Math.round(row.liabilities.expected_pressure_today) }} 次
                  </div>
                  <div class="text-[10px] text-gray-400">
                    兑现率 {{ Math.round((row.liabilities.redemption_rate || 0) * 100) }}%
                  </div>
                </td>

                <!-- 10. 安全可再发（支持负数红字缺口警示） -->
                <td class="py-3 px-3 text-right font-mono tabular-nums whitespace-nowrap">
                  <span
                    class="text-sm font-bold"
                    :class="
                      row.evaluation.safe_to_issue < 0
                        ? 'text-rose-600'
                        : row.evaluation.verdict === 'yellow'
                          ? 'text-amber-700'
                          : 'text-emerald-700'
                    "
                  >
                    {{ row.supply.unlimited ? '不限' : row.evaluation.safe_to_issue + ' 次' }}
                  </span>
                </td>

                <!-- 11. 状态灯 -->
                <td class="py-3 px-4 text-center whitespace-nowrap">
                  <span
                    class="inline-flex items-center px-2 py-0.5 rounded-full text-[11px] font-semibold border"
                    :class="verdictPill(row.evaluation.verdict).cls"
                  >
                    {{ verdictPill(row.evaluation.verdict).text }}
                  </span>
                </td>
              </tr>

              <!-- Expanded 7 PG Accounts Dual-Progress Accordion -->
              <tr
                v-if="row.channel === 'pg' && expandedModels.has(row.model) && row.accounts?.length"
                class="bg-gray-50/70"
              >
                <td
                  colspan="11"
                  class="px-5 py-4"
                >
                  <div class="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-4 gap-3">
                    <div
                      v-for="(acc, idx) in row.accounts"
                      :key="acc.account_id"
                      class="p-3 rounded-xl bg-white border border-gray-200/80 shadow-2xs space-y-2"
                    >
                      <div class="flex items-center justify-between gap-2">
                        <div class="flex items-center gap-1.5 min-w-0">
                          <span class="font-mono font-bold text-xs text-gray-900 truncate">
                            {{ privacyStore.maskAccountName(acc.name, idx, acc.account_id) }}
                          </span>
                          <span class="px-1.5 py-0.2 rounded bg-gray-100 text-gray-600 text-[10px] font-mono">
                            {{ acc.tier }}
                          </span>
                        </div>
                        <span
                          v-if="acc.inflight > 0"
                          class="px-1.5 py-0.2 rounded bg-emerald-50 text-emerald-700 text-[10px] font-mono"
                        >
                          在途 {{ acc.inflight }}
                        </span>
                      </div>

                      <DualQuotaBar
                        :account="acc"
                        compact
                        show-calibrate
                        @calibrate="openCalibrateModal($event, row)"
                      />
                    </div>
                  </div>
                </td>
              </tr>
            </template>
          </tbody>
        </table>
      </div>
    </section>

    <!-- ═════════════════════════════════════════════════════════════════════ -->
    <!-- 下半区：模块化发放容器 + 右侧实时预演评估卡                              -->
    <!-- ═════════════════════════════════════════════════════════════════════ -->
    <section class="space-y-4">
      <!-- Module Tabs + Automatic Issuance Budget Gate Button -->
      <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
        <div
          role="tablist"
          aria-label="额度发放方式切换"
          class="inline-flex flex-wrap p-1 bg-white border border-gray-200/85 rounded-2xl shadow-2xs gap-1"
        >
          <button
            type="button"
            role="tab"
            :aria-selected="activeTab === 'lottery'"
            class="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-xl text-xs font-semibold transition-all cursor-pointer"
            :class="
              activeTab === 'lottery'
                ? 'bg-brand-50 text-brand-700 ring-1 ring-brand-200/80'
                : 'text-gray-600 hover:text-gray-900 hover:bg-gray-50'
            "
            @click="activeTab = 'lottery'"
          >
            <Trophy class="w-3.5 h-3.5" />
            <span>🎯 定时/即时抽奖池</span>
            <span class="px-1.5 py-0.2 rounded-full bg-gray-100 text-gray-600 text-[10px] font-mono">
              {{ pools.filter((p) => p.status === 'open' || p.status === 'upcoming').length }}
            </span>
          </button>

          <button
            type="button"
            role="tab"
            :aria-selected="activeTab === 'direct'"
            class="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-xl text-xs font-semibold transition-all cursor-pointer"
            :class="
              activeTab === 'direct'
                ? 'bg-brand-50 text-brand-700 ring-1 ring-brand-200/80'
                : 'text-gray-600 hover:text-gray-900 hover:bg-gray-50'
            "
            @click="activeTab = 'direct'"
          >
            <Zap class="w-3.5 h-3.5" />
            <span>⚡ 定向与批量直充（含故障补偿）</span>
          </button>

          <button
            type="button"
            role="tab"
            :aria-selected="activeTab === 'redeem'"
            class="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-xl text-xs font-semibold transition-all cursor-pointer"
            :class="
              activeTab === 'redeem'
                ? 'bg-brand-50 text-brand-700 ring-1 ring-brand-200/80'
                : 'text-gray-600 hover:text-gray-900 hover:bg-gray-50'
            "
            @click="activeTab = 'redeem'"
          >
            <Ticket class="w-3.5 h-3.5" />
            <span>🎟️ 群口令福利兑换码</span>
            <span class="px-1.5 py-0.2 rounded-full bg-gray-100 text-gray-600 text-[10px] font-mono">
              {{ redeemCampaigns.filter((c) => c.enabled && c.remaining_claims > 0).length }}
            </span>
          </button>

          <button
            type="button"
            role="tab"
            :aria-selected="activeTab === 'public'"
            class="px-3.5 py-2 rounded-xl text-xs font-semibold transition-all cursor-pointer"
            :class="activeTab === 'public' ? 'bg-brand-50 text-brand-700 ring-1 ring-brand-200/80' : 'text-gray-600 hover:bg-gray-50'"
            @click="activeTab = 'public'"
          >
            🌊 公共池
          </button>

          <button
            type="button"
            role="tab"
            :aria-selected="activeTab === 'batches'"
            class="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-xl text-xs font-semibold transition-all cursor-pointer"
            :class="
              activeTab === 'batches'
                ? 'bg-brand-50 text-brand-700 ring-1 ring-brand-200/80'
                : 'text-gray-600 hover:text-gray-900 hover:bg-gray-50'
            "
            @click="activeTab = 'batches'"
          >
            <History class="w-3.5 h-3.5" />
            <span>📋 发放批次流水</span>
            <span class="px-1.5 py-0.2 rounded-full bg-gray-100 text-gray-600 text-[10px] font-mono">
              {{ batches.length }}
            </span>
          </button>
        </div>

        <!-- Lightweight Method Budgets Gate Button -->
        <Button
          variant="outline"
          size="sm"
          @click="budgetsModalOpen = true"
        >
          <Settings2 class="w-3.5 h-3.5 text-gray-500" />
          <span>⚙ 自动发放预算闸</span>
        </Button>
      </div>

      <!-- ═══ TABS 1 / 2 / 3 WITH RIGHT-SIDE LIVE PREVIEW CARD ═══ -->
      <PublicPoolPanel
        v-if="activeTab === 'public'"
        v-model="publicModel"
        :catalog="catalog"
        @changed="capacityStore.fetchCapacity()"
      />
      <div
        v-else-if="activeTab !== 'batches'"
        class="grid grid-cols-1 xl:grid-cols-12 gap-5 items-start"
      >
        <!-- LEFT 7 COLS: Active Form & Active Campaigns -->
        <div class="xl:col-span-7 space-y-5">
          <!-- ───────────────── TAB 1: LOTTERY POOLS ───────────────── -->
          <template v-if="activeTab === 'lottery'">
            <form
              class="bg-white border border-gray-200/85 rounded-2xl p-5 shadow-xs space-y-4"
              @submit.prevent="handleSavePool"
            >
              <div class="flex flex-wrap items-center justify-between gap-2 pb-3 border-b border-gray-100">
                <div>
                  <h3 class="text-sm font-bold text-gray-900">
                    {{ editingPoolId ? `编辑抽奖池 · ${lotteryForm.title}` : '新建定时报名 / 即抽即开奖池' }}
                  </h3>
                  <p class="text-[11px] text-gray-400">
                    中签奖励自动叠加至玩家固定 Key，到期仅回收剩余未用次数
                  </p>
                </div>

                <div class="flex items-center gap-2">
                  <Button
                    v-if="pools.length > 0 && !editingPoolId"
                    variant="secondary"
                    size="sm"
                    type="button"
                    @click="copyLastPoolParams"
                  >
                    <Copy class="w-3.5 h-3.5 text-brand-600" />
                    <span>复制上次奖池参数</span>
                  </Button>
                  <Button
                    v-if="editingPoolId"
                    variant="ghost"
                    size="sm"
                    type="button"
                    @click="resetLotteryForm"
                  >
                    取消编辑
                  </Button>
                </div>
              </div>

              <!-- Title & Mode -->
              <div class="grid grid-cols-1 sm:grid-cols-3 gap-3">
                <div class="sm:col-span-2">
                  <label class="block text-xs font-semibold text-gray-700 mb-1">
                    奖池标题 <span class="text-rose-500">*</span>
                  </label>
                  <input
                    v-model="lotteryForm.title"
                    type="text"
                    required
                    placeholder="例如：4C 晚场福利抽奖 · 第 12 期"
                    class="w-full px-3 py-2 text-xs bg-white border border-gray-200 rounded-xl focus:outline-none focus:ring-2 focus:ring-brand-500/30 focus:border-brand-500"
                  >
                </div>

                <div>
                  <label class="block text-xs font-semibold text-gray-700 mb-1">开奖模式</label>
                  <select
                    v-model="lotteryForm.mode"
                    :disabled="isPoolModeLocked"
                    class="w-full px-3 py-2 text-xs bg-white border border-gray-200 rounded-xl disabled:bg-gray-100"
                  >
                    <option value="scheduled">
                      定时报名自动开奖
                    </option>
                    <option value="instant">
                      名额池即抽即开
                    </option>
                  </select>
                </div>
              </div>

              <!-- Description -->
              <div>
                <input
                  v-model="lotteryForm.description"
                  type="text"
                  placeholder="可选说明（展示在玩家 /claim 领卡卡片上）"
                  class="w-full px-3 py-1.5 text-xs bg-gray-50 border border-gray-200 rounded-xl focus:bg-white focus:outline-none focus:border-brand-500"
                >
              </div>

              <!-- Draw Time & Signup Start -->
              <div class="grid grid-cols-1 sm:grid-cols-2 gap-3 p-3.5 rounded-xl bg-gray-50/80 border border-gray-200/80">
                <div class="space-y-1.5">
                  <label class="block text-xs font-semibold text-gray-700">
                    {{ lotteryForm.mode === 'scheduled' ? '开奖时间' : '截止时间' }} (UTC+8) <span class="text-rose-500">*</span>
                  </label>
                  <input
                    v-model="lotteryForm.drawAtLocal"
                    type="datetime-local"
                    required
                    class="w-full px-3 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl"
                  >
                  <div class="flex flex-wrap gap-1">
                    <button
                      v-for="preset in drawPresets"
                      :key="preset.key"
                      type="button"
                      class="px-2 py-0.5 text-[11px] bg-white border border-gray-200 hover:border-brand-400 rounded-lg cursor-pointer"
                      @click="lotteryForm.drawAtLocal = buildBeijingQuickPreset(preset.key)"
                    >
                      {{ preset.label }}
                    </button>
                  </div>
                </div>

                <div class="space-y-1.5">
                  <div class="flex items-center justify-between">
                    <label class="block text-xs font-semibold text-gray-700">报名开启时间 (可选)</label>
                    <button
                      v-if="lotteryForm.signupStartLocal"
                      type="button"
                      class="text-[11px] text-gray-400 hover:text-gray-600 cursor-pointer"
                      @click="lotteryForm.signupStartLocal = ''"
                    >
                      清空
                    </button>
                  </div>
                  <input
                    v-model="lotteryForm.signupStartLocal"
                    type="datetime-local"
                    class="w-full px-3 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl"
                  >
                  <p class="text-[11px] text-gray-400">
                    留空则发布后立刻开放参与
                  </p>
                </div>
              </div>

              <!-- Allowed Models -->
              <div class="space-y-1.5">
                <div class="text-xs font-semibold text-gray-700">
                  奖励开放模型（也可直接点击上方算力表任意模型行一键带入）
                </div>
                <ModelSelectorField
                  v-model="lotteryForm.allowedModels"
                  :catalog="catalog"
                  :loading="catalogLoading"
                />
              </div>

              <!-- Winner Count, Quota, TTL with Quick 16:00 Expiry Buttons -->
              <div class="p-3.5 rounded-xl bg-gray-50/80 border border-gray-200/80 space-y-3">
                <div class="grid grid-cols-2 sm:grid-cols-4 gap-3">
                  <div>
                    <label class="block text-[11px] font-semibold text-gray-700 mb-1">中奖份数 *</label>
                    <input
                      v-model.number="lotteryForm.winnerCount"
                      type="number"
                      min="1"
                      step="1"
                      required
                      class="w-full px-3 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl tabular-nums"
                    >
                  </div>

                  <div>
                    <label class="block text-[11px] font-semibold text-gray-700 mb-1">每份次数 (≥1) *</label>
                    <input
                      v-model.number="lotteryForm.rewardTotalRequests"
                      type="number"
                      min="0"
                      step="1"
                      class="w-full px-3 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl tabular-nums"
                    >
                  </div>

                  <div>
                    <label class="block text-[11px] font-semibold text-gray-700 mb-1">有效时长 (小时)</label>
                    <input
                      v-model.number="lotteryForm.rewardKeyTtlHours"
                      type="number"
                      min="0"
                      step="any"
                      required
                      class="w-full px-3 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl tabular-nums"
                      @input="expiry.automatic.value = false"
                    >
                  </div>

                  <div v-if="lotteryForm.mode === 'instant'">
                    <label class="block text-[11px] font-semibold text-gray-700 mb-1">中签概率 (0~1)</label>
                    <input
                      v-model="lotteryForm.winProbabilityText"
                      type="text"
                      placeholder="1.0"
                      class="w-full px-3 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl"
                    >
                  </div>
                  <div v-else>
                    <label class="block text-[11px] font-semibold text-gray-700 mb-1">RPM / 并发</label>
                    <div class="flex items-center gap-1">
                      <input
                        v-model.number="lotteryForm.rewardRpm"
                        type="number"
                        min="0"
                        class="w-1/2 px-2 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl"
                        title="每分钟限流 RPM"
                      >
                      <input
                        v-model.number="lotteryForm.rewardMaxConcurrency"
                        type="number"
                        min="0"
                        class="w-1/2 px-2 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl"
                        title="最大并发"
                      >
                    </div>
                  </div>
                </div>

                <!-- Quick 16:00 Expiry Presets -->
                <div class="flex flex-wrap items-center gap-1.5">
                  <span class="text-[11px] text-gray-500">奖励到期快捷对齐：</span>
                  <button
                    type="button"
                    class="px-2 py-0.5 text-[11px] font-medium bg-emerald-50 text-emerald-800 border border-emerald-200 rounded-lg hover:bg-emerald-100/70 cursor-pointer"
                    @click="expiry.align('next16')"
                  >
                    当个额度日 16:00 到期
                  </button>
                  <button
                    type="button"
                    class="px-2 py-0.5 text-[11px] font-medium bg-emerald-50 text-emerald-800 border border-emerald-200 rounded-lg hover:bg-emerald-100/70 cursor-pointer"
                    @click="expiry.align('tomorrow16')"
                  >
                    设为明日 16:00 到期
                  </button>
                  <button
                    type="button"
                    class="px-2 py-0.5 text-[11px] bg-white border border-gray-200 rounded-lg hover:border-brand-400 cursor-pointer"
                    @click="expiry.fixed(24)"
                  >
                    24 小时
                  </button>
                  <button
                    type="button"
                    class="px-2 py-0.5 text-[11px] bg-white border border-gray-200 rounded-lg hover:border-brand-400 cursor-pointer"
                    @click="expiry.fixed(48)"
                  >
                    48 小时
                  </button>
                </div>

                <details class="text-xs">
                  <summary class="cursor-pointer text-gray-500 hover:text-gray-800 font-medium select-none">
                    高级：按模型分桶额度 / 限定 Discord Role IDs
                  </summary>
                  <div class="pt-3 space-y-3">
                    <ModelQuotaBucketsField v-model="lotteryForm.rewardModelQuotas" />
                    <div>
                      <label class="block text-[11px] font-semibold text-gray-600 mb-1">
                        限定参与 Discord Role IDs（逗号分隔，留空不限）
                      </label>
                      <input
                        v-model="lotteryForm.allowedRoleIdsText"
                        type="text"
                        placeholder="留空则所有已验证成员可参与"
                        class="w-full px-3 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl"
                      >
                    </div>
                  </div>
                </details>
              </div>

              <div class="flex items-center justify-end gap-2 pt-1">
                <Button
                  variant="primary"
                  type="submit"
                  :loading="savingPool"
                >
                  {{ editingPoolId ? '保存奖池修改' : '发布抽奖池' }}
                </Button>
              </div>
            </form>

            <!-- Active & Historical Lottery Pools List -->
            <div class="space-y-3">
              <div class="flex flex-wrap items-center justify-between gap-2">
                <h4 class="text-xs font-bold text-gray-700 uppercase tracking-wider">
                  抽奖池列表 ({{ pools.length }})
                </h4>

                <form
                  class="flex items-center gap-1.5 text-xs text-gray-600 bg-white border border-gray-200/85 rounded-xl px-2.5 py-1.5 shadow-2xs"
                  @submit.prevent="handleSaveHistoryHideHours"
                >
                  <EyeOff class="w-3.5 h-3.5 text-gray-400 shrink-0" />
                  <span>开奖后</span>
                  <input
                    v-model.number="historyHideHoursInput"
                    type="number"
                    min="0"
                    max="87600"
                    step="any"
                    class="w-16 px-2 py-0.5 text-xs font-mono text-center bg-gray-50 border border-gray-200 rounded-lg focus:outline-none focus:bg-white focus:border-brand-500 tabular-nums"
                    @focus="historyHideEditing = true"
                    @blur="historyHideEditing = false"
                  >
                  <span>小时隐藏历史</span>
                  <Button
                    type="submit"
                    :variant="
                      Number(historyHideHoursInput) !== savedHistoryHideHours
                        ? 'primary'
                        : 'secondary'
                    "
                    size="sm"
                    :loading="savingHistoryHide"
                  >
                    保存
                  </Button>
                </form>
              </div>

              <div
                v-if="pools.length === 0"
                class="bg-white border border-gray-200/80 rounded-2xl p-8 text-center text-xs text-gray-400"
              >
                当前暂无抽奖池记录，在上方表单填写后即可结合右侧算力预演安全发布。
              </div>

              <div
                v-for="pool in pools"
                :key="pool.id"
                class="bg-white border border-gray-200/85 rounded-2xl p-4 shadow-2xs space-y-3"
              >
                <div class="flex flex-col sm:flex-row sm:items-start justify-between gap-3">
                  <div class="space-y-1.5 min-w-0">
                    <div class="flex items-center gap-2 flex-wrap">
                      <Badge
                        size="sm"
                        :variant="poolStatusMeta(pool.status).variant"
                      >
                        {{ poolStatusMeta(pool.status).label }}
                      </Badge>
                      <Badge
                        size="sm"
                        :variant="pool.mode === 'scheduled' ? 'blue' : 'amber'"
                      >
                        {{ pool.mode === 'scheduled' ? '定时开奖' : '即抽即开' }}
                      </Badge>
                      <Badge
                        v-if="pool.status === 'drawn'"
                        size="sm"
                        :variant="pool.public_visible ? 'green' : 'gray'"
                      >
                        {{
                          pool.public_visible
                            ? pool.public_visibility === 'visible'
                              ? '前端常驻显示'
                              : '前端展示中'
                            : '前端已隐藏'
                        }}
                      </Badge>
                      <span class="font-bold text-sm text-gray-900 truncate">{{ pool.title }}</span>
                    </div>

                    <div class="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-gray-600">
                      <span>
                        {{ pool.mode === 'scheduled' ? '开奖' : '截止' }}:
                        <strong class="font-mono text-gray-900">{{ formatBeijingTime(pool.draw_at) }}</strong>
                        <span
                          v-if="pool.status === 'open'"
                          class="ml-1 px-1.5 py-0.2 rounded bg-emerald-50 text-emerald-700 font-mono text-[11px]"
                        >
                          {{ formatRemainingCountdown(pool.draw_at, capacityStore.nowSec) }}
                        </span>
                        <span
                          v-else-if="
                            pool.status === 'drawn' &&
                              pool.public_visible &&
                              pool.public_auto_hide_at
                          "
                          class="ml-1 text-[11px] text-gray-400"
                        >
                          ({{ formatBeijingTime(pool.public_auto_hide_at) }} 自动隐藏)
                        </span>
                      </span>

                      <span v-if="pool.mode === 'scheduled'">
                        报名 <strong>{{ pool.signup_count }}</strong> / 名额 <strong>{{ pool.winner_count }}</strong>
                        <template v-if="pool.status === 'drawn'">
                          (中签 <strong class="text-emerald-600">{{ pool.won_count }}</strong>)
                        </template>
                      </span>
                      <span v-else>
                        余 <strong class="text-brand-600">{{ pool.remaining_slots }}</strong> / {{ pool.winner_count }} 份
                      </span>
                    </div>

                    <div class="flex flex-wrap gap-1.5 pt-0.5">
                      <span
                        v-for="m in pool.allowed_models"
                        :key="m"
                        class="px-2 py-0.5 rounded text-[11px] font-mono bg-emerald-50 text-emerald-700 border border-emerald-200/70"
                      >
                        {{ m === '*' ? '全模型(*)' : shortModelTag(m) }}
                      </span>
                      <span class="px-2 py-0.5 rounded text-[11px] font-mono bg-gray-100 text-gray-700">
                        每份 {{ pool.reward_total_requests }} 次 · {{ pool.reward_quota_day ? '当个额度日 16:00 到期' : pool.reward_key_ttl_hours ? pool.reward_key_ttl_hours + 'h' : '永久有效' }}
                      </span>
                    </div>
                  </div>

                  <div class="flex items-center gap-1.5 flex-wrap shrink-0">
                    <Button
                      variant="secondary"
                      size="sm"
                      @click="openParticipantsModal(pool)"
                    >
                      <Users class="w-3.5 h-3.5" />
                      <span>名单</span>
                    </Button>
                    <Button
                      v-if="pool.status === 'drawn'"
                      variant="secondary"
                      size="sm"
                      :loading="poolActionBusyId === pool.id"
                      @click="handleTogglePoolVisibility(pool)"
                    >
                      <EyeOff
                        v-if="pool.public_visible"
                        class="w-3.5 h-3.5 text-gray-500"
                      />
                      <Eye
                        v-else
                        class="w-3.5 h-3.5 text-brand-600"
                      />
                      <span>{{ pool.public_visible ? '前端隐藏' : '前端显示' }}</span>
                    </Button>
                    <Button
                      v-if="pool.status === 'open' || pool.status === 'upcoming'"
                      variant="secondary"
                      size="sm"
                      @click="loadPoolForEdit(pool)"
                    >
                      <Edit3 class="w-3.5 h-3.5" />
                      <span>编辑</span>
                    </Button>
                    <Button
                      v-if="pool.status === 'open' || pool.status === 'upcoming'"
                      variant="primary"
                      size="sm"
                      :loading="poolActionBusyId === pool.id"
                      @click="handleDrawNow(pool)"
                    >
                      <Play class="w-3.5 h-3.5" />
                      <span>立即开奖</span>
                    </Button>
                    <Button
                      v-if="pool.status === 'open' || pool.status === 'upcoming'"
                      variant="outline"
                      size="sm"
                      :disabled="poolActionBusyId === pool.id"
                      @click="handleCancelPool(pool)"
                    >
                      <Ban class="w-3.5 h-3.5 text-amber-600" />
                    </Button>
                    <Button
                      variant="danger"
                      size="sm"
                      :disabled="poolActionBusyId === pool.id"
                      @click="handleDeletePool(pool)"
                    >
                      <Trash2 class="w-3.5 h-3.5" />
                    </Button>
                  </div>
                </div>
              </div>
            </div>
          </template>

          <!-- ───────────────── TAB 2: DIRECT & FAULT COMPENSATION ───────────────── -->
          <template v-else-if="activeTab === 'direct'">
            <form
              class="bg-white border border-gray-200/85 rounded-2xl p-5 shadow-xs space-y-4"
              @submit.prevent="handleIssueDirect"
            >
              <div class="pb-3 border-b border-gray-100">
                <h3 class="text-sm font-bold text-gray-900">
                  定向与批量直充（含故障时间窗受损玩家一键补偿）
                </h3>
                <p class="text-[11px] text-gray-400 mt-0.5">
                  直接写入目标玩家的固定 Key 名下额度包，自带幂等保护与批次流水追踪。
                </p>
              </div>

              <!-- Target Mode Selector -->
              <div class="grid grid-cols-1 sm:grid-cols-3 gap-2.5">
                <button
                  type="button"
                  class="p-3 rounded-xl border text-left text-xs transition-all cursor-pointer"
                  :class="
                    directForm.targetMode === 'players'
                      ? 'bg-brand-50/70 border-brand-400 ring-1 ring-brand-300'
                      : 'bg-white border-gray-200 hover:bg-gray-50'
                  "
                  @click="directForm.targetMode = 'players'"
                >
                  <div class="font-bold text-gray-900">
                    ① 指定玩家
                  </div>
                  <div class="text-[11px] text-gray-500 mt-0.5">
                    昵称 / Discord ID 多行粘贴
                  </div>
                </button>

                <button
                  type="button"
                  class="p-3 rounded-xl border text-left text-xs transition-all cursor-pointer"
                  :class="
                    directForm.targetMode === 'group'
                      ? 'bg-brand-50/70 border-brand-400 ring-1 ring-brand-300'
                      : 'bg-white border-gray-200 hover:bg-gray-50'
                  "
                  @click="directForm.targetMode = 'group'"
                >
                  <div class="font-bold text-gray-900">
                    ② 按身份组批量
                  </div>
                  <div class="text-[11px] text-gray-500 mt-0.5">
                    向组内全部启用成员普发
                  </div>
                </button>

                <button
                  type="button"
                  class="p-3 rounded-xl border text-left text-xs transition-all cursor-pointer"
                  :class="
                    directForm.targetMode === 'fault_window'
                      ? 'bg-amber-50/80 border-amber-400 ring-1 ring-amber-300'
                      : 'bg-white border-gray-200 hover:bg-gray-50'
                  "
                  @click="directForm.targetMode = 'fault_window'; directForm.title = '故障时段自动补偿'"
                >
                  <div class="font-bold text-gray-900">
                    ③ 按故障时段补偿
                  </div>
                  <div class="text-[11px] text-gray-500 mt-0.5">
                    自动筛选遭遇 5xx/429 玩家
                  </div>
                </button>
              </div>

              <!-- Target Specific Controls -->
              <div
                v-if="directForm.targetMode === 'players'"
                class="space-y-2 p-3.5 rounded-xl bg-gray-50/80 border border-gray-200/80"
              >
                <div class="flex items-center justify-between text-xs">
                  <label class="font-semibold text-gray-700">
                    目标玩家列表（支持 Discord ID、Discord 用户名或昵称，换行或逗号分隔）
                  </label>
                  <span class="font-mono text-brand-700 font-bold">
                    已识别 {{ parsedPlayerIdentifiers.length }} 人
                  </span>
                </div>
                <textarea
                  v-model="directForm.playersText"
                  rows="3"
                  placeholder="例如：&#10;123456789012345678&#10;kasugano"
                  class="w-full px-3 py-2 text-xs font-mono bg-white border border-gray-200 rounded-xl focus:outline-none focus:border-brand-500"
                />

                <!-- Quick Player Search & Click-to-Add -->
                <div
                  v-if="knownPlayers.length > 0"
                  class="space-y-1.5 pt-1"
                >
                  <input
                    v-model="playerQuickPickQuery"
                    type="text"
                    placeholder="快捷检索已注册玩家并点击加入上方列表…"
                    class="w-full px-3 py-1.5 text-xs bg-white border border-gray-200 rounded-xl"
                  >
                  <div class="flex flex-wrap gap-1.5">
                    <button
                      v-for="p in quickFilteredPlayers"
                      :key="p.player_id"
                      type="button"
                      class="px-2 py-0.5 rounded-lg text-[11px] bg-white hover:bg-brand-50 border border-gray-200 hover:border-brand-300 text-gray-700 cursor-pointer"
                      @click="appendPlayerToDirect(p)"
                    >
                      + {{ privacyStore.maskPlayerName(p.display_name, p.discord_id || p.player_id) }}
                    </button>
                  </div>
                </div>
              </div>

              <div
                v-else-if="directForm.targetMode === 'group'"
                class="p-3.5 rounded-xl bg-gray-50/80 border border-gray-200/80 space-y-2"
              >
                <label class="block text-xs font-semibold text-gray-700">选择目标身份组</label>
                <select
                  v-model="directForm.groupId"
                  class="w-full px-3 py-2 text-xs bg-white border border-gray-200 rounded-xl"
                >
                  <option
                    v-for="g in groups"
                    :key="g.id"
                    :value="g.id"
                  >
                    {{ g.name }} ({{ g.id }})
                  </option>
                </select>
              </div>

              <div
                v-else
                class="p-3.5 rounded-xl bg-amber-50/50 border border-amber-200/80 space-y-3"
              >
                <div class="flex flex-wrap items-center justify-between gap-2 text-xs">
                  <span class="font-bold text-amber-900">
                    故障发生时间窗 (北京时间 UTC+8)
                  </span>
                  <span class="font-mono text-amber-800">
                    {{
                      estimatingFault
                        ? '正在扫描报错流水…'
                        : `近期流水预估命中 ${estimatedFaultPlayers} 名报错玩家`
                    }}
                  </span>
                </div>

                <div class="grid grid-cols-1 sm:grid-cols-2 gap-3">
                  <div>
                    <label class="block text-[11px] font-semibold text-gray-700 mb-1">起始时间</label>
                    <input
                      v-model="directForm.faultStartLocal"
                      type="datetime-local"
                      class="w-full px-3 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl"
                    >
                  </div>
                  <div>
                    <label class="block text-[11px] font-semibold text-gray-700 mb-1">结束时间</label>
                    <input
                      v-model="directForm.faultEndLocal"
                      type="datetime-local"
                      class="w-full px-3 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl"
                    >
                  </div>
                </div>

                <div class="flex flex-wrap gap-1.5">
                  <button
                    type="button"
                    class="px-2 py-0.5 text-[11px] bg-white border border-amber-200 rounded-lg text-amber-900 hover:bg-amber-100/60 cursor-pointer"
                    @click="applyFaultWindowPreset(30)"
                  >
                    近 30 分钟
                  </button>
                  <button
                    type="button"
                    class="px-2 py-0.5 text-[11px] bg-white border border-amber-200 rounded-lg text-amber-900 hover:bg-amber-100/60 cursor-pointer"
                    @click="applyFaultWindowPreset(60)"
                  >
                    近 1 小时
                  </button>
                  <button
                    type="button"
                    class="px-2 py-0.5 text-[11px] bg-white border border-amber-200 rounded-lg text-amber-900 hover:bg-amber-100/60 cursor-pointer"
                    @click="applyFaultWindowPreset(180)"
                  >
                    近 3 小时
                  </button>
                </div>
              </div>

              <!-- Title & Models -->
              <div>
                <label class="block text-xs font-semibold text-gray-700 mb-1">
                  发放批次标题 <span class="text-rose-500">*</span>
                </label>
                <input
                  v-model="directForm.title"
                  type="text"
                  required
                  placeholder="例如：晚高峰 503 补偿 / 群活动额外赠额"
                  class="w-full px-3 py-2 text-xs bg-white border border-gray-200 rounded-xl"
                >
              </div>

              <div class="space-y-1.5">
                <div class="text-xs font-semibold text-gray-700">
                  奖励开放模型
                </div>
                <ModelSelectorField
                  v-model="directForm.allowedModels"
                  :catalog="catalog"
                  :loading="catalogLoading"
                />
              </div>

              <!-- Quota & Expiry -->
              <div class="p-3.5 rounded-xl bg-gray-50/80 border border-gray-200/80 space-y-3">
                <div class="grid grid-cols-1 sm:grid-cols-3 gap-3">
                  <div>
                    <label class="block text-[11px] font-semibold text-gray-700 mb-1">每人发放次数 (≥1) *</label>
                    <input
                      v-model.number="directForm.quotaRequests"
                      type="number"
                      min="1"
                      step="1"
                      required
                      class="w-full px-3 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl tabular-nums"
                    >
                  </div>

                  <div>
                    <label class="block text-[11px] font-semibold text-gray-700 mb-1">到期方式</label>
                    <select
                      v-model="directForm.expiryMode"
                      class="w-full px-3 py-1.5 text-xs bg-white border border-gray-200 rounded-xl"
                    >
                      <option value="ttl">
                        按有效小时数
                      </option>
                      <option value="datetime">
                        指定北京时间截止点
                      </option>
                    </select>
                  </div>

                  <div v-if="directForm.expiryMode === 'ttl'">
                    <label class="block text-[11px] font-semibold text-gray-700 mb-1">有效时长 (小时)</label>
                    <input
                      v-model.number="directForm.ttlHours"
                      required
                      type="number"
                      min="0"
                      step="any"
                      class="w-full px-3 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl tabular-nums"
                    >
                  </div>
                  <div v-else>
                    <label class="block text-[11px] font-semibold text-gray-700 mb-1">截止时间 (UTC+8)</label>
                    <input
                      v-model="directForm.expiresAtLocal"
                      type="datetime-local"
                      class="w-full px-3 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl"
                    >
                  </div>
                </div>

                <div class="flex flex-wrap items-center gap-1.5">
                  <span class="text-[11px] text-gray-500">快捷到期：</span>
                  <button
                    type="button"
                    class="px-2 py-0.5 text-[11px] font-medium bg-emerald-50 text-emerald-800 border border-emerald-200 rounded-lg cursor-pointer"
                    @click="setDirectExpiry16('next16')"
                  >
                    当个额度日 16:00 到期
                  </button>
                  <button
                    type="button"
                    class="px-2 py-0.5 text-[11px] font-medium bg-emerald-50 text-emerald-800 border border-emerald-200 rounded-lg cursor-pointer"
                    @click="setDirectExpiry16('tomorrow16')"
                  >
                    明日 16:00 到期
                  </button>
                  <button
                    type="button"
                    class="px-2 py-0.5 text-[11px] bg-white border border-gray-200 rounded-lg cursor-pointer"
                    @click="directForm.expiryMode = 'ttl'; directForm.ttlHours = 24"
                  >
                    24 小时
                  </button>
                  <button
                    type="button"
                    class="px-2 py-0.5 text-[11px] bg-white border border-gray-200 rounded-lg cursor-pointer"
                    @click="directForm.expiryMode = 'ttl'; directForm.ttlHours = 72"
                  >
                    72 小时
                  </button>
                </div>
              </div>

              <div class="flex items-center justify-end">
                <Button
                  variant="primary"
                  type="submit"
                  :loading="issuingDirect"
                >
                  <Zap class="w-4 h-4" />
                  <span>确认立即发放额度</span>
                </Button>
              </div>
            </form>
          </template>

          <!-- ───────────────── TAB 3: REDEEM CODES ───────────────── -->
          <template v-else-if="activeTab === 'redeem'">
            <form
              class="bg-white border border-gray-200/85 rounded-2xl p-5 shadow-xs space-y-4"
              @submit.prevent="handleCreateRedeemCode"
            >
              <div class="pb-3 border-b border-gray-100">
                <h3 class="text-sm font-bold text-gray-900">
                  创建群口令福利兑换码
                </h3>
                <p class="text-[11px] text-gray-400 mt-0.5">
                  已登录 Discord 认证的玩家可在 <code>/claim</code> 输入口令核销，同一活动每人限领 1 次。
                </p>
              </div>

              <div class="grid grid-cols-1 sm:grid-cols-2 gap-3">
                <div>
                  <label class="block text-xs font-semibold text-gray-700 mb-1">
                    活动标题 <span class="text-rose-500">*</span>
                  </label>
                  <input
                    v-model="redeemForm.title"
                    type="text"
                    required
                    placeholder="例如：周末口令福利"
                    class="w-full px-3 py-2 text-xs bg-white border border-gray-200 rounded-xl"
                  >
                </div>

                <div>
                  <label class="block text-xs font-semibold text-gray-700 mb-1">
                    公共口令码（留空自动生成 8 位大写码）
                  </label>
                  <div class="flex items-center gap-1.5">
                    <input
                      v-model="redeemForm.code"
                      type="text"
                      placeholder="如 KASU2026"
                      class="flex-1 px-3 py-2 text-xs font-mono uppercase bg-white border border-gray-200 rounded-xl"
                    >
                    <Button
                      variant="secondary"
                      size="sm"
                      type="button"
                      @click="generateRandomRedeemCode"
                    >
                      <Sparkles class="w-3.5 h-3.5 text-brand-600" />
                      <span>随机</span>
                    </Button>
                  </div>
                </div>
              </div>

              <div class="space-y-1.5">
                <div class="text-xs font-semibold text-gray-700">
                  奖励开放模型
                </div>
                <ModelSelectorField
                  v-model="redeemForm.allowedModels"
                  :catalog="catalog"
                  :loading="catalogLoading"
                />
              </div>

              <div class="p-3.5 rounded-xl bg-gray-50/80 border border-gray-200/80 space-y-3">
                <div class="grid grid-cols-1 sm:grid-cols-3 gap-3">
                  <div>
                    <label class="block text-[11px] font-semibold text-gray-700 mb-1">总库存份数 *</label>
                    <input
                      v-model.number="redeemForm.maxClaims"
                      type="number"
                      min="1"
                      step="1"
                      required
                      class="w-full px-3 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl tabular-nums"
                    >
                  </div>

                  <div>
                    <label class="block text-[11px] font-semibold text-gray-700 mb-1">每份奖励次数 (≥1) *</label>
                    <input
                      v-model.number="redeemForm.quotaRequests"
                      type="number"
                      min="1"
                      step="1"
                      required
                      class="w-full px-3 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl tabular-nums"
                    >
                  </div>

                  <div>
                    <label class="block text-[11px] font-semibold text-gray-700 mb-1">领到后有效 (小时)</label>
                    <input
                      v-model.number="redeemForm.rewardTtlHours"
                      type="number"
                      min="0.0001"
                      step="any"
                      required
                      class="w-full px-3 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl tabular-nums"
                      @input="redeemForm.rewardQuotaDay = false"
                    >
                  </div>
                </div>

                <div class="space-y-1.5">
                  <div class="flex items-center justify-between">
                    <label class="text-[11px] font-semibold text-gray-700">口令核销截止时间 (UTC+8)</label>
                    <div class="flex items-center gap-1">
                      <button
                        type="button"
                        class="px-2 py-0.5 text-[11px] bg-emerald-50 text-emerald-800 border border-emerald-200 rounded-lg cursor-pointer"
                        @click="redeemForm.rewardQuotaDay = true; redeemForm.expiresAtLocal = buildBeijingQuickPreset('next16'); redeemForm.rewardTtlHours = getHoursUntilBeijing16('next16')"
                      >
                        当个额度日 16:00
                      </button>
                      <button
                        type="button"
                        class="px-2 py-0.5 text-[11px] bg-emerald-50 text-emerald-800 border border-emerald-200 rounded-lg cursor-pointer"
                        @click="redeemForm.rewardQuotaDay = false; redeemForm.expiresAtLocal = buildBeijingQuickPreset('tomorrow16'); redeemForm.rewardTtlHours = getHoursUntilBeijing16('tomorrow16')"
                      >
                        明日 16:00
                      </button>
                    </div>
                  </div>
                  <input
                    v-model="redeemForm.expiresAtLocal"
                    type="datetime-local"
                    class="w-full sm:w-64 px-3 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl"
                  >
                </div>
              </div>

              <div class="flex items-center justify-end">
                <Button
                  variant="primary"
                  type="submit"
                  :loading="creatingRedeem"
                >
                  <Ticket class="w-4 h-4" />
                  <span>生成并发布口令码</span>
                </Button>
              </div>
            </form>

            <!-- Active Redeem Code Campaigns List -->
            <div class="space-y-3">
              <h4 class="text-xs font-bold text-gray-700 uppercase tracking-wider">
                已发布口令列表 ({{ redeemCampaigns.length }})
              </h4>

              <div
                v-if="redeemCampaigns.length === 0"
                class="bg-white border border-gray-200/80 rounded-2xl p-8 text-center text-xs text-gray-400"
              >
                当前暂无口令福利活动
              </div>

              <div
                v-for="c in redeemCampaigns"
                :key="c.id"
                class="bg-white border border-gray-200/85 rounded-2xl p-4 shadow-2xs flex flex-col sm:flex-row sm:items-center justify-between gap-3"
              >
                <div class="space-y-1.5 min-w-0">
                  <div class="flex items-center gap-2 flex-wrap">
                    <span class="px-2.5 py-0.5 rounded-lg bg-purple-50 text-purple-800 border border-purple-200 font-mono font-bold text-xs">
                      {{ c.code }}
                    </span>
                    <span class="font-bold text-sm text-gray-900">{{ c.title }}</span>
                    <Badge
                      size="sm"
                      :variant="!c.enabled ? 'red' : c.remaining_claims > 0 ? 'green' : 'gray'"
                    >
                      {{ !c.enabled ? '已停用' : c.remaining_claims > 0 ? '可领取' : '已领完' }}
                    </Badge>
                  </div>

                  <div class="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs font-mono text-gray-600">
                    <span>
                      已领 <strong class="text-gray-900">{{ c.claimed_count }}</strong> / {{ c.max_claims }} 份（余 {{ c.remaining_claims }}）
                    </span>
                    <span>
                      奖励: {{ c.allowed_models.map((m) => shortModelTag(m)).join(', ') }} × {{ c.quota_requests }} 次 ({{ c.reward_quota_day ? '当个额度日 16:00 到期' : c.reward_ttl_hours + 'h' }})
                    </span>
                    <span v-if="c.expires_at">
                      截止: {{ formatBeijingTime(c.expires_at) }}
                    </span>
                  </div>
                </div>

                <div class="flex items-center gap-1.5 shrink-0 flex-wrap">
                  <Button
                    variant="secondary"
                    size="sm"
                    @click="copy(buildDiscordRedeemCopyText(c), `rc:${c.id}`, '已复制 Discord 群发口令文案')"
                  >
                    <Check
                      v-if="copied === `rc:${c.id}`"
                      class="w-3.5 h-3.5 text-emerald-600"
                    />
                    <Copy
                      v-else
                      class="w-3.5 h-3.5 text-brand-600"
                    />
                    <span>复制发群文案</span>
                  </Button>

                  <Button
                    variant="outline"
                    size="sm"
                    :disabled="redeemBusyId === c.id"
                    @click="handleToggleRedeem(c)"
                  >
                    {{ c.enabled ? '暂停' : '启用' }}
                  </Button>

                  <Button
                    variant="danger"
                    size="sm"
                    :disabled="redeemBusyId === c.id"
                    @click="handleDeleteRedeem(c)"
                  >
                    <Trash2 class="w-3.5 h-3.5" />
                  </Button>
                </div>
              </div>
            </div>
          </template>
        </div>

        <!-- RIGHT 5 COLS: Resident Live Issuance Impact Preview Card -->
        <div class="xl:col-span-5">
          <IssuancePreviewCard
            :payload="activePreviewPayload"
            :context-label="previewContextLabel"
          />
        </div>
      </div>

      <!-- ═══ TAB 4: ISSUANCE BATCHES LEDGER & ONE-CLICK REVOKE ═══ -->
      <div
        v-else
        class="bg-white border border-gray-200/85 rounded-2xl shadow-xs overflow-hidden"
      >
        <div class="px-5 py-3.5 border-b border-gray-100 flex items-center justify-between">
          <div>
            <h3 class="text-sm font-bold text-gray-900">
              全部额度发放批次流水
            </h3>
            <p class="text-[11px] text-gray-400">
              涵盖抽奖开奖、定向直充、故障补偿与口令核销批次；支持一键安全回收尚未消耗的剩余次数。
            </p>
          </div>
          <Button
            variant="secondary"
            size="sm"
            :loading="loadingSubData"
            @click="fetchSubData"
          >
            <RefreshCw class="w-3.5 h-3.5" />
            <span>刷新流水</span>
          </Button>
        </div>

        <div
          v-if="batches.length === 0"
          class="py-12 text-center text-xs text-gray-400"
        >
          暂无发放批次流水记录
        </div>

        <div
          v-else
          class="overflow-x-auto"
        >
          <table class="w-full text-left border-collapse text-xs">
            <thead>
              <tr class="bg-gray-50/80 border-b border-gray-100 text-[11px] font-semibold text-gray-500">
                <th class="py-3 px-4">
                  来源 / 批次标题
                </th>
                <th class="py-3 px-3">
                  开放模型
                </th>
                <th class="py-3 px-3 text-right">
                  人数 × 份额
                </th>
                <th class="py-3 px-3">
                  已用 / 总发 (兑现率)
                </th>
                <th class="py-3 px-3 text-right">
                  当前剩余有效
                </th>
                <th class="py-3 px-3">
                  到期时间
                </th>
                <th class="py-3 px-4 text-right">
                  操作
                </th>
              </tr>
            </thead>
            <tbody class="divide-y divide-gray-100">
              <tr
                v-for="b in batches"
                :key="b.batch_id"
                class="hover:bg-gray-50/60"
                :class="{ 'opacity-65': b.revoked || b.active_remaining <= 0 }"
              >
                <td class="py-3 px-4">
                  <div class="flex items-center gap-2 flex-wrap">
                    <Badge
                      size="sm"
                      :variant="batchSourceMeta(b.source_type).variant"
                    >
                      {{ batchSourceMeta(b.source_type).label }}
                    </Badge>
                    <span class="font-bold text-gray-900">{{ b.title }}</span>
                  </div>
                  <div class="text-[11px] font-mono text-gray-400 mt-0.5">
                    {{ formatBeijingTime(b.created_at, { withYear: true }) }} · {{ b.batch_id }}
                  </div>
                </td>

                <td class="py-3 px-3">
                  <div class="flex flex-wrap gap-1">
                    <span
                      v-for="m in b.allowed_models"
                      :key="m"
                      class="px-1.5 py-0.5 rounded bg-gray-100 text-gray-700 font-mono text-[11px]"
                    >
                      {{ shortModelTag(m) }}
                    </span>
                  </div>
                </td>

                <td class="py-3 px-3 text-right font-mono tabular-nums">
                  {{ b.recipient_count }} 人 × {{ b.per_recipient_quota }} 次
                </td>

                <td class="py-3 px-3 min-w-[160px]">
                  <div class="flex items-center justify-between text-[11px] font-mono mb-1">
                    <span>{{ b.total_used }} / {{ b.total_issued }} 次</span>
                    <span class="text-gray-500">
                      {{ b.total_issued > 0 ? Math.round((b.total_used / b.total_issued) * 100) : 0 }}%
                    </span>
                  </div>
                  <div class="h-1.5 bg-gray-100 rounded-full overflow-hidden">
                    <div
                      class="h-full bg-brand-500 rounded-full"
                      :style="{
                        width: `${b.total_issued > 0 ? Math.min(100, (b.total_used / b.total_issued) * 100) : 0}%`,
                      }"
                    />
                  </div>
                </td>

                <td class="py-3 px-3 text-right font-mono tabular-nums">
                  <strong :class="b.active_remaining > 0 ? 'text-emerald-700' : 'text-gray-400'">
                    {{ b.active_remaining }} 次
                  </strong>
                  <div
                    v-if="b.total_revoked > 0"
                    class="text-[10px] text-rose-600"
                  >
                    已撤回 {{ b.total_revoked }}
                  </div>
                </td>

                <td class="py-3 px-3 font-mono text-[11px] text-gray-500">
                  {{ b.expires_at ? formatBeijingTime(b.expires_at, { withYear: true }) : '永久' }}
                </td>

                <td class="py-3 px-4 text-right">
                  <Button
                    v-if="!b.revoked && b.active_remaining > 0"
                    variant="danger"
                    size="sm"
                    :loading="revokingBatchId === b.batch_id"
                    @click="handleRevokeBatch(b)"
                  >
                    <Undo2 class="w-3.5 h-3.5" />
                    <span>撤回未用额度</span>
                  </Button>
                  <span
                    v-else
                    class="text-[11px] text-gray-400"
                  >
                    {{ b.revoked ? '已撤回' : '无剩余可撤' }}
                  </span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </section>

    <!-- Participants & Winners Modal (with Screenshot Privacy Masking) -->
    <Modal
      v-model="poolDetailModalOpen"
      :title="activePoolDetail ? `报名与中签名单 · ${activePoolDetail.title}` : '报名与中签名单'"
      max-width="2xl"
    >
      <div
        v-if="poolDetailLoading"
        class="py-10 text-center text-xs text-gray-400"
      >
        正在加载参与名单…
      </div>
      <div
        v-else-if="activePoolDetail"
        class="space-y-4"
      >
        <div class="flex flex-wrap items-center justify-between gap-2 px-3.5 py-2.5 bg-gray-50 rounded-xl text-xs text-gray-600">
          <span>
            总参与: <strong class="text-gray-900">{{ activePoolDetail.entries.length }}</strong> 人 ·
            已中签: <strong class="text-emerald-600">{{ activePoolDetail.won_count }}</strong> / {{ activePoolDetail.winner_count }} 份
          </span>
          <span v-if="activePoolDetail.drawn_at">
            开奖时间: {{ formatBeijingTime(activePoolDetail.drawn_at, { withYear: true, withSeconds: true }) }}
          </span>
        </div>

        <div
          v-if="activePoolDetail.entries.length === 0"
          class="py-8 text-center text-xs text-gray-400 border border-dashed border-gray-200 rounded-xl"
        >
          暂无玩家报名记录
        </div>

        <div
          v-else
          class="overflow-x-auto border border-gray-100 rounded-xl"
        >
          <table class="w-full text-left border-collapse text-xs">
            <thead>
              <tr class="bg-gray-50 text-gray-500 font-semibold border-b border-gray-100">
                <th class="py-2.5 px-3.5">
                  Discord 玩家
                </th>
                <th class="py-2.5 px-3.5">
                  报名 IP
                </th>
                <th class="py-2.5 px-3.5">
                  参与时间 (UTC+8)
                </th>
                <th class="py-2.5 px-3.5">
                  状态
                </th>
                <th class="py-2.5 px-3.5">
                  绑定专属密钥
                </th>
              </tr>
            </thead>
            <tbody class="divide-y divide-gray-100">
              <tr
                v-for="entry in activePoolDetail.entries"
                :key="entry.discord_id"
                class="hover:bg-gray-50/70"
              >
                <td class="py-2.5 px-3.5">
                  <div class="font-semibold text-gray-900">
                    {{ privacyStore.maskPlayerName(entry.display_name || entry.username, entry.discord_id) }}
                  </div>
                  <div class="text-[11px] text-gray-400 font-mono">
                    {{ privacyStore.maskDiscordUsername(entry.username) }} · {{ privacyStore.maskDiscordId(entry.discord_id) }}
                  </div>
                  <PoolEvidenceBadges
                    :entry="entry"
                    :entries="activePoolDetail.entries"
                  />
                </td>
                <td class="py-2.5 px-3.5">
                  <FootprintIp
                    :ip="entry.join_ip"
                    :country="entry.join_country"
                  />
                  <Badge
                    v-if="entry.same_ip_in_pool > 0"
                    size="sm"
                    variant="gray"
                  >
                    同池同 IP 另有 {{ entry.same_ip_in_pool }} 人
                  </Badge>
                </td>
                <td class="py-2.5 px-3.5 font-mono text-gray-500">
                  {{ formatBeijingTime(entry.joined_at, { withSeconds: true }) }}
                </td>
                <td class="py-2.5 px-3.5">
                  <Badge
                    size="sm"
                    :variant="entry.status === 'won' ? 'green' : entry.status === 'registered' ? 'blue' : 'gray'"
                  >
                    {{ entry.status === 'won' ? '已中签' : entry.status === 'registered' ? '已报名' : '未中签' }}
                  </Badge>
                </td>
                <td class="py-2.5 px-3.5 font-mono">
                  <span v-if="entry.issued_key">
                    {{ privacyStore.maskKey(entry.issued_key) }}
                  </span>
                  <span
                    v-else
                    class="text-gray-300"
                  >-</span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </Modal>

    <!-- Automatic Issuance Method Budgets Modal -->
    <MethodBudgetsModal v-model="budgetsModalOpen" />

    <!-- Per-Account Quota Calibration Modal -->
    <CalibrateQuotaModal
      v-model="calibrateModalOpen"
      :account="calibratingAccount"
      :model="calibratingModel"
      :model-display-name="calibratingModelName"
    />
  </div>
</template>
