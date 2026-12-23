<script setup lang="ts">
import { computed, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { distributionApi } from '@/api/distribution.ts'
import type {
  CallAdmissionPauseState,
  CallsWindow,
  FailureSlotDetail,
  InflightCallItem,
  UnifiedCallItem,
} from '@/types/distribution.ts'
import { usePrivacyStore } from '@/stores/privacy.ts'
import { useToastStore } from '@/stores/toast.ts'
import { useClipboard } from '@/composables/useClipboard.ts'
import { usePolling } from '@/composables/usePolling.ts'
import { formatBeijingTime } from '@/utils/beijingTime.ts'
import { formatDurationMs, formatTokenCount } from '@/utils/format.ts'
import Button from '@/components/ui/Button.vue'
import Badge from '@/components/ui/Badge.vue'
import PlayerDrawer from '@/components/players/PlayerDrawer.vue'
import {
  Activity,
  AlertTriangle,
  ArrowRight,
  Check,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  Copy,
  FileWarning,
  Filter,
  Layers,
  List,
  PauseCircle,
  PlayCircle,
  RefreshCw,
  RotateCw,
  Search,
  Zap,
} from 'lucide-vue-next'

const route = useRoute()
const router = useRouter()
const privacyStore = usePrivacyStore()
const toast = useToastStore()
const { copy, copied } = useClipboard()

const loading = ref(false)
const autoRefresh = ref(true)
const total = ref(0)
const inflight = ref<InflightCallItem[]>([])
const items = ref<UnifiedCallItem[]>([])
const playerGroups = ref<
  Array<{
    caller: string
    discord_id: string | null
    requests: number
    ok_count: number
    error_count: number
    charged_count: number
    free_count: number
    total_tokens: number
    last_call_at: number
  }>
>([])

const expandedCallIds = ref<Set<string>>(new Set())
const slotDetailCache = ref<Record<string, FailureSlotDetail>>({})
const loadingSlotId = ref<string | null>(null)

const DEFAULT_PAUSE_MESSAGE = '网关临时维护中，暂停接收新的调用请求，请稍后再试～'
const pauseState = ref<CallAdmissionPauseState>({
  paused: false,
  message: DEFAULT_PAUSE_MESSAGE,
  updated_at: 0,
})
const pauseDraftMessage = ref(DEFAULT_PAUSE_MESSAGE)
const pauseDraftDirty = ref(false)
const pauseSaving = ref(false)

function applyServerPauseState(next?: CallAdmissionPauseState | null, forceSyncDraft = false) {
  if (!next) return
  pauseState.value = next
  if (forceSyncDraft || !pauseDraftDirty.value) {
    pauseDraftMessage.value = next.message || DEFAULT_PAUSE_MESSAGE
    pauseDraftDirty.value = false
  }
}

async function savePauseState(targetPaused: boolean) {
  if (pauseSaving.value) return
  pauseSaving.value = true
  try {
    const cleanMsg = pauseDraftMessage.value.trim() || DEFAULT_PAUSE_MESSAGE
    const updated = await distributionApi.updateCallAdmissionPause({
      paused: targetPaused,
      message: cleanMsg,
    })
    applyServerPauseState(updated, true)
    toast.success(
      targetPaused
        ? pauseState.value.paused
          ? '已暂停接收用户新的调用请求，自定义报错已生效'
          : '已更新暂停状态'
        : '已恢复接收用户正常调用请求'
    )
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '更新调用暂停开关失败')
  } finally {
    pauseSaving.value = false
  }
}

// 玩家抽屉
const drawerOpen = ref(false)
const drawerPlayerId = ref<string | null>(null)

interface CallsFilterState {
  window: CallsWindow
  channel: '' | 'pg' | 'ge' | 'ext'
  model: string
  caller: string
  accountId: string
  status: '' | 'ok' | 'error' | 'aborted' | 'rejected'
  settlement: '' | 'charged' | 'free'
  groupBy: 'none' | 'player'
}

const filters = reactive<CallsFilterState>({
  window: (route.query.window as CallsWindow) || 'quota_day',
  channel: (route.query.channel as '' | 'pg' | 'ge' | 'ext') || '',
  model: String(route.query.model || ''),
  caller: String(route.query.caller || ''),
  accountId: String(route.query.account_id || ''),
  status: (route.query.status as '' | 'ok' | 'error' | 'aborted' | 'rejected') || '',
  settlement: (route.query.settlement as '' | 'charged' | 'free') || '',
  groupBy: (route.query.group_by as 'none' | 'player') || 'none',
})

const pageSize = 100
const currentPage = ref(1)
const totalPages = computed(() => Math.max(1, Math.ceil(total.value / pageSize)))

const windowOptions: Array<{ key: CallsWindow; label: string }> = [
  { key: 'quota_day', label: '各渠道配额日' },
  { key: 'bjt_day', label: '北京自然日' },
  { key: '1h', label: '近 1h' },
  { key: '24h', label: '近 24h' },
  { key: '7d', label: '近 7d' },
  { key: 'all', label: '全部历史' },
]

let filterDebounce: ReturnType<typeof setTimeout> | undefined

async function fetchCalls() {
  loading.value = true
  try {
    const res = await distributionApi.listUnifiedCalls({
      window: filters.window,
      channel: filters.channel,
      model: filters.model.trim(),
      caller: filters.caller.trim(),
      account_id: filters.accountId.trim(),
      status: filters.status,
      settlement: filters.settlement,
      group_by: filters.groupBy,
      limit: pageSize,
      offset: (currentPage.value - 1) * pageSize,
    })
    total.value = res.total || 0
    inflight.value = res.inflight || []
    items.value = res.items || []
    playerGroups.value = res.player_groups || []
    applyServerPauseState(res.admission_pause)
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '加载统一调用记录失败')
  } finally {
    loading.value = false
  }
}

