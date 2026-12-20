<script setup lang="ts">
import { computed, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { distributionApi } from '@/api/distribution.ts'
import type {
  FailureSlotDetail,
  PlayerDetailResponse,
  PlayerRpSampleDetail,
  PlayerSimulateResponse,
  TokenGrant,
} from '@/types/distribution.ts'
import { useCapacityStore } from '@/stores/capacity.ts'
import { usePrivacyStore } from '@/stores/privacy.ts'
import { useToastStore } from '@/stores/toast.ts'
import { useConfirm } from '@/composables/useConfirm.ts'
import { useClipboard } from '@/composables/useClipboard.ts'
import { formatBeijingTime, getHoursUntilBeijing16 } from '@/utils/beijingTime.ts'
import { shortModelTag } from '@/utils/modelNames.ts'
import Button from '@/components/ui/Button.vue'
import Badge from '@/components/ui/Badge.vue'
import FootprintIp from './FootprintIp.vue'
import {
  AlertTriangle,
  Ban,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Copy,
  FileCode2,
  Gift,
  Layers,
  Loader2,
  Lock,
  Play,
  RotateCcw,
  Search,
  Undo2,
  X,
} from 'lucide-vue-next'

const props = withDefaults(
  defineProps<{
    modelValue: boolean
    playerId: string | null
    autoOpenGrant?: boolean
  }>(),
  {
    autoOpenGrant: false,
  }
)

const emit = defineEmits<{
  'update:modelValue': [val: boolean]
  updated: []
}>()

const capacityStore = useCapacityStore()
const privacyStore = usePrivacyStore()
const toast = useToastStore()
const { confirm } = useConfirm()
const { copy, copied } = useClipboard()

const loading = ref(false)
const detail = ref<PlayerDetailResponse | null>(null)
const footprints = computed(() => {
  const data = detail.value
  if (!data) return []
  return [
    { title: 'IP 足迹', count: `${data.player.distinct_ip_count} 个有效 IP`, records: data.ip_records },
    { title: '设备与客户端线索', count: `${data.player.device_count} 个信标`, records: data.device_records },
  ]
})
const actionBusy = ref(false)
const revokingGrantId = ref<string | null>(null)

// 可见模型折叠开关
const modelsExpanded = ref(false)

// 快捷赠额内联面板
const quickGrantOpen = ref(false)
const granting = ref(false)
const grantForm = reactive({
  title: '管理员快捷赠额',
  model: 'gemini-4-carbon',
  quotaRequests: 15,
  ttlHours: 24,
})

// 模拟调用排障器
const simModel = ref('gemini-4-carbon-抗截断:xhigh')
const simulating = ref(false)
const simResult = ref<PlayerSimulateResponse | null>(null)

const simPresets = [
  'gemini-4-carbon-抗截断:xhigh',
  'gemini-4-neon-流式:high',
  'gemini-4-hydrogen',
  'gemini-3.1-pro-preview',
  'ge/gemini-2.5-pro',
]

// 失败槽展开缓存
const expandedSlotId = ref<string | null>(null)
const slotLoadingId = ref<string | null>(null)
const slotDetailMap = ref<Record<string, FailureSlotDetail>>({})

// RP 请求原文展开与缓存（开启截图模式时强制锁死并清空展开态）
const expandedSampleId = ref<string | null>(null)
const sampleLoadingId = ref<string | null>(null)
const sampleDetailMap = ref<Record<string, PlayerRpSampleDetail>>({})

watch(
  () => privacyStore.screenshotMode,
  (masked) => {
    if (masked) {
      expandedSampleId.value = null
      sampleDetailMap.value = {}
    }
  }
)

const quickModelChoices = computed(() => {
  const fromCap = (capacityStore.snapshot?.models || []).map((m) => m.model)
  if (fromCap.length > 0) return fromCap
  return [
    'gemini-4-carbon',
    'gemini-4-neon',
    'gemini-4-hydrogen',
    'gemini-helium',
    'gemini-3.1-pro-preview',
    'ge/*',
  ]
})

async function loadPlayerDetail() {
  if (!props.playerId) return
  loading.value = true
  simResult.value = null
  expandedSlotId.value = null
  expandedSampleId.value = null
  try {
    const target = props.playerId
    const data = await distributionApi.getPlayerDetail(target)
    if (props.playerId !== target || !props.modelValue) return
    detail.value = data
    if (detail.value.visible_models?.length && !simModel.value) {
      simModel.value = detail.value.visible_models[0]
    }
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '加载玩家透视详情失败')
  } finally {
    loading.value = false
  }
}

watch(
  () => [props.modelValue, props.playerId] as const,
  ([open, pid]) => {
    if (open && pid) {
      detail.value = null
      sampleDetailMap.value = {}
      quickGrantOpen.value = Boolean(props.autoOpenGrant)
      document.body.style.overflow = 'hidden'
      void loadPlayerDetail()
    } else if (!open) {
      document.body.style.overflow = ''
    }
  },
  { immediate: true }
)

function closeDrawer() {
  emit('update:modelValue', false)
}

function handleKeydown(e: KeyboardEvent) {
  if (e.key === 'Escape' && props.modelValue) {
    closeDrawer()
  }
}

onMounted(() => {
  window.addEventListener('keydown', handleKeydown)
})

onUnmounted(() => {
  window.removeEventListener('keydown', handleKeydown)
  document.body.style.overflow = ''
})

function playerMaskedKey(): string {
  const p = detail.value?.player
  if (!p) return '-'
  return privacyStore.maskKey(p.key_Mask || p.key_mask || p.masked_key || p.token_key, p.key_suffix)
}

