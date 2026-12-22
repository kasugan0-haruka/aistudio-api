<script setup lang="ts">
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue'
import { distributionApi } from '@/api/distribution.ts'
import type {
  AvailableModelsCatalog,
  LotteryPool,
  LotteryPoolDetail,
  LotteryPoolMode,
  LotteryPoolStatus,
  SaveLotteryPoolPayload,
  UnifiedToken,
} from '@/types/distribution.ts'
import {
  beijingDatetimeLocalToIso,
  buildBeijingQuickPreset,
  formatBeijingTime,
  formatRemainingCountdown,
  unixToBeijingDatetimeLocal,
} from '@/utils/beijingTime.ts'
import { useToastStore } from '@/stores/toast.ts'
import { usePrivacyStore } from '@/stores/privacy.ts'
import { useConfirm } from '@/composables/useConfirm.ts'
import { useClipboard } from '@/composables/useClipboard.ts'
import { usePolling } from '@/composables/usePolling.ts'
import Button from '@/components/ui/Button.vue'
import Badge from '@/components/ui/Badge.vue'
import PoolEvidenceBadges from '@/components/players/PoolEvidenceBadges.vue'
import FootprintIp from '@/components/players/FootprintIp.vue'
import Modal from '@/components/ui/Modal.vue'
import StatCard from '@/components/ui/StatCard.vue'
import ModelSelectorField from '@/components/distribution/ModelSelectorField.vue'
import ModelQuotaBucketsField from '@/components/distribution/ModelQuotaBucketsField.vue'
import {
  Ban,
  CalendarClock,
  Check,
  Copy,
  Edit3,
  ExternalLink,
  Gift,
  KeyRound,
  Play,
  Plus,
  Sparkles,
  Trash2,
  Users,
} from 'lucide-vue-next'

const toast = useToastStore()
const privacyStore = usePrivacyStore()
const { confirm } = useConfirm()
const { copy, copied } = useClipboard()

const pools = ref<LotteryPool[]>([])
const tokens = ref<UnifiedToken[]>([])
const catalog = ref<AvailableModelsCatalog | null>(null)
const loading = ref(false)
const catalogLoading = ref(false)
const saving = ref(false)
const actionBusyId = ref<string | null>(null)

const nowSec = ref(Date.now() / 1000)
let clockTimer: number | undefined

// Create / Edit Modal state
const formModalOpen = ref(false)
const editingPoolId = ref<string | null>(null)

const editingPool = computed(() =>
  editingPoolId.value ? pools.value.find((p) => p.id === editingPoolId.value) || null : null
)

const isModeLocked = computed(() =>
  Boolean(
    editingPool.value &&
      ((editingPool.value.signup_count || 0) > 0 || (editingPool.value.won_count || 0) > 0)
  )
)

const form = reactive({
  title: '',
  description: '',
  mode: 'scheduled' as LotteryPoolMode,
  drawAtLocal: '',
  signupStartLocal: '',
  winnerCount: 10,
  winProbabilityText: '',
  allowedModels: ['*'] as string[],
  rewardTotalRequests: 0,
  rewardModelQuotas: {} as Record<string, number>,
  rewardKeyTtlHours: 24,
  rewardRpm: 2,
  rewardMaxConcurrency: 2,
  allowedRoleIdsText: '',
})

// Participants / Winners Modal state
const detailModalOpen = ref(false)
const detailLoading = ref(false)
const activeDetail = ref<LotteryPoolDetail | null>(null)

async function fetchData() {
  loading.value = true
  try {
    const [poolItems, tokenItems] = await Promise.all([
      distributionApi.listPools(),
      distributionApi.listTokens(),
    ])
    pools.value = poolItems
    tokens.value = tokenItems
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : '加载抽奖池列表失败'
    toast.error(msg)
  } finally {
    loading.value = false
  }
}

async function ensureCatalogLoaded() {
  if (catalog.value || catalogLoading.value) return
  catalogLoading.value = true
  try {
    catalog.value = await distributionApi.getAvailableModels()
  } catch {
    // 目录加载失败时仍可通过通配符填写
  } finally {
    catalogLoading.value = false
  }
}

usePolling(() => fetchData(), 10000)

function onGlobalRefresh() {
  void fetchData()
}

onMounted(() => {
  clockTimer = window.setInterval(() => {
    nowSec.value = Date.now() / 1000
  }, 1000)
  window.addEventListener('asp:global-refresh', onGlobalRefresh)
})

onUnmounted(() => {
  if (clockTimer) clearInterval(clockTimer)
  window.removeEventListener('asp:global-refresh', onGlobalRefresh)
})

// Summary metrics
const activePoolsCount = computed(
  () => pools.value.filter((p) => p.status === 'open' || p.status === 'upcoming').length
)

const pendingSignupsCount = computed(() =>
  pools.value
    .filter((p) => p.status === 'open' || p.status === 'upcoming')
    .reduce((acc, p) => acc + (p.signup_count || 0), 0)
)