watch(
  () => [
    filters.window,
    filters.channel,
    filters.status,
    filters.settlement,
    filters.groupBy,
  ],
  () => {
    currentPage.value = 1
    void fetchCalls()
  }
)

watch(
  () => [filters.model, filters.caller, filters.accountId],
  () => {
    clearTimeout(filterDebounce)
    filterDebounce = setTimeout(() => {
      currentPage.value = 1
      void fetchCalls()
    }, 280)
  }
)

const pollHandle = usePolling(
  async () => {
    if (autoRefresh.value) {
      await fetchCalls()
    }
  },
  6000,
  { key: 'unified_calls_poll' }
)

watch(autoRefresh, (val) => {
  if (val) pollHandle.resume()
  else pollHandle.pause()
})

function onGlobalRefresh() {
  void fetchCalls()
}

onMounted(() => {
  window.addEventListener('asp:global-refresh', onGlobalRefresh)
})

onUnmounted(() => {
  clearTimeout(filterDebounce)
  window.removeEventListener('asp:global-refresh', onGlobalRefresh)
})

function toggleExpandCall(requestId: string) {
  const next = new Set(expandedCallIds.value)
  if (next.has(requestId)) next.delete(requestId)
  else next.add(requestId)
  expandedCallIds.value = next
}

function openPlayerInspect(discordId: string | null, caller: string) {
  const target = discordId || caller
  if (!target || target === '-') return
  drawerPlayerId.value = target
  drawerOpen.value = true
}

function filterByPlayer(caller: string, discordId: string | null) {
  filters.caller = discordId || caller
  filters.groupBy = 'none'
}

/**
 * 一键带当前筛选故障时间窗跳转至 `/issuance?tab=direct&fault_start=...&fault_end=...` 批量补偿！
 */
function jumpToBatchFaultCompensation() {
  const errItems = items.value.filter((i) => i.status !== 'ok' || i.http_status >= 400)
  const nowSec = Math.floor(Date.now() / 1000)
  let faultStart = nowSec - 3600
  let faultEnd = nowSec

  if (errItems.length > 0) {
    const times = errItems.map((i) => Math.floor(i.started_at)).filter((t) => t > 0)
    if (times.length > 0) {
      faultStart = Math.min(...times) - 60
      faultEnd = Math.max(...times) + 60
    }
  } else if (items.value.length > 0) {
    const times = items.value.map((i) => Math.floor(i.started_at)).filter((t) => t > 0)
    if (times.length > 0) {
      faultStart = Math.min(...times)
      faultEnd = Math.max(...times)
    }
  }

  const query: Record<string, string> = {
    tab: 'direct',
    fault_start: String(faultStart),
    fault_end: String(faultEnd),
  }
  if (filters.model.trim()) {
    query.model = filters.model.trim()
  }
  void router.push({ path: '/issuance', query })
}

function settlementPillClass(item: UnifiedCallItem): string {
  const st = (item.settlement_status || '').toLowerCase()
  const lbl = item.settlement_label || ''
  if (item.settlement_delta < 0 || st.startsWith('charged')) {
    return 'bg-orange-50 text-orange-700 border-orange-200/90 font-bold'
  }
  if (
    st.includes('insufficient') ||
    st.includes('rejected') ||
    item.status === 'rejected' ||
    lbl.includes('不足') ||
    lbl.includes('无权') ||
    lbl.includes('拒绝')
  ) {
    return 'bg-rose-50 text-rose-700 border-rose-200/90 font-bold'
  }
  return 'bg-gray-100 text-gray-600 border-gray-200/80 font-medium'
}

function statusBadgeMeta(item: UnifiedCallItem): {
  text: string
  variant: 'green' | 'red' | 'amber' | 'gray'
} {
  if (item.status === 'ok' && item.http_status < 400) {
    return { text: `${item.http_status || 200} 成功`, variant: 'green' }
  }
  if (item.status === 'aborted' || item.http_status === 499) {
    return { text: `${item.http_status || 499} 中断`, variant: 'amber' }
  }
  if (item.status === 'rejected' && item.settlement_status === 'free_paused') {
    return { text: `${item.http_status || 503} 暂停拒单`, variant: 'amber' }
  }
  if (item.status === 'rejected' || item.http_status === 401 || item.http_status === 403) {
    return { text: `${item.http_status} 拒绝`, variant: 'red' }
  }
  return { text: `${item.http_status || 500} 失败`, variant: 'red' }
}

/**
 * 生成可直接发到 Discord 群回复群友的脱敏排障卡：
 * - 上游账号始终输出 PG-01..07 / GE-共享池（永不外泄 Google 邮箱）
 * - 开启顶栏 `🙈 截图模式` 时，连玩家昵称、Discord ID 与错误细节也自动切换为哈希脱敏文本！
 */