function setQuickGrantTtl16(kind: 'next16' | 'tomorrow16') {
  grantForm.ttlHours = getHoursUntilBeijing16(kind)
}

async function handleQuickGrant() {
  const p = detail.value?.player
  if (!p) return
  const qty = Math.floor(Number(grantForm.quotaRequests) || 0)
  if (qty < 1) {
    toast.error('赠额次数必须为大于等于 1 的正整数（禁止 0 值无限包）')
    return
  }
  if (!grantForm.model.trim()) {
    toast.error('请选择或填写赠额模型')
    return
  }
  granting.value = true
  try {
    const res = await distributionApi.issueDirect({
      source_type: 'direct',
      title: grantForm.title.trim() || '管理员快捷赠额',
      target_mode: 'players',
      player_identifiers: [p.player_id],
      allowed_models: [grantForm.model.trim()],
      quota_requests: qty,
      ttl_hours: Math.max(0.5, Number(grantForm.ttlHours) || 24),
      idempotency_key: `drawer-${p.player_id}-${Date.now()}`,
    })
    toast.success(`已向玩家发放 ${res.total_quota_issued} 次额度`)
    quickGrantOpen.value = false
    await Promise.all([loadPlayerDetail(), capacityStore.fetchCapacity()])
    emit('updated')
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '快捷赠额失败')
  } finally {
    granting.value = false
  }
}

async function handleRotateKey() {
  const p = detail.value?.player
  if (!p || !p.token_key) return
  const display = privacyStore.maskPlayerName(p.display_name, p.discord_id)
  const ok = await confirm({
    title: '旋转换 Key（保留全部额度）',
    message: `确定为「${display}」重新签发新 sk-kasu-* 密钥吗？旧密钥将立刻作废，账号、用量与生效中的额度包将保留。`,
    confirmText: '确认换新 Key',
    variant: 'primary',
  })
  if (!ok) return

  actionBusy.value = true
  try {
    await distributionApi.rotateAccount(p.player_id)
    toast.success('已成功旋转换发新密钥，原有全部额度包均已保留')
    await loadPlayerDetail()
    emit('updated')
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '旋转换 Key 失败')
  } finally {
    actionBusy.value = false
  }
}

async function handleToggleBan() {
  const p = detail.value?.player
  if (!p || !p.token_key) return
  const nextEnabled = !p.token_enabled
  const display = privacyStore.maskPlayerName(p.display_name, p.discord_id)
  if (!nextEnabled) {
    const ok = await confirm({
      title: '停用账号',
      message: `确定停用「${display}」的网关访问权限吗？停用后该玩家所有调用将立即拦截，随时可在此解封。`,
      confirmText: '确认停用',
      variant: 'danger',
    })
    if (!ok) return
  }

  actionBusy.value = true
  try {
    await distributionApi.updateAccount(p.player_id, { enabled: nextEnabled })
    toast.success(nextEnabled ? '账号已启用' : '账号已停用')
    await loadPlayerDetail()
    emit('updated')
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '状态切换失败')
  } finally {
    actionBusy.value = false
  }
}

async function handleRevokeGrant(g: TokenGrant) {
  const remain = getGrantRemaining(g)
  const ok = await confirm({
    title: '撤回该包未用额度',
    message: `确定撤回额度包「${g.title || g.id}」尚未使用的剩余次数（约 ${remain} 次）吗？已用历史流水将完整保留。`,
    confirmText: '撤回未用次数',
    variant: 'danger',
  })
  if (!ok) return

  revokingGrantId.value = g.id
  try {
    const res = await distributionApi.revokeGrant(g.id)
    toast.success(`已撤回 ${res.revoked_requests} 次未用额度`)
    await Promise.all([loadPlayerDetail(), capacityStore.fetchCapacity()])
    emit('updated')
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '撤回额度包失败')
  } finally {
    revokingGrantId.value = null
  }
}

function getGrantRemaining(g: TokenGrant): number {
  if (typeof g.remaining_requests === 'number') return Math.max(0, g.remaining_requests)
  if (g.quota_requests > 0) return Math.max(0, g.quota_requests - (g.used_requests || 0))
  const bucketRem = Object.entries(g.model_quotas || {}).reduce((acc, [pat, lim]) => {
    const used = g.used_model_quotas?.[pat] || 0
    return acc + Math.max(0, lim - used)
  }, 0)
  return bucketRem
}

function sourceTypeLabel(st?: string): string {
  switch (st) {
    case 'lottery':
      return '🎯 抽奖中签'
    case 'direct':
      return '⚡ 定向直充'
    case 'compensation':
      return '🛠️ 故障补偿'
    case 'redeem':
      return '🎟️ 口令核销'
    case 'game':
      return '🎮 活动奖励'
    default:
      return '🎁 活动包'
  }
}

async function handleSimulate() {
  if (!props.playerId || !simModel.value.trim()) return
  simulating.value = true
  try {
    simResult.value = await distributionApi.simulatePlayerCall(detail.value?.player.player_id || props.playerId, {
      model: simModel.value.trim(),
    })
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '模拟调用诊断失败')
  } finally {
    simulating.value = false
  }
}

async function toggleFailureSlot(slotId: string) {
  if (expandedSlotId.value === slotId) {
    expandedSlotId.value = null
    return
  }
  expandedSlotId.value = slotId
  if (slotDetailMap.value[slotId]) return
  slotLoadingId.value = slotId
  try {
    const d = await distributionApi.getFailureSlotDetail(slotId)
    slotDetailMap.value = { ...slotDetailMap.value, [slotId]: d }
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '读取失败槽元数据失败')
  } finally {
    slotLoadingId.value = null
  }
}