const activeRewardGrantsCount = computed(() =>
  tokens.value.reduce(
    (acc, t) =>
      acc + (t.active_grants ? t.active_grants.filter((g) => !g.is_exhausted).length : 0),
    0
  )
)

function statusMeta(status: LotteryPoolStatus): {
  label: string
  variant: 'green' | 'blue' | 'gray' | 'red' | 'amber'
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

function applyPresetTime(preset: 'plus30m' | 'plus1h' | 'tonight20' | 'tomorrow12') {
  form.drawAtLocal = buildBeijingQuickPreset(preset)
}

function openCreateModal() {
  editingPoolId.value = null
  form.title = ''
  form.description = ''
  form.mode = 'scheduled'
  form.drawAtLocal = ''
  form.signupStartLocal = ''
  form.winnerCount = 10
  form.winProbabilityText = ''
  form.allowedModels = ['*']
  form.rewardTotalRequests = 0
  form.rewardModelQuotas = {}
  form.rewardKeyTtlHours = 24
  form.rewardRpm = 2
  form.rewardMaxConcurrency = 2
  form.allowedRoleIdsText = ''
  formModalOpen.value = true
  void ensureCatalogLoaded()
}

function openEditModal(pool: LotteryPool) {
  editingPoolId.value = pool.id
  form.title = pool.title
  form.description = pool.description || ''
  form.mode = pool.mode
  form.drawAtLocal = unixToBeijingDatetimeLocal(pool.draw_at)
  form.signupStartLocal = unixToBeijingDatetimeLocal(pool.signup_start_at)
  form.winnerCount = pool.winner_count
  form.winProbabilityText =
    pool.win_probability !== null && pool.win_probability !== undefined
      ? String(pool.win_probability)
      : ''
  form.allowedModels = pool.allowed_models?.length ? [...pool.allowed_models] : ['*']
  form.rewardTotalRequests = pool.reward_total_requests || 0
  form.rewardModelQuotas = { ...(pool.reward_model_quotas || {}) }
  form.rewardKeyTtlHours = pool.reward_key_ttl_hours ?? 24
  form.rewardRpm = pool.reward_rpm ?? 2
  form.rewardMaxConcurrency = pool.reward_max_concurrency ?? 2
  form.allowedRoleIdsText = (pool.allowed_role_ids || []).join(', ')
  formModalOpen.value = true
  void ensureCatalogLoaded()
}

async function handleSavePool() {
  const cleanTitle = form.title.trim()
  if (!cleanTitle) {
    toast.error('请填写奖池标题')
    return
  }
  const drawAtIso = beijingDatetimeLocalToIso(form.drawAtLocal)
  if (!drawAtIso) {
    toast.error('请指定开奖时间（北京时间 UTC+8）')
    return
  }
  const signupStartIso = beijingDatetimeLocalToIso(form.signupStartLocal)
  if (!form.allowedModels.length) {
    toast.error('请至少配置 1 项开放模型规则')
    return
  }
  if (!Number.isFinite(form.winnerCount) || form.winnerCount < 1) {
    toast.error('中奖份数必须为大于等于 1 的整数')
    return
  }
  if (!Number.isFinite(form.rewardKeyTtlHours) || form.rewardKeyTtlHours < 0) {
    toast.error('奖励有效时长不能为负数（填 0 表示永久有效）')
    return
  }

  let winProb: number | null = null
  if (form.mode === 'instant' && form.winProbabilityText.trim() !== '') {
    const parsed = Number(form.winProbabilityText.trim())
    if (!Number.isFinite(parsed) || parsed <= 0 || parsed > 1) {
      toast.error('单次中签概率必须满足 0 < p <= 1（例如 0.5 表示 50%）')
      return
    }
    winProb = parsed
  }

  const roleIds = form.allowedRoleIdsText
    .split(',')
    .map((s) => s.trim())
    .filter(Boolean)

  const payload: SaveLotteryPoolPayload = {
    title: cleanTitle,
    description: form.description.trim(),
    mode: form.mode,
    signup_start_at: signupStartIso,
    draw_at: drawAtIso,
    winner_count: Math.floor(form.winnerCount),
    win_probability: form.mode === 'instant' ? winProb : null,
    allowed_role_ids: roleIds,
    allowed_models: form.allowedModels,
    reward_total_requests: Math.max(0, Math.floor(Number(form.rewardTotalRequests) || 0)),
    reward_model_quotas: form.rewardModelQuotas,
    reward_key_ttl_hours: Number(form.rewardKeyTtlHours),
    reward_rpm: Math.max(0, Math.floor(Number(form.rewardRpm) || 0)),
    reward_max_concurrency: Math.max(0, Math.floor(Number(form.rewardMaxConcurrency) || 0)),
  }

  saving.value = true
  try {
    if (editingPoolId.value) {
      await distributionApi.updatePool(editingPoolId.value, payload)
      toast.success('抽奖池配置已更新')
    } else {
      await distributionApi.createPool(payload)
      toast.success('新抽奖池已发布')
    }
    formModalOpen.value = false
    await fetchData()
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '保存抽奖池失败')
  } finally {
    saving.value = false
  }
}