function buildDesensitizedDiagCard(item: UnifiedCallItem): string {
  const callerText = privacyStore.maskPlayerName(item.caller, item.discord_id)
  const hitAlias =
    item.channel === 'ge'
      ? 'GE-共享池 (:8800)'
      : item.channel === 'ext' ? '外部捐赠'
      : privacyStore.resolveSafeAccountAlias(item.account_name, undefined, item.account_id)

  const attemptsChain =
    item.attempts && item.attempts.length > 0
      ? item.attempts
          .map((a) => {
            const alias =
              item.channel === 'ge'
                ? 'GE'
                : item.channel === 'ext' ? '外部捐赠'
                : privacyStore.resolveSafeAccountAlias(a.account_name, undefined, a.account_id)
            return `${alias}[${a.http_status} · ${formatDurationMs(a.duration_ms)}]`
          })
          .join(' → ')
      : `${hitAlias}[${item.http_status}]`

  const grantSuffix = item.grant_title ? `（${item.grant_title}）` : ''
  const lines = [
    `📋 **【网关调用排障诊断卡】**`,
    `• 请求时间：\`${formatBeijingTime(item.started_at, { withYear: true, withSeconds: true })} (UTC+8)\``,
    `• 调用玩家：**${callerText}**`,
    `• 请求模型：\`${item.requested_model}\` (${item.stream ? '流式' : '非流式'} · ${item.protocol})`,
    `• 上游轨迹：\`${item.channel.toUpperCase()}\` 共尝试 ${item.attempt_count || 1} 次（${attemptsChain}）`,
    `• 响应耗时：HTTP \`${item.http_status}\` (${item.status}) · 首字 \`${formatDurationMs(item.ttft_ms)}\` / 总耗时 \`${formatDurationMs(item.duration_ms)}\``,
    `• Token 消耗：输入 \`${item.prompt_tokens.toLocaleString()}\` / 思考 \`${item.reasoning_tokens.toLocaleString()}\` / 输出 \`${item.completion_tokens.toLocaleString()}\``,
    `• 额度结算：**${item.settlement_label}**${grantSuffix}`,
  ]
  if (item.error_message) {
    lines.push(`• 错误摘要：\`${privacyStore.sanitizeText(item.error_message)}\``)
  }
  return lines.join('\n')
}

async function loadLinkedFailureSlot(slotId: string) {
  if (slotDetailCache.value[slotId]) return
  loadingSlotId.value = slotId
  try {
    const d = await distributionApi.getFailureSlotDetail(slotId)
    slotDetailCache.value = { ...slotDetailCache.value, [slotId]: d }
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '加载关联失败槽元数据失败')
  } finally {
    loadingSlotId.value = null
  }
}
</script>