async function toggleRpSample(sampleId: string) {
  if (privacyStore.screenshotMode) {
    toast.warning('截图隐私模式下已锁定 RP 原文展开')
    return
  }
  if (expandedSampleId.value === sampleId) {
    expandedSampleId.value = null
    return
  }
  if (!props.playerId) return
  expandedSampleId.value = sampleId
  if (sampleDetailMap.value[sampleId]) return

  sampleLoadingId.value = sampleId
  try {
    const target = detail.value?.player.player_id || props.playerId
    const res = await distributionApi.getPlayerRpSampleDetail(target, sampleId)
    if (privacyStore.screenshotMode || target !== detail.value?.player.player_id) return
    sampleDetailMap.value = { ...sampleDetailMap.value, [sampleId]: res }
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '加载 RP 请求原文失败')
    expandedSampleId.value = null
  } finally {
    sampleLoadingId.value = null
  }
}

function formatJsonPayload(payload: unknown): string {
  try {
    return JSON.stringify(payload, null, 2)
  } catch {
    return String(payload)
  }
}
</script>

<template>
  <Teleport to="body">
    <Transition
      enter-active-class="transition duration-200 ease-out"
      enter-from-class="opacity-0"
      enter-to-class="opacity-100"
      leave-active-class="transition duration-150 ease-in"
      leave-from-class="opacity-100"
      leave-to-class="opacity-0"
    >
      <div
        v-if="modelValue"
        class="fixed inset-0 z-50 flex justify-end bg-gray-900/45 backdrop-blur-xs"
        @click.self="closeDrawer"
      >
        <div class="w-full max-w-2xl bg-white h-full shadow-2xl border-l border-gray-200 flex flex-col overflow-hidden">
          <!-- Drawer Sticky Header -->
          <div class="px-6 py-4 border-b border-gray-100 bg-white flex flex-col gap-3 shrink-0">
            <div class="flex items-start justify-between gap-3">
              <div
                v-if="detail?.player"
                class="min-w-0 space-y-1"
              >
                <div class="flex items-center gap-2 flex-wrap">
                  <h3 class="text-base font-bold text-gray-900 truncate">
                    {{ privacyStore.maskPlayerName(detail.player.display_name, detail.player.discord_id) }}
                  </h3>
                  <Badge size="sm" variant="blue">
                    {{ detail.player.source === 'config' ? '常驻' : detail.player.source === 'admin' ? '手动' : 'Discord' }}
                  </Badge>
                  <Badge
                    size="sm"
                    :variant="detail.player.enabled ? 'green' : 'red'"
                  >
                    {{ detail.player.enabled ? '正常启用' : detail.player.token_enabled ? '已过期或分组停用' : '已停用' }}
                  </Badge>
                  <span class="px-2 py-0.5 rounded-md bg-gray-100 text-gray-700 text-[11px] font-medium">
                    {{ detail.player.group_name || detail.player.group_id }}
                  </span>
                </div>

                <div class="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs font-mono text-gray-500">
                  <span v-if="detail.player.discord_username">
                    {{ privacyStore.maskDiscordUsername(detail.player.discord_username) }}
                  </span>
                  <span v-if="detail.player.discord_id">
                    {{ privacyStore.maskDiscordId(detail.player.discord_id) }}
                  </span>
                  <span class="inline-flex items-center gap-1 px-2 py-0.5 rounded bg-gray-50 border border-gray-200 text-gray-700">
                    {{ playerMaskedKey() }}
                    <button
                      v-if="!privacyStore.screenshotMode && detail.player.token_key"
                      type="button"
                      class="text-gray-400 hover:text-brand-600 cursor-pointer"
                      title="复制完整专属 Key"
                      @click="copy(detail.player.token_key, `pkey:${detail.player.player_id}`, '已复制玩家专属 Key')"
                    >
                      <Check
                        v-if="copied === `pkey:${detail.player.player_id}`"
                        class="w-3 h-3 text-emerald-600"
                      />
                      <Copy
                        v-else
                        class="w-3 h-3"
                      />
                    </button>
                  </span>
                </div>
                <div class="flex flex-wrap gap-1.5 text-xs">
                  <span v-for="(entry, index) in detail.player.available_summary" :key="index"
                    :title="entry.remaining === -1 ? '不限次数' : '剩余次数'"
                    class="rounded-md border border-emerald-200 bg-emerald-50 px-2 py-0.5 text-emerald-800">
                    {{ entry.model }} · {{ entry.remaining === -1 ? '∞' : entry.remaining }}
                  </span>
                </div>
              </div>
              <div
                v-else
                class="text-sm font-bold text-gray-700"
              >
                玩家透视抽屉
              </div>

              <button
                type="button"
                class="p-1.5 rounded-xl text-gray-400 hover:text-gray-700 hover:bg-gray-100 transition-colors cursor-pointer"
                @click="closeDrawer"
              >
                <X class="w-5 h-5" />
              </button>
            </div>

            <!-- Header Action Bar -->
            <div
              v-if="detail?.player"
              class="flex flex-wrap items-center gap-2"
            >
              <Button
                variant="primary"
                size="sm"
                @click="quickGrantOpen = !quickGrantOpen"
              >
                <Gift class="w-3.5 h-3.5" />
                <span>{{ quickGrantOpen ? '收起赠额' : '快捷赠额' }}</span>
              </Button>

              <Button
                variant="secondary"
                size="sm"
                :loading="actionBusy"
                @click="handleRotateKey"
              >
                <RotateCcw class="w-3.5 h-3.5 text-amber-600" />
                <span>旋转换 Key（保留全部额度）</span>
              </Button>

              <Button
                :variant="detail.player.token_enabled ? 'danger' : 'outline'"
                size="sm"
                :loading="actionBusy"
                @click="handleToggleBan"
              >
                <Ban class="w-3.5 h-3.5" />
                <span>{{ detail.player.token_enabled ? '停用' : '启用' }}</span>
              </Button>
            </div>
          </div>

          <!-- Drawer Body -->
          <div class="flex-1 overflow-y-auto px-6 py-5 space-y-5">
            <div
              v-if="loading"
              class="py-16 text-center text-xs text-gray-400 flex flex-col items-center gap-2"
            >
              <Loader2 class="w-5 h-5 animate-spin text-brand-600" />
              <span>正在聚合玩家权益、模拟引擎与去重 RP 样本…</span>
            </div>

            <template v-else-if="detail">
              <!-- Quick Inline Direct Grant Panel -->
              <div
                v-if="quickGrantOpen"
                class="p-4 rounded-2xl bg-emerald-50/60 border border-emerald-200/80 space-y-3"
              >
                <div class="flex items-center justify-between">
                  <span class="text-xs font-bold text-emerald-900">
                    🎁 定向充入该玩家固定专属 Key
                  </span>
                  <span class="text-[11px] text-emerald-700">即时生效并同步 GE</span>
                </div>

                <div class="grid grid-cols-1 sm:grid-cols-3 gap-2.5">
                  <div>
                    <label class="block text-[11px] font-semibold text-gray-700 mb-1">奖励模型</label>
                    <select
                      v-model="grantForm.model"
                      class="w-full px-2.5 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl"
                    >
                      <option
                        v-for="m in quickModelChoices"
                        :key="m"
                        :value="m"
                      >
                        {{ m }}
                      </option>
                      <option value="*">
                        全模型 (*)
                      </option>
                    </select>
                  </div>

                  <div>
                    <label class="block text-[11px] font-semibold text-gray-700 mb-1">赠送次数 (≥1)</label>
                    <input
                      v-model.number="grantForm.quotaRequests"
                      type="number"
                      min="1"
                      step="1"
                      class="w-full px-2.5 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl tabular-nums"
                    >
                  </div>

                  <div>
                    <label class="block text-[11px] font-semibold text-gray-700 mb-1">有效时长 (小时)</label>
                    <input
                      v-model.number="grantForm.ttlHours"
                      type="number"
                      min="0.5"
                      step="0.5"
                      class="w-full px-2.5 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl tabular-nums"
                    >
                  </div>
                </div>

                <div class="flex flex-wrap items-center justify-between gap-2">
                  <div class="flex items-center gap-1.5 flex-wrap">
                    <button
                      type="button"
                      class="px-2 py-0.5 text-[11px] bg-white border border-emerald-200 rounded-lg text-emerald-800 hover:bg-emerald-100/60 cursor-pointer"
                      @click="setQuickGrantTtl16('next16')"
                    >
                      至下个 16:00
                    </button>
                    <button
                      type="button"
                      class="px-2 py-0.5 text-[11px] bg-white border border-emerald-200 rounded-lg text-emerald-800 hover:bg-emerald-100/60 cursor-pointer"
                      @click="setQuickGrantTtl16('tomorrow16')"
                    >
                      至明日 16:00
                    </button>
                    <button
                      type="button"
                      class="px-2 py-0.5 text-[11px] bg-white border border-emerald-200 rounded-lg text-emerald-800 hover:bg-emerald-100/60 cursor-pointer"
                      @click="grantForm.ttlHours = 24"
                    >
                      24h
                    </button>
                  </div>

                  <div class="flex items-center gap-2">
                    <input
                      v-model="grantForm.title"
                      type="text"
                      placeholder="备注标题"
                      class="px-2.5 py-1 text-xs bg-white border border-gray-200 rounded-xl w-36"
                    >
                    <Button
                      variant="primary"
                      size="sm"
                      :loading="granting"
                      @click="handleQuickGrant"
                    >
                      确认发放
                    </Button>
                  </div>
                </div>
              </div>

              <section
                v-for="group in footprints"
                :key="group.title"
                class="rounded-2xl border border-gray-200/80 p-4 space-y-3 text-xs"
              >
                <div class="flex items-center justify-between gap-2">
                  <h3 class="font-bold text-gray-900">{{ group.title }}</h3>
                  <span class="text-gray-500">{{ group.count }}</span>
                </div>
                <p
                  v-if="!group.records.length"
                  class="text-gray-400"
                >
                  暂无足迹
                </p>
                <ul
                  v-else
                  class="max-h-60 overflow-y-auto divide-y divide-gray-100"
                >
                  <li
                    v-for="record in group.records"
                    :key="'ip' in record ? record.ip : record.device_id"
                    class="flex flex-wrap items-center justify-between gap-2 py-2.5"
                  >
                    <div class="min-w-0 flex-1 basis-52 space-y-1">
                      <div
                        v-if="'device_id' in record"
                        class="font-mono break-all text-indigo-800"
                      >{{ privacyStore.maskDeviceId(record.device_id) }}
                        <span v-if="record.device_id.startsWith('ipua_')" class="text-gray-500">（按 IP 与客户端推测）</span>
                      </div>
                      <FootprintIp
                        :ip="'ip' in record ? record.ip : record.last_ip"
                        :country="'country' in record ? record.country : record.last_country"
                        :source="record.last_source"
                      />
                      <div class="text-[11px] text-gray-500">
                        <span v-if="record.ua_summary && !privacyStore.screenshotMode">{{ record.ua_summary }} · </span>
                        累计 {{ record.hit_count }} 次
                      </div>
                    </div>
                    <div class="text-[11px] text-gray-500 tabular-nums">
                      <div>最近 {{ formatBeijingTime(record.last_seen_at, { withYear: true }) }}</div>
                      <div>首次 {{ formatBeijingTime(record.first_seen_at, { withYear: true }) }}</div>
                    </div>
                    <details
                      v-if="record.last_ua && !privacyStore.screenshotMode"
                      class="basis-full text-[11px] text-gray-500"
                    >
                      <summary class="cursor-pointer">原始 User-Agent</summary>
                      <p class="mt-1 font-mono break-all">{{ record.last_ua }}</p>
                    </details>
                  </li>
                </ul>
              </section>

              <section class="rounded-2xl border border-gray-200/80 p-4 space-y-3 text-xs">
                <h3 class="font-bold text-gray-900">
                  同 IP / 同设备关联账号 · {{ detail.player.related_user_count }} 人
                </h3>
                <div
                  v-for="group in [
                    { label: '同 IP', peers: detail.shared_ip_accounts },
                    { label: '同设备', peers: detail.shared_device_accounts },
                  ]"
                  :key="group.label"
                  class="rounded-xl bg-amber-50 border border-amber-200/70 p-3"
                >
                  <h4 class="font-bold text-amber-900">
                    {{ group.label }} · {{ group.peers.length }} 人
                  </h4>
                  <ul
                    v-if="group.peers.length"
                    class="mt-1 max-h-48 overflow-y-auto divide-y divide-amber-200/60"
                  >
                    <li
                      v-for="peer in group.peers"
                      :key="peer.discord_id"
                      class="py-2 space-y-1"
                    >
                      <div class="flex flex-wrap items-center gap-x-2">
                        <strong>{{ privacyStore.maskPlayerName(peer.display_name || peer.discord_username, peer.discord_id) }}</strong>
                        <span class="font-mono text-gray-600">{{ privacyStore.maskDiscordId(peer.discord_id) }}</span>
                        <span
                          v-if="'shared_ips' in peer"
                          class="ml-auto text-[11px] text-gray-500"
                        >{{ formatBeijingTime(peer.last_seen_at) }}</span>
                      </div>
                      <div
                        v-if="'shared_ips' in peer"
                        class="flex flex-wrap gap-2"
                      >
                        <FootprintIp
                          v-for="ip in peer.shared_ips"
                          :key="ip"
                          :ip="ip"
                          :country="peer.shared_ip_countries[ip] || ''"
                        />
                      </div>
                      <div v-else>
                        <div
                          v-for="device in peer.shared_devices"
                          :key="device.device_id"
                          class="flex flex-wrap items-center gap-2"
                        >
                          <span class="font-mono break-all text-indigo-800">{{ privacyStore.maskDeviceId(device.device_id) }}</span>
                          <span class="text-[11px] text-gray-500">{{ formatBeijingTime(device.last_seen_at) }}</span>
                        </div>
                      </div>
                    </li>
                  </ul>
                </div>
              </section>

              <!-- 1. 此刻 /v1/models 可见模型预览（折叠胶囊列表） -->
              <div class="border border-gray-200/80 rounded-2xl p-4 bg-gray-50/50 space-y-2.5">
                <button
                  type="button"
                  class="w-full flex items-center justify-between text-left cursor-pointer"
                  @click="modelsExpanded = !modelsExpanded"
                >
                  <div class="flex items-center gap-2">
                    <Layers class="w-4 h-4 text-brand-600" />
                    <span class="text-xs font-bold text-gray-900">
                      此刻 <code>/v1/models</code> 可见模型预览
                    </span>
                    <Badge
                      size="sm"
                      :variant="detail.visible_models.length > 0 ? 'green' : 'amber'"
                    >
                      {{ detail.visible_models.length }} 个模型
                    </Badge>
                  </div>
                  <div class="flex items-center gap-1 text-xs text-gray-500">
                    <span>{{ modelsExpanded ? '收起' : '展开全部' }}</span>
                    <ChevronDown
                      v-if="modelsExpanded"
                      class="w-4 h-4"
                    />
                    <ChevronRight
                      v-else
                      class="w-4 h-4"
                    />
                  </div>
                </button>

                <div
                  v-if="detail.visible_models.length === 0"
                  class="text-xs text-amber-700 bg-amber-50 border border-amber-200/70 rounded-xl px-3 py-2"
                >
                  该玩家此刻拉取 <code>/v1/models</code> 为空（可能尚无生效额度包、额度已用尽或账号被封禁）。
                </div>

                <div
                  v-else
                  class="flex flex-wrap gap-1.5"
                >
                  <button
                    v-for="m in modelsExpanded ? detail.visible_models : detail.visible_models.slice(0, 8)"
                    :key="m"
                    type="button"
                    class="px-2 py-0.5 rounded-lg text-[11px] font-mono border transition-colors cursor-pointer"
                    :class="
                      m.startsWith('ge/')
                        ? 'bg-blue-50 text-blue-700 border-blue-200/70 hover:bg-blue-100/70'
                        : 'bg-white text-gray-800 border-gray-200 hover:border-brand-400'
                    "
                    title="点击带入下方模拟调用排障器"
                    @click="simModel = m"
                  >
                    {{ m }}
                  </button>
                  <button
                    v-if="!modelsExpanded && detail.visible_models.length > 8"
                    type="button"
                    class="px-2 py-0.5 rounded-lg text-[11px] font-medium bg-gray-200/70 text-gray-600 hover:bg-gray-200 cursor-pointer"
                    @click="modelsExpanded = true"
                  >
                    +{{ detail.visible_models.length - 8 }} 更多…
                  </button>
                </div>
              </div>

              <!-- 2. 🔍 模拟调用排障器 -->
              <div class="border border-gray-200/80 rounded-2xl p-4 bg-white shadow-2xs space-y-3">
                <div class="flex items-center justify-between">
                  <div class="flex items-center gap-2">
                    <Search class="w-4 h-4 text-brand-600" />
                    <h4 class="text-xs font-bold text-gray-900">
                      模拟调用排障器（不扣真实额度 · 1 秒白话诊断）
                    </h4>
                  </div>
                </div>

                <div class="flex items-center gap-2">
                  <input
                    v-model="simModel"
                    type="text"
                    placeholder="输入酒馆请求模型变体，如 gemini-4-carbon-抗截断:xhigh"
                    class="flex-1 px-3 py-1.5 text-xs font-mono bg-gray-50 border border-gray-200 rounded-xl focus:bg-white focus:outline-none focus:ring-2 focus:ring-brand-500/30 focus:border-brand-500"
                    @keydown.enter.prevent="handleSimulate"
                  >
                  <Button
                    variant="primary"
                    size="sm"
                    :loading="simulating"
                    @click="handleSimulate"
                  >
                    <Play class="w-3.5 h-3.5" />
                    <span>模拟测试</span>
                  </Button>
                </div>

                <div class="flex flex-wrap gap-1.5">
                  <button
                    v-for="preset in simPresets"
                    :key="preset"
                    type="button"
                    class="px-2 py-0.5 rounded-md text-[11px] font-mono bg-gray-100 hover:bg-gray-200/80 text-gray-600 cursor-pointer"
                    @click="simModel = preset; handleSimulate()"
                  >
                    {{ preset }}
                  </button>
                </div>

                <!-- Simulation Output -->
                <div
                  v-if="simResult"
                  class="p-3.5 rounded-xl border text-xs space-y-2"
                  :class="
                    simResult.allowed
                      ? 'bg-emerald-50/80 border-emerald-200 text-emerald-900'
                      : 'bg-rose-50/80 border-rose-200 text-rose-900'
                  "
                >
                  <div class="flex items-start justify-between gap-2">
                    <div class="flex items-start gap-2 font-semibold leading-relaxed">
                      <CheckCircle2
                        v-if="simResult.allowed"
                        class="w-4 h-4 text-emerald-600 shrink-0 mt-0.5"
                      />
                      <AlertTriangle
                        v-else
                        class="w-4 h-4 text-rose-600 shrink-0 mt-0.5"
                      />
                      <span>{{ privacyStore.sanitizeText(simResult.explanation) }}</span>
                    </div>

                    <button
                      type="button"
                      class="px-2 py-1 rounded-lg bg-white/80 hover:bg-white border border-gray-200 text-[11px] font-medium text-gray-700 shrink-0 cursor-pointer inline-flex items-center gap-1"
                      @click="
                        copy(
                          privacyStore.sanitizeText(
                            `【模型可用性诊断】${privacyStore.maskPlayerName(detail.player.display_name, detail.player.discord_id)} · 请求 ${simResult.model}\n结论：${simResult.explanation}`
                          ),
                          'sim_copy',
                          '已复制白话诊断结论'
                        )
                      "
                    >
                      <Copy class="w-3 h-3" />
                      <span>复制</span>
                    </button>
                  </div>

                  <div class="flex flex-wrap items-center gap-2 text-[11px] font-mono opacity-85 pt-1 border-t border-black/5">
                    <span>基座: {{ simResult.base_model }}</span>
                    <span>· 渠道: {{ simResult.channel.toUpperCase() }}</span>
                    <span v-if="simResult.grant_title">· 命中包: {{ simResult.grant_title }}</span>
                    <span v-if="simResult.remaining_in_source === -1" title="不限次数">· ∞</span>
                    <span v-else-if="simResult.remaining_in_source !== null">· 余 {{ simResult.remaining_in_source }} 次</span>
                    <span>· 状态码: {{ simResult.reason_code }}</span>
                  </div>
                </div>
              </div>

              <!-- 3. 名下额度包明细 -->
              <div class="space-y-2.5">
                <div class="flex items-center justify-between">
                  <h4 class="text-xs font-bold text-gray-900">
                    名下额度包明细 ({{ detail.grants.length }})
                  </h4>
                  <span class="text-[11px] text-gray-400">
                    按最早到期优先扣减
                  </span>
                </div>

                <div
                  v-if="detail.grants.length === 0"
                  class="py-6 text-center text-xs text-gray-400 bg-gray-50 border border-dashed border-gray-200 rounded-xl"
                >
                  该玩家名下暂无任何活动或直充额度包
                </div>

                <div
                  v-else
                  class="space-y-2"
                >
                  <div
                    v-for="g in detail.grants"
                    :key="g.id"
                    class="p-3.5 rounded-xl border transition-all flex flex-col sm:flex-row sm:items-center justify-between gap-3"
                    :class="
                      g.is_next_deduct
                        ? 'bg-brand-50/40 border-brand-300 ring-1 ring-brand-200/70'
                        : g.revoked_at || g.is_exhausted
                          ? 'bg-gray-50/70 border-gray-200/70 opacity-70'
                          : 'bg-white border-gray-200/80'
                    "
                  >
                    <div class="space-y-1 min-w-0">
                      <div class="flex items-center gap-2 flex-wrap">
                        <span
                          v-if="g.is_next_deduct"
                          class="px-2 py-0.5 rounded-md bg-brand-600 text-white text-[10px] font-bold"
                        >
                          ▶ 下次优先扣减
                        </span>
                        <span class="text-xs font-bold text-gray-900">
                          {{ g.title || '未命名额度包' }}
                        </span>
                        <span class="px-1.5 py-0.5 rounded bg-gray-100 text-gray-600 text-[10px] font-medium">
                          {{ sourceTypeLabel(g.source_type) }}
                        </span>
                        <Badge
                          v-if="g.revoked_at"
                          size="sm"
                          variant="red"
                        >
                          已撤回
                        </Badge>
                        <Badge
                          v-else-if="g.is_exhausted || getGrantRemaining(g) <= 0"
                          size="sm"
                          variant="gray"
                        >
                          已用尽
                        </Badge>
                      </div>

                      <div class="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] font-mono text-gray-600">
                        <span>
                          剩余 <strong class="text-gray-900">{{ getGrantRemaining(g) }}</strong> /
                          {{ g.quota_requests || Object.values(g.model_quotas || {}).reduce((a, b) => a + b, 0) }} 次
                        </span>
                        <span>
                          模型: {{ g.allowed_models.map((m) => shortModelTag(m)).join(', ') }}
                        </span>
                        <span>
                          {{ g.expires_at ? `${formatBeijingTime(g.expires_at, { withYear: true })} 到期` : '永久有效' }}
                        </span>
                      </div>
                    </div>

                    <Button
                      v-if="!g.revoked_at && !g.is_exhausted && getGrantRemaining(g) > 0"
                      variant="danger"
                      size="sm"
                      :loading="revokingGrantId === g.id"
                      class="shrink-0"
                      @click="handleRevokeGrant(g)"
                    >
                      <Undo2 class="w-3.5 h-3.5" />
                      <span>撤回未用</span>
                    </Button>
                  </div>
                </div>
              </div>

              <!-- 4. 最近 5 次失败槽 -->
              <div class="space-y-2.5">
                <div class="flex items-center justify-between">
                  <h4 class="text-xs font-bold text-gray-900">
                    最近 5 次失败槽 ({{ detail.failure_slots.length }})
                  </h4>
                  <span class="text-[11px] text-gray-400">仅保留结构诊断元数据</span>
                </div>

                <div
                  v-if="detail.failure_slots.length === 0"
                  class="py-5 text-center text-xs text-gray-400 bg-gray-50 border border-dashed border-gray-200 rounded-xl"
                >
                  近期无失败槽报错记录
                </div>

                <div
                  v-else
                  class="space-y-2"
                >
                  <div
                    v-for="slot in detail.failure_slots"
                    :key="slot.slot_id"
                    class="rounded-xl border border-rose-200/70 bg-rose-50/20 overflow-hidden"
                  >
                    <button
                      type="button"
                      class="w-full px-3.5 py-2.5 flex items-center justify-between gap-2 text-left text-xs hover:bg-rose-50/50 transition-colors cursor-pointer"
                      @click="toggleFailureSlot(slot.slot_id)"
                    >
                      <div class="flex items-center gap-2 flex-wrap min-w-0">
                        <Badge
                          size="sm"
                          variant="red"
                        >
                          {{ slot.http_status || slot.status }}
                        </Badge>
                        <span class="font-mono font-semibold text-gray-900">{{ slot.model }}</span>
                        <span class="text-gray-500 truncate max-w-[220px]">
                          {{ privacyStore.sanitizeText(slot.error_message || '上游响应异常') }}
                        </span>
                      </div>

                      <div class="flex items-center gap-2 shrink-0 text-[11px] font-mono text-gray-500">
                        <span
                          v-if="slot.settlement_label"
                          class="px-1.5 py-0.5 rounded bg-gray-100 text-gray-600"
                        >
                          {{ slot.settlement_label }}
                        </span>
                        <span>
                          {{
                            typeof slot.time === 'number'
                              ? formatBeijingTime(slot.time, { withSeconds: true })
                              : slot.time
                          }}
                        </span>
                      </div>
                    </button>

                    <!-- Expanded Failure Slot Topology -->
                    <div
                      v-if="expandedSlotId === slot.slot_id"
                      class="px-3.5 py-3 bg-white border-t border-rose-100 text-[11px] font-mono space-y-1.5"
                    >
                      <div
                        v-if="slotLoadingId === slot.slot_id"
                        class="text-gray-400"
                      >
                        正在读取失败槽拓扑…
                      </div>
                      <template v-else-if="slotDetailMap[slot.slot_id]">
                        <div class="text-gray-700">
                          楼层数: <strong>{{ slotDetailMap[slot.slot_id].inspection?.message_topology?.message_count ?? '-' }}</strong> ·
                          总字符: <strong>{{ slotDetailMap[slot.slot_id].inspection?.message_topology?.text_chars?.toLocaleString() ?? '-' }}</strong> ·
                          预设特征: {{ (slotDetailMap[slot.slot_id].inspection?.message_topology?.detected_markers || []).join(', ') || '未识别' }}
                        </div>
                        <div class="text-rose-700 break-all">
                          错误详情: {{ privacyStore.sanitizeText(slotDetailMap[slot.slot_id].error_context?.error_message || slotDetailMap[slot.slot_id].error_context?.upstream_body || '-') }}
                        </div>
                      </template>
                    </div>
                  </div>
                </div>
              </div>

              <!-- 5. 最近 2 条（自动去重）全量 RP 请求原文检视器 -->
              <div class="space-y-2.5 pb-4">
                <div class="flex items-center justify-between gap-2">
                  <div class="flex items-center gap-1.5">
                    <FileCode2 class="w-4 h-4 text-indigo-600" />
                    <h4 class="text-xs font-bold text-gray-900">
                      最近 2 条（指纹自动去重）全量 RP 请求原文
                    </h4>
                  </div>
                  <span class="text-[11px] text-gray-400">保留 100% 楼层正文 · 自动剥离大图</span>
                </div>

                <!-- Screenshot Mode Hard Lock Notice -->
                <div
                  v-if="privacyStore.screenshotMode"
                  class="p-3.5 rounded-xl bg-amber-50 border border-amber-200/90 text-xs text-amber-900 flex items-center gap-2 font-medium"
                >
                  <Lock class="w-4 h-4 text-amber-600 shrink-0" />
                  <span>截图隐私模式下已锁定 RP 原文展开（防止截屏外泄玩家私密 RP 剧情）</span>
                </div>

                <div
                  v-if="detail.rp_samples.length === 0"
                  class="py-6 text-center text-xs text-gray-400 bg-gray-50 border border-dashed border-gray-200 rounded-xl"
                >
                  该账号暂未捕获到 RP 请求样本
                </div>

                <div
                  v-else
                  class="space-y-2.5"
                >
                  <div
                    v-for="sample in detail.rp_samples"
                    :key="sample.sample_id"
                    class="rounded-xl border border-gray-200/90 bg-white overflow-hidden shadow-2xs"
                  >
                    <div class="p-3.5 flex flex-col sm:flex-row sm:items-center justify-between gap-3">
                      <div class="space-y-1 min-w-0">
                        <div class="flex items-center gap-2 flex-wrap text-xs">
                          <span
                            class="px-1.5 py-0.5 rounded text-[10px] font-mono font-bold uppercase"
                            :class="
                              sample.channel === 'ge'
                                ? 'bg-blue-50 text-blue-700 border border-blue-200/70'
                                : 'bg-emerald-50 text-emerald-700 border border-emerald-200/70'
                            "
                          >
                            {{ sample.channel }}
                          </span>
                          <span class="font-mono font-bold text-gray-900">{{ sample.model }}</span>
                          <Badge
                            size="sm"
                            :variant="sample.http_status >= 200 && sample.http_status < 300 ? 'green' : 'red'"
                          >
                            HTTP {{ sample.http_status }}
                          </Badge>
                          <span class="px-1.5 py-0.5 rounded bg-indigo-50 text-indigo-700 text-[10px] font-mono font-semibold">
                            命中 ×{{ sample.hit_count }}
                          </span>
                        </div>

                        <div class="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] font-mono text-gray-500">
                          <span>捕获: {{ formatBeijingTime(sample.updated_at || sample.captured_at, { withSeconds: true }) }}</span>
                          <span>楼层: <strong class="text-gray-800">{{ sample.message_count }}</strong> 层</span>
                          <span>字数: <strong class="text-gray-800">{{ sample.char_count.toLocaleString() }}</strong> 字</span>
                        </div>

                        <div
                          v-if="sample.detected_presets && sample.detected_presets.length > 0"
                          class="flex flex-wrap gap-1 pt-0.5"
                        >
                          <span
                            v-for="tag in sample.detected_presets"
                            :key="tag"
                            class="px-2 py-0.5 rounded-md bg-purple-50 text-purple-700 border border-purple-200/70 text-[10px] font-medium"
                          >
                            预设: {{ tag }}
                          </span>
                        </div>
                      </div>

                      <Button
                        variant="secondary"
                        size="sm"
                        :disabled="privacyStore.screenshotMode"
                        :loading="sampleLoadingId === sample.sample_id"
                        class="shrink-0"
                        @click="toggleRpSample(sample.sample_id)"
                      >
                        <Lock
                          v-if="privacyStore.screenshotMode"
                          class="w-3.5 h-3.5 text-amber-600"
                        />
                        <FileCode2
                          v-else
                          class="w-3.5 h-3.5 text-indigo-600"
                        />
                        <span>
                          {{
                            privacyStore.screenshotMode
                              ? '隐私已锁'
                              : expandedSampleId === sample.sample_id
                                ? '收起原文'
                                : '展开请求原文'
                          }}
                        </span>
                      </Button>
                    </div>

                    <!-- Full JSON Payload Viewer (Strictly Blocked in Screenshot Mode) -->
                    <div
                      v-if="!privacyStore.screenshotMode && expandedSampleId === sample.sample_id"
                      class="border-t border-gray-200 bg-slate-950 text-slate-100 p-3.5 space-y-2"
                    >
                      <div
                        v-if="sampleLoadingId === sample.sample_id"
                        class="py-6 text-center text-xs text-slate-400"
                      >
                        正在加载全量去重 RP 请求报文…
                      </div>
                      <template v-else-if="sampleDetailMap[sample.sample_id]">
                        <div class="flex items-center justify-between text-[11px] text-slate-400 font-mono">
                          <span>指纹: {{ sample.content_hash }} · 协议: {{ sample.protocol }}</span>
                          <button
                            type="button"
                            class="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg bg-slate-800 hover:bg-slate-700 text-slate-200 text-xs cursor-pointer"
                            @click="
                              copy(
                                formatJsonPayload(sampleDetailMap[sample.sample_id].request_payload),
                                `rp:${sample.sample_id}`,
                                '已复制完整 RP 请求 JSON 原文'
                              )
                            "
                          >
                            <Check
                              v-if="copied === `rp:${sample.sample_id}`"
                              class="w-3.5 h-3.5 text-emerald-400"
                            />
                            <Copy
                              v-else
                              class="w-3.5 h-3.5"
                            />
                            <span>一键复制 JSON</span>
                          </button>
                        </div>
                        <pre class="max-h-96 overflow-auto text-[11px] leading-relaxed font-mono whitespace-pre-wrap break-words text-emerald-200/95">{{ formatJsonPayload(sampleDetailMap[sample.sample_id].request_payload) }}</pre>
                      </template>
                    </div>
                  </div>
                </div>
              </div>
            </template>
          </div>
        </div>
      </div>
    </Transition>
  </Teleport>
</template>