async function openParticipantsModal(pool: LotteryPool) {
  detailModalOpen.value = true
  detailLoading.value = true
  activeDetail.value = null
  try {
    activeDetail.value = await distributionApi.getPoolDetail(pool.id)
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '加载报名与中签名单失败')
    detailModalOpen.value = false
  } finally {
    detailLoading.value = false
  }
}

async function handleDrawNow(pool: LotteryPool) {
  const ok = await confirm({
    title: '立即手动开奖',
    message:
      pool.mode === 'scheduled'
        ? `确定立即为「${pool.title}」执行随机开奖并签发中签密钥吗？（当前已报名 ${pool.signup_count} 人，至多抽取 ${pool.winner_count} 份）`
        : `确定立即结束即抽即开奖池「${pool.title}」吗？`,
    confirmText: '立即开奖',
    variant: 'primary',
  })
  if (!ok) return

  actionBusyId.value = pool.id
  try {
    const res = await distributionApi.drawPoolNow(pool.id)
    toast.success(`「${pool.title}」已完成开奖，共中签 ${res.won_count} 人`)
    await fetchData()
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '手动开奖失败')
  } finally {
    actionBusyId.value = null
  }
}

async function handleCancelPool(pool: LotteryPool) {
  const ok = await confirm({
    title: '取消抽奖池',
    message: `确定取消奖池「${pool.title}」吗？取消后将不再出现在玩家领卡页且不会自动开奖。`,
    confirmText: '确认取消',
    variant: 'danger',
  })
  if (!ok) return

  actionBusyId.value = pool.id
  try {
    await distributionApi.cancelPool(pool.id)
    toast.success(`已取消奖池「${pool.title}」`)
    await fetchData()
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '取消奖池失败')
  } finally {
    actionBusyId.value = null
  }
}

async function handleDeletePool(pool: LotteryPool) {
  const ok = await confirm({
    title: '删除抽奖池记录',
    message: `确定永久删除奖池「${pool.title}」及其报名流水记录吗？（已签发生效的中签密钥可在「分发与权限」中独立管理）`,
    confirmText: '永久删除',
    variant: 'danger',
  })
  if (!ok) return

  actionBusyId.value = pool.id
  try {
    await distributionApi.deletePool(pool.id)
    toast.success('奖池记录已删除')
    await fetchData()
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '删除奖池失败')
  } finally {
    actionBusyId.value = null
  }
}
</script>