<template>
  <div class="space-y-4">
    <!-- 0. 顶部手动「暂停接收用户新调用 & 自定义报错文字」控制条 -->
    <div
      class="rounded-2xl border px-4 py-3 shadow-2xs transition-colors"
      :class="
        pauseState.paused
          ? 'bg-rose-50/90 border-rose-300 ring-1 ring-rose-300/50'
          : 'bg-white border-gray-200/85'
      "
    >
      <div class="flex flex-col lg:flex-row lg:items-center gap-3">
        <div class="flex items-center gap-2.5 shrink-0">
          <PauseCircle
            v-if="pauseState.paused"
            class="w-4 h-4 text-rose-600 shrink-0 animate-pulse"
          />
          <PlayCircle
            v-else
            class="w-4 h-4 text-emerald-600 shrink-0"
          />
          <div class="text-xs">
            <div class="flex items-center gap-2">
              <span
                class="font-bold"
                :class="pauseState.paused ? 'text-rose-900' : 'text-gray-900'"
              >
                {{ pauseState.paused ? '已暂停接收用户新调用' : '用户调用准入：正常接单中' }}
              </span>
              <Badge
                size="sm"
                :variant="pauseState.paused ? 'red' : 'green'"
              >
                {{ pauseState.paused ? 'HTTP 503 拦截中' : '开放' }}
              </Badge>
            </div>
            <div
              class="text-[11px] mt-0.5"
              :class="pauseState.paused ? 'text-rose-700' : 'text-gray-500'"
            >
              <template v-if="pauseState.paused">
                不中断已在途请求、不扣用户额度、管理员主密钥不受限
                <span v-if="pauseState.updated_at > 0">
                  · 更新于 {{ formatBeijingTime(pauseState.updated_at, { withSeconds: true }) }}
                </span>
              </template>
              <template v-else>
                随时手动开启后，新发起的用户请求将立即收到右侧自定义报错文字
              </template>
            </div>
          </div>
        </div>

        <div class="flex-1 min-w-0 flex flex-col sm:flex-row items-stretch sm:items-center gap-2">
          <input
            v-model="pauseDraftMessage"
            type="text"
            maxlength="500"
            placeholder="输入暂停期间返回给用户的自定义报错文字…"
            class="flex-1 min-w-0 px-3 py-1.5 rounded-xl border text-xs transition-colors focus:outline-none focus:ring-2"
            :class="
              pauseState.paused
                ? 'bg-white border-rose-300 text-gray-900 focus:ring-rose-500/30 focus:border-rose-400'
                : 'bg-gray-50/70 border-gray-200 text-gray-800 focus:bg-white focus:ring-brand-500/25 focus:border-brand-400'
            "
            @input="pauseDraftDirty = true"
            @keydown.enter.prevent="savePauseState(pauseState.paused || true)"
          >

          <div class="flex items-center gap-2 shrink-0">
            <Button
              v-if="pauseState.paused && pauseDraftMessage.trim() !== pauseState.message"
              variant="secondary"
              size="sm"
              class="border-rose-300 bg-white hover:bg-rose-50 text-rose-800"
              :loading="pauseSaving"
              @click="savePauseState(true)"
            >
              <span>更新报错文字</span>
            </Button>

            <Button
              v-if="!pauseState.paused"
              variant="danger"
              size="sm"
              :loading="pauseSaving"
              @click="savePauseState(true)"
            >
              <PauseCircle class="w-3.5 h-3.5" />
              <span>暂停新调用</span>
            </Button>

            <Button
              v-else
              variant="primary"
              size="sm"
              class="bg-emerald-600 hover:bg-emerald-700 border-emerald-600 text-white"
              :loading="pauseSaving"
              @click="savePauseState(false)"
            >
              <PlayCircle class="w-3.5 h-3.5" />
              <span>恢复正常接单</span>
            </Button>
          </div>
        </div>
      </div>
    </div>

    <!-- 1. 顶部常驻「实时在途请求条」 -->
    <div
      class="rounded-2xl border px-4 py-3 shadow-2xs transition-colors"
      :class="
        inflight.some((x) => x.elapsed_ms >= 90000)
          ? 'bg-amber-50/85 border-amber-300'
          : inflight.length > 0
            ? 'bg-emerald-50/60 border-emerald-200/90'
            : 'bg-white border-gray-200/85'
      "
    >
      <div class="flex flex-wrap items-center justify-between gap-2">
        <div class="flex items-center gap-2 text-xs font-bold">
          <Activity
            class="w-4 h-4 shrink-0"
            :class="
              inflight.some((x) => x.elapsed_ms >= 90000)
                ? 'text-amber-600 animate-pulse'
                : inflight.length > 0
                  ? 'text-emerald-600 animate-pulse'
                  : 'text-gray-400'
            "
          />
          <span class="text-gray-900">
            实时在途请求 ({{ inflight.length }})
          </span>
          <span
            v-if="inflight.length === 0"
            class="font-normal text-gray-400"
          >
            · 当前网关无在途阻塞请求
          </span>
        </div>

        <div class="flex items-center gap-2 text-xs">
          <label class="inline-flex items-center gap-1.5 text-gray-600 cursor-pointer select-none">
            <input
              v-model="autoRefresh"
              type="checkbox"
              class="rounded accent-emerald-600"
            >
            <span>6s 自动刷新</span>
          </label>
          <button
            type="button"
            class="p-1.5 rounded-lg hover:bg-black/5 text-gray-500 cursor-pointer"
            title="立即刷新"
            @click="fetchCalls"
          >
            <RefreshCw
              class="w-3.5 h-3.5"
              :class="{ 'animate-spin text-brand-600': loading }"
            />
          </button>
        </div>
      </div>

      <!-- Active Inflight Pills -->
      <div
        v-if="inflight.length > 0"
        class="flex flex-wrap gap-2 pt-2.5"
      >
        <div
          v-for="act in inflight"
          :key="act.request_id"
          class="inline-flex items-center gap-2 px-3 py-1.5 rounded-xl border text-xs font-mono"
          :class="
            act.elapsed_ms >= 90000
              ? 'bg-amber-100/90 border-amber-400 text-amber-950 ring-1 ring-amber-400/40'
              : 'bg-white border-emerald-200 text-gray-800'
          "
        >
          <AlertTriangle
            v-if="act.elapsed_ms >= 90000"
            class="w-3.5 h-3.5 text-amber-600 shrink-0 animate-bounce"
          />
          <span class="font-sans font-bold">
            {{ privacyStore.maskPlayerName(act.caller, act.discord_id) }}
          </span>
          <span class="text-gray-400">→</span>
          <span class="text-brand-700 font-semibold">{{ act.model }}</span>
          <span class="px-1.5 py-0.2 rounded bg-gray-100 text-gray-600 text-[10px]">
            {{ act.channel.toUpperCase() }}·{{
              privacyStore.maskAccountName(act.account_name || act.account_id, undefined, act.account_id, act.channel)
            }}
          </span>
          <span class="text-[11px] text-gray-500">{{ act.stage }}</span>
          <strong
            class="tabular-nums"
            :class="act.elapsed_ms >= 90000 ? 'text-amber-800 font-extrabold' : 'text-emerald-700'"
          >
            {{ (act.elapsed_ms / 1000).toFixed(1) }}s
          </strong>
        </div>
      </div>
    </div>

    <!-- 2. 多维交叉筛选工具栏 + 视图切换 + 一键故障时段补偿 -->
    <div class="bg-white border border-gray-200/85 rounded-2xl p-4 shadow-xs space-y-3">
      <!-- Top Row: View Mode Switcher + Time Window + Batch Compensation -->
      <div class="flex flex-col xl:flex-row xl:items-center justify-between gap-3">
        <div class="flex flex-wrap items-center gap-2">
          <!-- [时间流水视图] ⇄ [按玩家折叠聚合视图] -->
          <div class="inline-flex p-1 bg-gray-100 rounded-xl border border-gray-200/70">
            <button
              type="button"
              class="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold transition-all cursor-pointer"
              :class="
                filters.groupBy === 'none'
                  ? 'bg-white text-brand-700 shadow-2xs ring-1 ring-gray-200/70'
                  : 'text-gray-600 hover:text-gray-900'
              "
              @click="filters.groupBy = 'none'"
            >
              <List class="w-3.5 h-3.5" />
              <span>时间流水视图</span>
            </button>
            <button
              type="button"
              class="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-lg text-xs font-semibold transition-all cursor-pointer"
              :class="
                filters.groupBy === 'player'
                  ? 'bg-white text-brand-700 shadow-2xs ring-1 ring-gray-200/70'
                  : 'text-gray-600 hover:text-gray-900'
              "
              @click="filters.groupBy = 'player'"
            >
              <Layers class="w-3.5 h-3.5" />
              <span>按玩家折叠聚合</span>
            </button>
          </div>

          <!-- Time Window Pills -->
          <div class="inline-flex flex-wrap p-1 bg-gray-100 rounded-xl border border-gray-200/70 gap-0.5">
            <button
              v-for="w in windowOptions"
              :key="w.key"
              type="button"
              class="px-2.5 py-1 rounded-lg text-xs font-medium transition-colors cursor-pointer"
              :class="
                filters.window === w.key
                  ? 'bg-white text-gray-900 font-semibold shadow-2xs'
                  : 'text-gray-500 hover:text-gray-800'
              "
              @click="filters.window = w.key"
            >
              {{ w.label }}
            </button>
          </div>
        </div>

        <!-- One-Click Batch Fault Window Compensation -->
        <Button
          variant="secondary"
          size="sm"
          class="border-amber-300 bg-amber-50/60 hover:bg-amber-100/70 text-amber-900 self-start xl:self-auto"
          @click="jumpToBatchFaultCompensation"
        >
          <Zap class="w-3.5 h-3.5 text-amber-600" />
          <span>⚡ 按当前筛选故障时段批量补偿</span>
        </Button>
      </div>

      <!-- Second Row: Fine-grained Filters -->
      <div class="grid grid-cols-2 sm:grid-cols-3 lg:grid-cols-6 gap-2.5 text-xs">
        <select
          v-model="filters.channel"
          class="px-3 py-1.5 bg-gray-50 border border-gray-200 rounded-xl focus:bg-white focus:outline-none focus:border-brand-500"
        >
          <option value="">
            全部渠道
          </option>
          <option value="pg">
            仅 PG 号池
          </option>
          <option value="ge">
            仅 GE (:8800)
          </option>
          <option value="ext">
            仅外部捐赠
          </option>
        </select>

        <select
          v-model="filters.status"
          class="px-3 py-1.5 bg-gray-50 border border-gray-200 rounded-xl focus:bg-white focus:outline-none focus:border-brand-500"
        >
          <option value="">
            状态: 全部
          </option>
          <option value="ok">
            成功 (ok)
          </option>
          <option value="error">
            报错 (error)
          </option>
          <option value="aborted">
            客户端断流 (499)
          </option>
          <option value="rejected">
            准入拒绝 (401/403/429)
          </option>
        </select>

        <select
          v-model="filters.settlement"
          class="px-3 py-1.5 bg-gray-50 border border-gray-200 rounded-xl focus:bg-white focus:outline-none focus:border-brand-500"
        >
          <option value="">
            结算: 全部
          </option>
          <option value="charged">
            实扣额度 (-1)
          </option>
          <option value="free">
            故障免扣 / 跳过 (0)
          </option>
        </select>

        <div class="relative">
          <Search class="w-3.5 h-3.5 text-gray-400 absolute left-2.5 top-1/2 -translate-y-1/2 pointer-events-none" />
          <input
            v-model="filters.caller"
            type="search"
            placeholder="玩家昵称 / Discord ID"
            class="w-full pl-8 pr-2.5 py-1.5 bg-gray-50 border border-gray-200 rounded-xl focus:bg-white focus:outline-none focus:border-brand-500"
          >
        </div>

        <input
          v-model="filters.model"
          type="search"
          placeholder="模型关键词 (如 carbon)"
          class="px-3 py-1.5 font-mono bg-gray-50 border border-gray-200 rounded-xl focus:bg-white focus:outline-none focus:border-brand-500"
        >

        <input
          v-model="filters.accountId"
          type="search"
          placeholder="上游号位 (如 PG-01)"
          class="px-3 py-1.5 font-mono bg-gray-50 border border-gray-200 rounded-xl focus:bg-white focus:outline-none focus:border-brand-500"
        >
      </div>
    </div>

    <!-- 3A. 按玩家折叠聚合视图 -->
    <div
      v-if="filters.groupBy === 'player'"
      class="bg-white border border-gray-200/85 rounded-2xl shadow-xs overflow-hidden"
    >
      <div
        v-if="!loading && playerGroups.length === 0"
        class="py-14 text-center text-xs text-gray-400"
      >
        当前筛选条件下暂无玩家调用聚合数据
      </div>

      <div
        v-else
        class="overflow-x-auto"
      >
        <table class="w-full text-left border-collapse text-xs">
          <thead>
            <tr class="bg-gray-50/85 border-b border-gray-100 text-[11px] font-semibold text-gray-500">
              <th class="py-3 px-4">
                玩家昵称
              </th>
              <th class="py-3 px-3 text-right">
                总请求
              </th>
              <th class="py-3 px-3 text-right">
                成功
              </th>
              <th class="py-3 px-3 text-right">
                报错/中断
              </th>
              <th class="py-3 px-3 text-right">
                实扣额度
              </th>
              <th class="py-3 px-3 text-right">
                免扣保护
              </th>
              <th class="py-3 px-3 text-right">
                总 Tokens
              </th>
              <th class="py-3 px-3">
                最近调用
              </th>
              <th class="py-3 px-4 text-right">
                操作
              </th>
            </tr>
          </thead>
          <tbody class="divide-y divide-gray-100 font-mono">
            <tr
              v-for="pg in playerGroups"
              :key="pg.discord_id || pg.caller"
              class="hover:bg-gray-50/70"
            >
              <td
                class="py-3 px-4 font-sans font-bold text-gray-900 cursor-pointer hover:text-brand-600"
                @click="openPlayerInspect(pg.discord_id, pg.caller)"
              >
                {{ privacyStore.maskPlayerName(pg.caller, pg.discord_id) }}
              </td>
              <td class="py-3 px-3 text-right font-bold text-gray-900 tabular-nums">
                {{ pg.requests }}
              </td>
              <td class="py-3 px-3 text-right text-emerald-700 tabular-nums">
                {{ pg.ok_count }}
              </td>
              <td class="py-3 px-3 text-right tabular-nums">
                <span :class="pg.error_count > 0 ? 'text-rose-600 font-bold' : 'text-gray-400'">
                  {{ pg.error_count }}
                </span>
              </td>
              <td class="py-3 px-3 text-right text-orange-700 font-semibold tabular-nums">
                -{{ pg.charged_count }}
              </td>
              <td class="py-3 px-3 text-right text-gray-500 tabular-nums">
                {{ pg.free_count }}
              </td>
              <td class="py-3 px-3 text-right text-gray-700 tabular-nums">
                {{ formatTokenCount(pg.total_tokens) }}
              </td>
              <td class="py-3 px-3 text-gray-500">
                {{ formatBeijingTime(pg.last_call_at, { withSeconds: true }) }}
              </td>
              <td class="py-3 px-4 text-right font-sans">
                <div class="inline-flex items-center gap-1.5">
                  <Button
                    variant="secondary"
                    size="sm"
                    @click="filterByPlayer(pg.caller, pg.discord_id)"
                  >
                    <span>展开流水</span>
                  </Button>
                  <Button
                    variant="ghost"
                    size="sm"
                    @click="openPlayerInspect(pg.discord_id, pg.caller)"
                  >
                    <span>抽屉 →</span>
                  </Button>
                </div>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- 3B. 时间流水视图（黄金 8 列 + 行展开上游重试轨迹 & 脱敏排障卡） -->
    <div
      v-else
      class="bg-white border border-gray-200/85 rounded-2xl shadow-xs overflow-hidden"
    >
      <div class="overflow-x-auto">
        <table class="w-full text-left border-collapse text-xs">
          <thead>
            <tr class="bg-gray-50/85 border-b border-gray-100 text-[11px] font-semibold text-gray-500 whitespace-nowrap">
              <th class="py-3 px-3 w-7" />
              <th class="py-3 px-3">
                时间 (UTC+8)
              </th>
              <th class="py-3 px-3">
                玩家昵称
              </th>
              <th class="py-3 px-3">
                渠道 · 命中号位
              </th>
              <th class="py-3 px-3">
                请求模型变体
              </th>
              <th class="py-3 px-3">
                HTTP / 状态
              </th>
              <th class="py-3 px-3 text-right">
                首字 / 总耗时
              </th>
              <th class="py-3 px-3 text-right">
                输入 / 思考 / 输出
              </th>
              <th class="py-3 px-4 text-right">
                额度结算
              </th>
            </tr>
          </thead>

          <tbody class="divide-y divide-gray-100 font-mono">
            <tr v-if="!items.length">
              <td
                colspan="9"
                class="py-14 text-center text-gray-400 font-sans"
              >
                {{ loading ? '正在加载统一调用流水…' : '当前筛选条件下暂无调用记录' }}
              </td>
            </tr>

            <template
              v-for="item in items"
              :key="item.request_id"
            >
              <tr
                class="hover:bg-gray-50/75 transition-colors cursor-pointer"
                :class="{ 'bg-rose-50/15': item.status !== 'ok' }"
                @click="toggleExpandCall(item.request_id)"
              >
                <!-- Expand Chevron -->
                <td class="py-2.5 px-3 text-gray-400">
                  <ChevronDown
                    v-if="expandedCallIds.has(item.request_id)"
                    class="w-3.5 h-3.5 text-brand-600"
                  />
                  <ChevronRight
                    v-else
                    class="w-3.5 h-3.5"
                  />
                </td>

                <!-- 1. 时间 -->
                <td class="py-2.5 px-3 text-gray-500 whitespace-nowrap">
                  {{ formatBeijingTime(item.started_at, { withSeconds: true }) }}
                </td>

                <!-- 2. 玩家昵称（点开抽屉或快速过滤） -->
                <td
                  class="py-2.5 px-3 font-sans whitespace-nowrap"
                  @click.stop
                >
                  <div class="inline-flex items-center gap-1.5">
                    <button
                      type="button"
                      class="font-bold text-gray-900 hover:text-brand-600 cursor-pointer"
                      title="点击打开该玩家透视抽屉"
                      @click="openPlayerInspect(item.discord_id, item.caller)"
                    >
                      {{ privacyStore.maskPlayerName(item.caller, item.discord_id) }}
                    </button>
                    <span
                      v-if="item.key_suffix && !privacyStore.screenshotMode"
                      class="text-[10px] font-mono text-gray-400"
                    >
                      ·{{ item.key_suffix }}
                    </span>
                    <button
                      type="button"
                      class="p-0.5 text-gray-300 hover:text-brand-600 cursor-pointer"
                      title="仅筛选该玩家流水"
                      @click="filterByPlayer(item.caller, item.discord_id)"
                    >
                      <Filter class="w-3 h-3" />
                    </button>
                  </div>
                </td>

                <!-- 3. 渠道·号位（多次尝试显示 ↻N 角标） -->
                <td class="py-2.5 px-3 whitespace-nowrap">
                  <div class="inline-flex items-center gap-1.5">
                    <span
                      class="px-1.5 py-0.2 rounded text-[10px] font-bold uppercase"
                      :class="
                        item.channel === 'ge'
                          ? 'bg-blue-50 text-blue-700 border border-blue-200/70'
                          : item.channel === 'ext' ? 'bg-violet-50 text-violet-700 border border-violet-200/70'
                            : 'bg-emerald-50 text-emerald-700 border border-emerald-200/70'
                      "
                    >
                      {{ item.channel === 'ext' ? '外部捐赠' : item.channel }}
                    </span>
                    <span class="text-gray-800">
                      {{
                        privacyStore.maskAccountName(
                          item.account_name || item.account_id,
                          undefined,
                          item.account_id,
                          item.channel
                        )
                      }}
                    </span>
                    <span
                      v-if="item.attempt_count > 1"
                      class="inline-flex items-center gap-0.5 px-1.5 py-0.2 rounded-full bg-amber-100 text-amber-800 text-[10px] font-bold"
                      :title="`网关内部共尝试 ${item.attempt_count} 个号位才完成响应`"
                    >
                      ↻{{ item.attempt_count }}
                    </span>
                  </div>
                </td>

                <!-- 4. 请求模型变体 -->
                <td class="py-2.5 px-3 max-w-[230px]">
                  <div
                    class="truncate text-gray-900 font-semibold"
                    :title="item.requested_model"
                  >
                    {{ item.requested_model }}
                  </div>
                </td>

                <!-- 5. HTTP / 业务状态 -->
                <td class="py-2.5 px-3 whitespace-nowrap font-sans">
                  <Badge
                    size="sm"
                    :variant="statusBadgeMeta(item).variant"
                  >
                    {{ statusBadgeMeta(item).text }}
                  </Badge>
                </td>

                <!-- 6. 首字 TTFT / 总耗时 -->
                <td class="py-2.5 px-3 text-right tabular-nums whitespace-nowrap">
                  <span class="text-gray-500">{{ formatDurationMs(item.ttft_ms) }}</span>
                  <span class="text-gray-300 mx-1">/</span>
                  <strong class="text-gray-900">{{ formatDurationMs(item.duration_ms) }}</strong>
                </td>

                <!-- 7. 输入 / 思考 / 输出 Tokens -->
                <td
                  class="py-2.5 px-3 text-right tabular-nums whitespace-nowrap"
                  :title="`输入 ${item.prompt_tokens.toLocaleString()} / 思考 ${item.reasoning_tokens.toLocaleString()} / 输出 ${item.completion_tokens.toLocaleString()} (总计 ${item.total_tokens.toLocaleString()})`"
                >
                  <span class="text-gray-700">{{ formatTokenCount(item.prompt_tokens) }}</span>
                  <span class="text-gray-300 mx-0.5">/</span>
                  <span class="text-purple-600">{{ formatTokenCount(item.reasoning_tokens) }}</span>
                  <span class="text-gray-300 mx-0.5">/</span>
                  <span class="text-emerald-700">{{ formatTokenCount(item.completion_tokens) }}</span>
                </td>

                <!-- 8. 醒目额度结算标签 -->
                <td class="py-2.5 px-4 text-right whitespace-nowrap font-sans">
                  <span
                    class="inline-flex items-center px-2.5 py-0.5 rounded-full text-[11px] border"
                    :class="settlementPillClass(item)"
                    :title="item.grant_title ? `扣减包: ${item.grant_title}` : item.settlement_status"
                  >
                    {{ item.settlement_label }}
                  </span>
                </td>
              </tr>

              <!-- Expanded Row: Upstream Retry Trajectory + Copy Desensitized Card + Linked Failure Slot -->
              <tr
                v-if="expandedCallIds.has(item.request_id)"
                class="bg-gray-50/80 font-sans"
              >
                <td
                  colspan="9"
                  class="px-6 py-4 space-y-3"
                >
                  <div class="flex flex-col lg:flex-row lg:items-center justify-between gap-3">
                    <!-- Upstream Retry Trajectory Chain -->
                    <div class="space-y-1.5">
                      <div class="text-[11px] font-bold text-gray-600 flex items-center gap-1.5">
                        <RotateCw class="w-3.5 h-3.5 text-brand-600" />
                        <span>上游调度与重试轨迹（共 {{ item.attempt_count || item.attempts?.length || 1 }} 次尝试）</span>
                      </div>

                      <div
                        v-if="item.attempts && item.attempts.length > 0"
                        class="flex flex-wrap items-center gap-2"
                      >
                        <template
                          v-for="(att, idx) in item.attempts"
                          :key="att.seq"
                        >
                          <div
                            class="px-2.5 py-1.5 rounded-xl border text-xs font-mono flex items-center gap-2"
                            :class="
                              att.http_status >= 200 && att.http_status < 300
                                ? 'bg-emerald-50/80 border-emerald-200 text-emerald-900'
                                : 'bg-rose-50/80 border-rose-200 text-rose-900'
                            "
                          >
                            <span class="text-[10px] opacity-60">#{{ att.seq }}</span>
                            <strong>
                              {{
                                privacyStore.maskAccountName(
                                  att.account_name || att.account_id,
                                  undefined,
                                  att.account_id,
                                  item.channel
                                )
                              }}
                            </strong>
                            <span
                              class="px-1.5 py-0.2 rounded text-[10px] font-bold"
                              :class="
                                att.http_status >= 200 && att.http_status < 300
                                  ? 'bg-emerald-200/70 text-emerald-900'
                                  : 'bg-rose-200/70 text-rose-900'
                              "
                            >
                              HTTP {{ att.http_status }}
                            </span>
                            <span class="text-[11px] opacity-75">{{ formatDurationMs(att.duration_ms) }}</span>
                            <span
                              v-if="att.error_message"
                              class="font-sans text-[11px] text-rose-700 max-w-[240px] truncate"
                              :title="privacyStore.sanitizeText(att.error_message)"
                            >
                              {{ privacyStore.sanitizeText(att.error_message) }}
                            </span>
                          </div>
                          <ArrowRight
                            v-if="idx < item.attempts.length - 1"
                            class="w-3.5 h-3.5 text-gray-400"
                          />
                        </template>
                      </div>
                      <div
                        v-else
                        class="text-xs text-gray-500 font-mono"
                      >
                        单次直达 {{
                          privacyStore.maskAccountName(
                            item.account_name || item.account_id,
                            undefined,
                            item.account_id,
                            item.channel
                          )
                        }} · HTTP {{ item.http_status }} ({{ formatDurationMs(item.duration_ms) }})
                      </div>
                    </div>

                    <!-- Right Actions: Copy Desensitized Diag Card + Failure Slot -->
                    <div class="flex items-center gap-2 flex-wrap shrink-0">
                      <Button
                        v-if="item.failure_slot_id"
                        variant="outline"
                        size="sm"
                        :loading="loadingSlotId === item.failure_slot_id"
                        @click="loadLinkedFailureSlot(item.failure_slot_id)"
                      >
                        <FileWarning class="w-3.5 h-3.5 text-rose-600" />
                        <span>查看失败槽元数据</span>
                      </Button>

                      <Button
                        variant="primary"
                        size="sm"
                        @click="
                          copy(
                            buildDesensitizedDiagCard(item),
                            `diag:${item.request_id}`,
                            privacyStore.screenshotMode
                              ? '已复制全脱敏排障卡（玩家名与号位均已打码）'
                              : '已复制排障诊断卡（可直接粘贴回复 Discord 群友）'
                          )
                        "
                      >
                        <Check
                          v-if="copied === `diag:${item.request_id}`"
                          class="w-3.5 h-3.5"
                        />
                        <Copy
                          v-else
                          class="w-3.5 h-3.5"
                        />
                        <span>复制脱敏排障卡</span>
                      </Button>
                    </div>
                  </div>

                  <!-- Meta Details Row -->
                  <div class="flex flex-wrap items-center gap-x-4 gap-y-1 text-[11px] font-mono text-gray-500 pt-1 border-t border-gray-200/70">
                    <span>ReqID: {{ item.request_id }}</span>
                    <span>协议: {{ item.protocol }} ({{ item.stream ? 'stream' : 'non-stream' }})</span>
                    <span>基座: {{ item.base_model }}</span>
                    <span v-if="item.grant_title">命中额度包: {{ item.grant_title }} ({{ item.grant_id }})</span>
                    <span
                      v-if="item.error_message"
                      class="text-rose-600 font-sans"
                    >
                      错误原因: {{ privacyStore.sanitizeText(item.error_message) }}
                    </span>
                  </div>

                  <!-- Linked Failure Slot Metadata Box -->
                  <div
                    v-if="item.failure_slot_id && slotDetailCache[item.failure_slot_id]"
                    class="p-3 rounded-xl bg-white border border-rose-200 text-xs font-mono space-y-1"
                  >
                    <div class="font-sans font-bold text-rose-800">
                      失败槽结构摘要 ({{ item.failure_slot_id }})
                    </div>
                    <div class="text-gray-700">
                      消息楼层: {{ slotDetailCache[item.failure_slot_id].inspection?.message_topology?.message_count ?? '-' }} 层 ·
                      字符数: {{ slotDetailCache[item.failure_slot_id].inspection?.message_topology?.text_chars?.toLocaleString() ?? '-' }} ·
                      图片数: {{ slotDetailCache[item.failure_slot_id].inspection?.message_topology?.image_count ?? 0 }} ·
                      识别预设: {{ (slotDetailCache[item.failure_slot_id].inspection?.message_topology?.detected_markers || []).join(', ') || '无' }}
                    </div>
                    <div
                      v-if="slotDetailCache[item.failure_slot_id].error_context?.upstream_body"
                      class="text-rose-700 break-all"
                    >
                      上游报文: {{ privacyStore.sanitizeText(slotDetailCache[item.failure_slot_id].error_context?.upstream_body) }}
                    </div>
                  </div>
                </td>
              </tr>
            </template>
          </tbody>
        </table>
      </div>

      <!-- Pagination -->
      <div
        v-if="total > pageSize"
        class="px-5 py-3 border-t border-gray-100 bg-gray-50/50 flex items-center justify-between text-xs text-gray-500"
      >
        <span>
          共 <strong class="text-gray-900">{{ total }}</strong> 条记录 · 第 {{ currentPage }} / {{ totalPages }} 页
        </span>
        <div class="flex items-center gap-1.5">
          <Button
            variant="secondary"
            size="sm"
            :disabled="currentPage <= 1"
            @click="currentPage--; fetchCalls()"
          >
            <ChevronLeft class="w-3.5 h-3.5" />
            <span>上一页</span>
          </Button>
          <Button
            variant="secondary"
            size="sm"
            :disabled="currentPage >= totalPages"
            @click="currentPage++; fetchCalls()"
          >
            <span>下一页</span>
            <ChevronRight class="w-3.5 h-3.5" />
          </Button>
        </div>
      </div>
    </div>

    <!-- Player Inspection Drawer -->
    <PlayerDrawer
      v-model="drawerOpen"
      :player-id="drawerPlayerId"
    />
  </div>
</template>