<template>
  <div class="space-y-6">
    <!-- Header Bar -->
    <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
      <div>
        <h2 class="text-xl font-bold text-gray-900 tracking-tight">
          定时抽奖池
        </h2>
        <p class="text-xs text-gray-500 mt-1">
          按需创建自定义定时报名开奖或名额即抽即开活动，系统绝不自动创建默认 16:00 抽奖任务。
        </p>
      </div>

      <div class="flex items-center gap-2.5 flex-wrap">
        <a
          href="/claim"
          target="_blank"
          rel="noopener"
          class="inline-flex items-center justify-center gap-2 px-4 py-2 text-sm font-medium rounded-xl bg-white hover:bg-gray-50 text-gray-700 border border-gray-200 shadow-xs transition-all"
        >
          <ExternalLink class="w-4 h-4 text-brand-600" />
          <span>预览玩家领卡页 (/claim)</span>
        </a>

        <Button
          variant="primary"
          size="md"
          @click="openCreateModal"
        >
          <Plus class="w-4 h-4" />
          <span>新建抽奖池</span>
        </Button>
      </div>
    </div>

    <!-- Summary Cards -->
    <div class="grid grid-cols-1 sm:grid-cols-3 gap-4">
      <StatCard
        label="进行中奖池"
        :value="activePoolsCount"
        :sub-value="`共 ${pools.length} 个历史/当前池`"
        color="green"
      >
        <template #icon>
          <Gift class="w-4 h-4 text-emerald-600" />
        </template>
      </StatCard>

      <StatCard
        label="待开奖总报名人次"
        :value="pendingSignupsCount"
        sub-value="开放中与待开放合计"
        color="blue"
      >
        <template #icon>
          <Users class="w-4 h-4 text-blue-600" />
        </template>
      </StatCard>

      <StatCard
        label="生效中活动奖励数"
        :value="activeRewardGrantsCount"
        sub-value="未过期且未耗尽的活动奖励授权"
        color="amber"
      >
        <template #icon>
          <KeyRound class="w-4 h-4 text-amber-600" />
        </template>
      </StatCard>
    </div>

    <!-- Empty State -->
    <div
      v-if="!loading && pools.length === 0"
      class="bg-white border border-gray-200/80 rounded-2xl p-10 text-center shadow-xs space-y-4"
    >
      <div class="w-12 h-12 rounded-2xl bg-emerald-50 border border-emerald-200/70 text-emerald-600 flex items-center justify-center mx-auto">
        <CalendarClock class="w-6 h-6" />
      </div>
      <div class="max-w-lg mx-auto space-y-1.5">
        <h3 class="text-base font-bold text-gray-900">
          当前暂无自动或定时开奖任务
        </h3>
        <p class="text-sm text-gray-500 leading-relaxed">
          当前暂无自动或定时开奖任务，点击右上角「新建抽奖池」按需设置开奖标题、奖励模型/额度与指定开奖时间。
        </p>
      </div>
      <div>
        <Button
          variant="primary"
          size="md"
          @click="openCreateModal"
        >
          <Plus class="w-4 h-4" />
          <span>新建第一个抽奖池</span>
        </Button>
      </div>
    </div>

    <!-- Pool Cards List -->
    <div
      v-else
      class="space-y-4"
    >
      <div
        v-for="pool in pools"
        :key="pool.id"
        class="bg-white border border-gray-200/80 rounded-2xl p-5 shadow-xs hover:border-gray-300/90 transition-all space-y-4"
      >
        <div class="flex flex-col lg:flex-row lg:items-start justify-between gap-4">
          <!-- Left Info -->
          <div class="space-y-2 min-w-0 flex-1">
            <div class="flex items-center gap-2.5 flex-wrap">
              <Badge :variant="statusMeta(pool.status).variant">
                {{ statusMeta(pool.status).label }}
              </Badge>
              <Badge
                :variant="pool.mode === 'scheduled' ? 'blue' : 'amber'"
                size="sm"
              >
                {{ pool.mode === 'scheduled' ? '定时报名开奖' : '名额即抽即开' }}
              </Badge>
              <h3 class="text-base font-bold text-gray-900 truncate">
                {{ pool.title }}
              </h3>
              <span class="text-[11px] font-mono text-gray-400">{{ pool.id }}</span>
            </div>

            <p
              v-if="pool.description"
              class="text-xs text-gray-600 leading-relaxed"
            >
              {{ pool.description }}
            </p>

            <!-- Schedule & Stats Bar -->
            <div class="flex flex-wrap items-center gap-x-5 gap-y-1.5 text-xs text-gray-600 pt-0.5">
              <div class="flex items-center gap-1.5">
                <CalendarClock class="w-3.5 h-3.5 text-gray-400" />
                <span>
                  {{ pool.mode === 'scheduled' ? '开奖时间' : '截止时间' }}:
                  <strong class="font-mono text-gray-900">{{
                    formatBeijingTime(pool.draw_at, { withYear: true })
                  }}</strong>
                  <span class="text-gray-400">(UTC+8)</span>
                </span>
                <span
                  v-if="pool.status === 'open'"
                  class="px-2 py-0.5 rounded-md bg-emerald-50 text-emerald-700 font-mono font-semibold"
                >
                  倒计时 {{ formatRemainingCountdown(pool.draw_at, nowSec) }}
                </span>
                <span
                  v-else-if="pool.status === 'upcoming' && pool.signup_start_at"
                  class="px-2 py-0.5 rounded-md bg-blue-50 text-blue-700 font-mono font-semibold"
                >
                  距开放 {{ formatRemainingCountdown(pool.signup_start_at, nowSec) }}
                </span>
              </div>

              <div class="flex items-center gap-1.5">
                <Users class="w-3.5 h-3.5 text-gray-400" />
                <span v-if="pool.mode === 'scheduled'">
                  已报名 <strong class="text-gray-900 tabular-nums">{{ pool.signup_count }}</strong> 人 /
                  共 <strong class="text-gray-900 tabular-nums">{{ pool.winner_count }}</strong> 份
                  <template v-if="pool.status === 'drawn'">
                    （已中签 <strong class="text-emerald-600 tabular-nums">{{ pool.won_count }}</strong> 人）
                  </template>
                </span>
                <span v-else>
                  剩余 <strong class="text-brand-600 tabular-nums">{{ pool.remaining_slots }}</strong> /
                  共 <strong class="text-gray-900 tabular-nums">{{ pool.winner_count }}</strong> 份
                  （已抽中 {{ pool.won_count }} 人<template v-if="pool.win_probability">
                    · 概率 {{ Math.round(pool.win_probability * 100) }}%
                  </template>）
                </span>
              </div>
            </div>

            <!-- Allowed Models & Quota Pills -->
            <div class="flex flex-wrap items-center gap-1.5 pt-1">
              <span
                v-if="pool.allowed_models.includes('*')"
                class="inline-flex items-center gap-1 px-2 py-0.5 rounded-md text-[11px] font-medium bg-emerald-50 text-emerald-700 border border-emerald-200/70"
              >
                <Sparkles class="w-3 h-3" />
                全模型开放 (*)
              </span>
              <template v-else>
                <span
                  v-for="m in pool.allowed_models"
                  :key="m"
                  class="px-2 py-0.5 rounded-md text-[11px] font-mono border"
                  :class="
                    m.startsWith('ge/')
                      ? 'bg-blue-50 text-blue-700 border-blue-200/70'
                      : 'bg-emerald-50 text-emerald-700 border-emerald-200/70'
                  "
                >
                  {{ m }}
                </span>
              </template>

              <span class="px-2 py-0.5 rounded-md text-[11px] font-mono bg-gray-100 text-gray-700 border border-gray-200/70">
                总额: {{ pool.reward_total_requests > 0 ? `${pool.reward_total_requests}次` : '不限' }}
              </span>

              <span
                v-for="(lim, pat) in pool.reward_model_quotas"
                :key="pat"
                class="px-2 py-0.5 rounded-md text-[11px] font-mono bg-amber-50 text-amber-800 border border-amber-200/70"
              >
                {{ pat }}: {{ lim }}次
              </span>

              <span class="px-2 py-0.5 rounded-md text-[11px] font-mono bg-gray-100 text-gray-600">
                {{ pool.reward_key_ttl_hours > 0 ? `有效 ${pool.reward_key_ttl_hours}h` : '永久有效' }} · RPM
                {{ pool.reward_rpm || '不限' }} · 并发
                {{ pool.reward_max_concurrency || '不限' }}
              </span>

              <span
                v-if="pool.allowed_role_ids.length"
                class="px-2 py-0.5 rounded-md text-[11px] bg-purple-50 text-purple-700 border border-purple-200/70"
              >
                限定身份组: {{ pool.allowed_role_ids.join(', ') }}
              </span>
            </div>
          </div>

          <!-- Right Actions -->
          <div class="flex items-center gap-2 flex-wrap shrink-0">
            <Button
              variant="secondary"
              size="sm"
              @click="openParticipantsModal(pool)"
            >
              <Users class="w-3.5 h-3.5" />
              <span>查看报名与中签名单</span>
            </Button>

            <Button
              v-if="pool.status === 'open' || pool.status === 'upcoming'"
              variant="secondary"
              size="sm"
              :disabled="actionBusyId === pool.id"
              @click="openEditModal(pool)"
            >
              <Edit3 class="w-3.5 h-3.5" />
              <span>编辑</span>
            </Button>

            <Button
              v-if="pool.status === 'open' || pool.status === 'upcoming'"
              variant="primary"
              size="sm"
              :loading="actionBusyId === pool.id"
              @click="handleDrawNow(pool)"
            >
              <Play class="w-3.5 h-3.5" />
              <span>立即手动开奖</span>
            </Button>

            <Button
              v-if="pool.status === 'open' || pool.status === 'upcoming'"
              variant="outline"
              size="sm"
              :disabled="actionBusyId === pool.id"
              @click="handleCancelPool(pool)"
            >
              <Ban class="w-3.5 h-3.5 text-amber-600" />
              <span>取消</span>
            </Button>

            <Button
              variant="danger"
              size="sm"
              :disabled="actionBusyId === pool.id"
              @click="handleDeletePool(pool)"
            >
              <Trash2 class="w-3.5 h-3.5" />
              <span>删除</span>
            </Button>
          </div>
        </div>
      </div>
    </div>

    <!-- Create / Edit Lottery Pool Modal -->
    <Modal
      v-model="formModalOpen"
      :title="editingPoolId ? '编辑抽奖池' : '新建定时 / 即抽抽奖池'"
      max-width="2xl"
    >
      <form
        id="lottery-pool-form"
        class="space-y-4"
        @submit.prevent="handleSavePool"
      >
        <!-- Title & Description -->
        <div class="grid grid-cols-1 gap-3.5">
          <div>
            <label
              for="pool-title"
              class="block text-xs font-semibold text-gray-700 mb-1"
            >
              奖池标题 <span class="text-rose-500">*</span>
            </label>
            <input
              id="pool-title"
              v-model="form.title"
              type="text"
              required
              placeholder="例如：周末全模型福利抽奖 · 第一期"
              class="w-full px-3.5 py-2 text-sm bg-white border border-gray-200 rounded-xl focus:outline-none focus:ring-2 focus:ring-brand-500/30 focus:border-brand-500"
            >
          </div>

          <div>
            <label
              for="pool-desc"
              class="block text-xs font-semibold text-gray-700 mb-1"
            >
              活动说明（展示在玩家领卡页卡片与详情弹窗）
            </label>
            <textarea
              id="pool-desc"
              v-model="form.description"
              rows="2"
              placeholder="可选：说明本次奖池规则、推荐使用场景或注意事项…"
              class="w-full px-3.5 py-2 text-sm bg-white border border-gray-200 rounded-xl focus:outline-none focus:ring-2 focus:ring-brand-500/30 focus:border-brand-500"
            />
          </div>
        </div>

        <!-- Mode Selector -->
        <fieldset class="space-y-2">
          <legend class="text-xs font-semibold text-gray-700">
            开奖模式
          </legend>
          <div class="grid grid-cols-1 sm:grid-cols-2 gap-3">
            <label
              class="flex items-start gap-2.5 p-3 rounded-xl border transition-all"
              :class="[
                form.mode === 'scheduled'
                  ? 'bg-brand-50/70 border-brand-400 ring-1 ring-brand-300'
                  : 'bg-white border-gray-200',
                isModeLocked ? 'opacity-60 cursor-not-allowed' : 'cursor-pointer hover:bg-gray-50',
              ]"
            >
              <input
                v-model="form.mode"
                type="radio"
                name="pool-mode"
                value="scheduled"
                :disabled="isModeLocked"
                class="mt-0.5 accent-emerald-600"
              >
              <div class="text-xs">
                <div class="font-bold text-gray-900">
                  定时报名 · 到点自动开奖 (推荐)
                </div>
                <div class="text-gray-500 mt-0.5">
                  玩家先报名，到达指定开奖时间后自动从报名池随机抽取中签者并签发密钥。
                </div>
              </div>
            </label>

            <label
              class="flex items-start gap-2.5 p-3 rounded-xl border transition-all"
              :class="[
                form.mode === 'instant'
                  ? 'bg-brand-50/70 border-brand-400 ring-1 ring-brand-300'
                  : 'bg-white border-gray-200',
                isModeLocked ? 'opacity-60 cursor-not-allowed' : 'cursor-pointer hover:bg-gray-50',
              ]"
            >
              <input
                v-model="form.mode"
                type="radio"
                name="pool-mode"
                value="instant"
                :disabled="isModeLocked"
                class="mt-0.5 accent-emerald-600"
              >
              <div class="text-xs">
                <div class="font-bold text-gray-900">
                  名额池 · 即抽即开
                </div>
                <div class="text-gray-500 mt-0.5">
                  每个认证账号可抽一次，当场揭晓是否中签；未中签不消耗剩余名额。
                </div>
              </div>
            </label>
          </div>
          <p
            v-if="isModeLocked"
            class="text-[11px] text-amber-700 bg-amber-50/80 border border-amber-200/70 rounded-lg px-2.5 py-1.5"
          >
            已有用户参与的奖池不能切换开奖模式，如需更换模式请新建奖池。
          </p>
        </fieldset>

        <!-- Draw Time & Signup Time (Beijing UTC+8) -->
        <div class="grid grid-cols-1 sm:grid-cols-2 gap-4 p-3.5 rounded-xl bg-gray-50/80 border border-gray-200/80">
          <div class="space-y-1.5">
            <label
              for="pool-draw-at"
              class="block text-xs font-semibold text-gray-700"
            >
              {{ form.mode === 'scheduled' ? '指定开奖时间' : '奖池截止时间' }}
              <span class="text-brand-700 font-mono">(北京时间 UTC+8)</span>
              <span class="text-rose-500">*</span>
            </label>
            <input
              id="pool-draw-at"
              v-model="form.drawAtLocal"
              type="datetime-local"
              required
              class="w-full px-3 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl focus:outline-none focus:ring-2 focus:ring-brand-500/30 focus:border-brand-500"
            >
            <div class="flex flex-wrap gap-1.5 pt-1">
              <button
                type="button"
                class="px-2 py-0.5 text-[11px] font-medium bg-white border border-gray-200 hover:border-brand-400 text-gray-700 rounded-lg cursor-pointer"
                @click="applyPresetTime('plus30m')"
              >
                +30分钟
              </button>
              <button
                type="button"
                class="px-2 py-0.5 text-[11px] font-medium bg-white border border-gray-200 hover:border-brand-400 text-gray-700 rounded-lg cursor-pointer"
                @click="applyPresetTime('plus1h')"
              >
                +1小时
              </button>
              <button
                type="button"
                class="px-2 py-0.5 text-[11px] font-medium bg-white border border-gray-200 hover:border-brand-400 text-gray-700 rounded-lg cursor-pointer"
                @click="applyPresetTime('tonight20')"
              >
                今晚 20:00
              </button>
              <button
                type="button"
                class="px-2 py-0.5 text-[11px] font-medium bg-white border border-gray-200 hover:border-brand-400 text-gray-700 rounded-lg cursor-pointer"
                @click="applyPresetTime('tomorrow12')"
              >
                明天 12:00
              </button>
            </div>
          </div>

          <div class="space-y-1.5">
            <div class="flex items-center justify-between">
              <label
                for="pool-signup-start"
                class="block text-xs font-semibold text-gray-700"
              >
                报名开启时间 <span class="text-gray-400 font-normal">(可选 · UTC+8)</span>
              </label>
              <button
                v-if="form.signupStartLocal"
                type="button"
                class="text-[11px] text-gray-400 hover:text-gray-600 cursor-pointer"
                @click="form.signupStartLocal = ''"
              >
                清空
              </button>
            </div>
            <input
              id="pool-signup-start"
              v-model="form.signupStartLocal"
              type="datetime-local"
              class="w-full px-3 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl focus:outline-none focus:ring-2 focus:ring-brand-500/30 focus:border-brand-500"
            >
            <p class="text-[11px] text-gray-400">
              留空表示发布后立即开放报名/抽取；填写未来时间则先显示「待开放」倒计时。
            </p>
          </div>
        </div>

        <!-- Winner Count & Probability -->
        <div class="grid grid-cols-1 sm:grid-cols-2 gap-4">
          <div>
            <label
              for="pool-winner-count"
              class="block text-xs font-semibold text-gray-700 mb-1"
            >
              中奖份数 <span class="text-rose-500">*</span>
            </label>
            <input
              id="pool-winner-count"
              v-model.number="form.winnerCount"
              type="number"
              min="1"
              step="1"
              required
              class="w-full px-3.5 py-2 text-sm font-mono bg-white border border-gray-200 rounded-xl focus:outline-none focus:ring-2 focus:ring-brand-500/30 focus:border-brand-500 tabular-nums"
            >
          </div>

          <div v-if="form.mode === 'instant'">
            <label
              for="pool-win-prob"
              class="block text-xs font-semibold text-gray-700 mb-1"
            >
              单次中签概率 (0 ~ 1，留空为 1.0 先到先得)
            </label>
            <input
              id="pool-win-prob"
              v-model="form.winProbabilityText"
              type="text"
              inputmode="decimal"
              placeholder="例如 0.5 表示 50% 概率中签"
              class="w-full px-3.5 py-2 text-sm font-mono bg-white border border-gray-200 rounded-xl focus:outline-none focus:ring-2 focus:ring-brand-500/30 focus:border-brand-500"
            >
          </div>
        </div>

        <!-- Allowed Models -->
        <div class="space-y-1.5">
          <div class="text-xs font-semibold text-gray-700">
            奖池开放模型
          </div>
          <ModelSelectorField
            v-model="form.allowedModels"
            :catalog="catalog"
            :loading="catalogLoading"
          />
        </div>

        <!-- Per-Winner Quota & Rate Limit -->
        <div class="p-4 rounded-xl bg-gray-50/70 border border-gray-200/80 space-y-4">
          <div class="space-y-0.5">
            <div class="text-xs font-bold text-gray-800">
              每份中签活动奖励额度与限流策略
            </div>
            <p class="text-[11px] text-gray-500">
              奖励直接充入中签玩家的固定专属密钥；奖励有效时长 (小时，填 0 为永久额度；到期仅回收本轮剩余额度，不作废玩家固定密钥)。
            </p>
          </div>

          <div class="grid grid-cols-2 sm:grid-cols-4 gap-3">
            <div>
              <label
                for="pool-total-req"
                class="block text-[11px] font-semibold text-gray-600 mb-1"
              >
                总请求上限 (0=不限)
              </label>
              <input
                id="pool-total-req"
                v-model.number="form.rewardTotalRequests"
                type="number"
                min="0"
                step="1"
                class="w-full px-3 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl focus:outline-none focus:ring-2 focus:ring-brand-500/30 focus:border-brand-500"
              >
            </div>

            <div>
              <label
                for="pool-ttl"
                class="block text-[11px] font-semibold text-gray-600 mb-1"
              >
                奖励有效时长 (小时，0=永久)
              </label>
              <input
                id="pool-ttl"
                v-model.number="form.rewardKeyTtlHours"
                type="number"
                min="0"
                step="any"
                required
                class="w-full px-3 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl focus:outline-none focus:ring-2 focus:ring-brand-500/30 focus:border-brand-500"
              >
            </div>

            <div>
              <label
                for="pool-rpm"
                class="block text-[11px] font-semibold text-gray-600 mb-1"
              >
                每分钟限流 (RPM)
              </label>
              <input
                id="pool-rpm"
                v-model.number="form.rewardRpm"
                type="number"
                min="0"
                step="1"
                class="w-full px-3 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl focus:outline-none focus:ring-2 focus:ring-brand-500/30 focus:border-brand-500"
              >
            </div>

            <div>
              <label
                for="pool-conc"
                class="block text-[11px] font-semibold text-gray-600 mb-1"
              >
                最大并发数
              </label>
              <input
                id="pool-conc"
                v-model.number="form.rewardMaxConcurrency"
                type="number"
                min="0"
                step="1"
                class="w-full px-3 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl focus:outline-none focus:ring-2 focus:ring-brand-500/30 focus:border-brand-500"
              >
            </div>
          </div>

          <div class="space-y-1.5">
            <div class="text-[11px] font-semibold text-gray-600">
              按模型分桶额度（例如限制高成本模型次数，普通模型走总额或兜底）
            </div>
            <ModelQuotaBucketsField v-model="form.rewardModelQuotas" />
          </div>
        </div>

        <!-- Allowed Discord Roles -->
        <div>
          <label
            for="pool-roles"
            class="block text-xs font-semibold text-gray-700 mb-1"
          >
            参与身份组限制 (Discord Role ID，留空则所有已验证社区成员均可参与)
          </label>
          <input
            id="pool-roles"
            v-model="form.allowedRoleIdsText"
            type="text"
            autocorrect="off"
            autocapitalize="none"
            spellcheck="false"
            placeholder="多个 Role ID 用英文逗号分隔，留空默认使用全局已验证身份组"
            class="w-full px-3.5 py-2 text-xs font-mono bg-white border border-gray-200 rounded-xl focus:outline-none focus:ring-2 focus:ring-brand-500/30 focus:border-brand-500"
          >
        </div>
      </form>

      <template #footer>
        <Button
          variant="secondary"
          @click="formModalOpen = false"
        >
          取消
        </Button>
        <Button
          variant="primary"
          type="submit"
          form="lottery-pool-form"
          :loading="saving"
        >
          {{ editingPoolId ? '保存修改' : '发布抽奖池' }}
        </Button>
      </template>
    </Modal>

    <!-- Participants & Winners Detail Modal -->
    <Modal
      v-model="detailModalOpen"
      :title="activeDetail ? `报名与中签名单 · ${activeDetail.title}` : '报名与中签名单'"
      max-width="2xl"
    >
      <div
        v-if="detailLoading"
        class="py-10 text-center text-sm text-gray-400"
      >
        正在加载参与记录…
      </div>
      <div
        v-else-if="activeDetail"
        class="space-y-4"
      >
        <div class="flex flex-wrap items-center justify-between gap-2 px-3.5 py-2.5 bg-gray-50 rounded-xl text-xs text-gray-600">
          <span>
            总参与: <strong class="text-gray-900">{{ activeDetail.entries.length }}</strong> 人 ·
            已中签: <strong class="text-emerald-600">{{ activeDetail.won_count }}</strong> /
            {{ activeDetail.winner_count }} 份
          </span>
          <span v-if="activeDetail.drawn_at">
            开奖时间: {{ formatBeijingTime(activeDetail.drawn_at, { withYear: true, withSeconds: true }) }} (UTC+8)
          </span>
        </div>

        <div
          v-if="activeDetail.entries.length === 0"
          class="py-8 text-center text-xs text-gray-400 border border-dashed border-gray-200 rounded-xl"
        >
          当前暂无玩家报名记录
        </div>

        <div
          v-else
          class="overflow-x-auto border border-gray-100 rounded-xl"
        >
          <table class="w-full text-left border-collapse text-xs">
            <thead>
              <tr class="bg-gray-50 text-gray-500 font-semibold border-b border-gray-100">
                <th class="py-2.5 px-3.5">
                  Discord 成员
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
                  签发密钥 (脱敏)
                </th>
              </tr>
            </thead>
            <tbody class="divide-y divide-gray-100">
              <tr
                v-for="entry in activeDetail.entries"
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
                    :entries="activeDetail.entries"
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
                    :variant="
                      entry.status === 'won'
                        ? 'green'
                        : entry.status === 'registered'
                          ? 'blue'
                          : 'gray'
                    "
                  >
                    {{
                      entry.status === 'won'
                        ? '已中签'
                        : entry.status === 'registered'
                          ? '已报名'
                          : '未中签'
                    }}
                  </Badge>
                </td>
                <td class="py-2.5 px-3.5 font-mono">
                  <div
                    v-if="entry.issued_key"
                    class="inline-flex items-center gap-1.5"
                  >
                    <span class="px-2 py-0.5 bg-gray-50 border border-gray-200 rounded text-gray-700">
                      {{ privacyStore.maskKey(entry.issued_key) }}
                    </span>
                    <button
                      v-if="!privacyStore.screenshotMode"
                      type="button"
                      class="p-1 text-gray-400 hover:text-brand-600 rounded hover:bg-brand-50 cursor-pointer"
                      title="复制完整签发密钥"
                      @click="copy(entry.issued_key, `entry:${entry.discord_id}`, '已复制中签密钥')"
                    >
                      <Check
                        v-if="copied === `entry:${entry.discord_id}`"
                        class="w-3.5 h-3.5 text-emerald-500"
                      />
                      <Copy
                        v-else
                        class="w-3.5 h-3.5"
                      />
                    </button>
                  </div>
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

      <template #footer>
        <Button
          variant="secondary"
          @click="detailModalOpen = false"
        >
          关闭
        </Button>
      </template>
    </Modal>
  </div>
</template>
