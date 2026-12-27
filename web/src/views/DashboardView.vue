<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import { distributionApi } from '@/api/distribution.ts'
import type {
  OverviewHourlyPoint,
  OverviewResponse,
  OverviewWindow,
} from '@/types/distribution.ts'
import { useCapacityStore } from '@/stores/capacity.ts'
import { usePrivacyStore } from '@/stores/privacy.ts'
import { usePolling } from '@/composables/usePolling.ts'
import { formatBeijingTime } from '@/utils/beijingTime.ts'
import { formatLargeTokens, shortModelTag } from '@/utils/modelNames.ts'
import StatCard from '@/components/ui/StatCard.vue'
import Badge from '@/components/ui/Badge.vue'
import PlayerDrawer from '@/components/players/PlayerDrawer.vue'
import {
  Activity,
  AlertTriangle,
  ArrowRight,
  BarChart3,
  CheckCircle2,
  Coins,
  Gift,
  ShieldCheck,
  Sparkles,
  Users,
  Zap,
} from 'lucide-vue-next'

const router = useRouter()
const capacityStore = useCapacityStore()
const privacyStore = usePrivacyStore()

const activeWindow = ref<OverviewWindow>('quota_day')
const overview = ref<OverviewResponse | null>(null)
const loading = ref(false)

// 玩家抽屉联动
const drawerOpen = ref(false)
const drawerPlayerId = ref<string | null>(null)

const windowOptions: Array<{ key: OverviewWindow; label: string }> = [
  { key: 'quota_day', label: '各渠道配额日' },
  { key: 'bjt_day', label: '北京自然日' },
  { key: '1h', label: '近 1h' },
  { key: '24h', label: '近 24h' },
  { key: '7d', label: '近 7d' },
]

async function fetchOverview() {
  loading.value = true
  try {
    overview.value = await distributionApi.getOverview(activeWindow.value)
  } catch (err) {
    console.debug('[DashboardView] getOverview error:', err)
  } finally {
    loading.value = false
  }
}

function selectWindow(win: OverviewWindow) {
  if (activeWindow.value === win) return
  activeWindow.value = win
  void fetchOverview()
}

usePolling(
  async () => {
    await Promise.allSettled([fetchOverview(), capacityStore.fetchCapacity()])
  },
  10000,
  { key: 'dashboard_overview_poll' }
)

function onGlobalRefresh() {
  void fetchOverview()
}

onMounted(() => {
  window.addEventListener('asp:global-refresh', onGlobalRefresh)
})

onUnmounted(() => {
  window.removeEventListener('asp:global-refresh', onGlobalRefresh)
})

const kpis = computed(() => overview.value?.kpis)

const successRateText = computed(() => {
  if (!kpis.value || kpis.value.total_requests === 0) return '100.0%'
  return `${((kpis.value.success_rate || 0) * 100).toFixed(1)}%`
})

const successRateColor = computed<'green' | 'amber' | 'red' | 'default'>(() => {
  if (!kpis.value || kpis.value.total_requests === 0) return 'default'
  const r = kpis.value.success_rate || 0
  if (r >= 0.92) return 'green'
  if (r >= 0.8) return 'amber'
  return 'red'
})

function formatUsd(val: number): string {
  if (!Number.isFinite(val) || val <= 0) return '$0.00'
  if (val < 0.0001) return '<$0.0001'
  if (val < 1) return `$${val.toFixed(4)}`
  return `$${val.toLocaleString('en-US', {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })}`
}

const equivalentCostText = computed(() =>
  formatUsd(kpis.value?.equivalent_cost_usd ?? 0)
)

const equivalentCostSubText = computed(() => {
  const charged = (kpis.value?.charged_quota_total ?? 0).toLocaleString()
  return `实扣 ${charged} 次`
})

const equivalentCostTooltip = computed(() => {
  const k = kpis.value
  if (!k) return '按官方 API 输入 / >200K 长上下文 / 缓存命中 / 输出（含思考）分档折算'
  const pg = formatUsd(k.pg_cost_usd ?? 0)
  const ge = formatUsd(k.ge_cost_usd ?? 0)
  const ext = formatUsd(k.ext_cost_usd ?? 0)
  const ok = k.success_requests || 0
  const avg = ok > 0 ? formatUsd((k.equivalent_cost_usd ?? 0) / ok) : '$0.00'
  return `PG ${pg} · GE ${ge} · 外部 ${ext} ｜ 均 ${avg}/成功次 · 实扣 ${(k.charged_quota_total ?? 0).toLocaleString()} 次 · 免扣 ${k.free_fault_total ?? 0} 次`
})

// 每小时柱状图归一化高度
const maxHourlyTotal = computed(() => {
  const list = overview.value?.hourly_series || []
  let max = 1
  for (const pt of list) {
    const sum = (pt.pg_ok || 0) + (pt.ge_ok || 0) + (pt.ext_ok || 0) + (pt.errors || 0)
    if (sum > max) max = sum
  }
  return max
})

function barSegments(pt: OverviewHourlyPoint) {
  const max = maxHourlyTotal.value
  const pgH = Math.max(0, ((pt.pg_ok || 0) / max) * 100)
  const geH = Math.max(0, ((pt.ge_ok || 0) / max) * 100)
  const errH = Math.max(0, ((pt.errors || 0) / max) * 100)
  const extH = Math.max(0, ((pt.ext_ok || 0) / max) * 100)
  return { pgH, geH, extH, errH }
}

// 重点模型算力余量（前 6 个重点 PG 模型 + GE 共享池）
const featuredCapacityModels = computed(() => {
  const all = capacityStore.snapshot?.models || []
  const pg = all.filter((m) => m.channel === 'pg').slice(0, 6)
  const ge = all.find((m) => m.channel === 'ge')
  return ge ? [...pg, ge] : pg
})

function openPlayerInspect(playerId: string | null | undefined) {
  if (!playerId) return
  drawerPlayerId.value = playerId
  drawerOpen.value = true
}
</script>

<template>
  <div class="space-y-5">
    <!-- 顶部一句话运营摘要横幅 + 时间窗切换胶囊 -->
    <div class="bg-white border border-gray-200/85 rounded-2xl p-4 shadow-xs flex flex-col lg:flex-row lg:items-center justify-between gap-3">
      <div class="flex items-center gap-2.5 min-w-0">
        <div class="w-8 h-8 rounded-xl bg-emerald-50 border border-emerald-200/70 text-emerald-600 flex items-center justify-center shrink-0">
          <Sparkles class="w-4 h-4" />
        </div>
        <div class="min-w-0">
          <div class="text-xs sm:text-sm font-bold text-gray-900 leading-snug">
            {{
              privacyStore.sanitizeText(
                overview?.headline || '正在同步 PG 号池与同机 GE (:8800) 实时算力及统一调用账本…'
              )
            }}
          </div>
          <div class="text-[11px] text-gray-400 font-mono mt-0.5">
            统计区间:
            {{
              overview
                ? `${formatBeijingTime(overview.window_start)} ~ ${formatBeijingTime(overview.window_end)} (UTC+8)`
                : '加载中…'
            }}
          </div>
        </div>
      </div>

      <!-- Window Switcher Pills -->
      <div class="inline-flex flex-wrap p-1 bg-gray-100 rounded-xl border border-gray-200/70 gap-0.5 shrink-0 self-start lg:self-auto">
        <button
          v-for="opt in windowOptions"
          :key="opt.key"
          type="button"
          class="px-3 py-1.5 rounded-lg text-xs font-semibold transition-all cursor-pointer"
          :class="
            activeWindow === opt.key
              ? 'bg-white text-brand-700 shadow-2xs ring-1 ring-gray-200/70'
              : 'text-gray-600 hover:text-gray-900'
          "
          @click="selectWindow(opt.key)"
        >
          {{ opt.label }}
        </button>
      </div>
    </div>

    <!-- 5 张 PG + GE 合并核心 KPI 卡 -->
    <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-5 gap-4">
      <StatCard
        label="玩家总请求"
        :value="(kpis?.total_requests ?? 0).toLocaleString()"
        :sub-value="`PG ${kpis?.pg_requests ?? 0} · GE ${kpis?.ge_requests ?? 0} · 外部 ${kpis?.ext_requests ?? 0}`"
        color="default"
      >
        <template #icon>
          <Activity class="w-4 h-4 text-blue-600" />
        </template>
      </StatCard>

      <StatCard
        label="业务成功率"
        :value="successRateText"
        :sub-value="`成功 ${kpis?.success_requests ?? 0} / 错 ${kpis?.error_requests ?? 0}`"
        :color="successRateColor"
      >
        <template #icon>
          <ShieldCheck class="w-4 h-4 text-emerald-600" />
        </template>
      </StatCard>

      <StatCard
        label="活跃玩家"
        :value="(kpis?.active_players ?? 0).toLocaleString()"
        :sub-value="`Token ${formatLargeTokens(kpis?.total_tokens ?? 0)}`"
        color="blue"
      >
        <template #icon>
          <Users class="w-4 h-4 text-indigo-600" />
        </template>
      </StatCard>

      <StatCard
        label="等价 API 价值"
        :value="equivalentCostText"
        :sub-value="equivalentCostSubText"
        :title="equivalentCostTooltip"
        color="amber"
      >
        <template #icon>
          <Coins class="w-4 h-4 text-amber-600" />
        </template>
      </StatCard>

      <div
        class="cursor-pointer"
        @click="router.push('/calls')"
      >
        <StatCard
          label="当前实时在途"
          :value="kpis?.inflight_total ?? capacityStore.inflightTotal"
          :sub-value="`PG ${capacityStore.snapshot?.pg_inflight ?? 0} · GE ${capacityStore.snapshot?.ge_inflight ?? 0} · 外部 ${capacityStore.snapshot?.ext_inflight ?? 0}`"
          :color="(kpis?.inflight_total ?? capacityStore.inflightTotal) > 0 ? 'green' : 'default'"
        >
          <template #icon>
            <Zap class="w-4 h-4 text-brand-600" />
          </template>
        </StatCard>
      </div>
    </div>

    <!-- 中段双栏：左侧（每小时趋势 + 重点模型余量迷你条） / 右侧（异常告警待办 + 活跃玩家 Top 榜） -->
    <div class="grid grid-cols-1 xl:grid-cols-12 gap-5">
      <!-- Left 7 Cols -->
      <div class="xl:col-span-7 space-y-5">
        <!-- 重点模型算力余量迷你条（点模型直跳 /issuance） -->
        <div class="bg-white border border-gray-200/85 rounded-2xl p-5 shadow-xs space-y-3.5">
          <div class="flex items-center justify-between gap-2">
            <div>
              <h3 class="text-sm font-bold text-gray-900">
                重点模型今日算力余量与可发空间
              </h3>
              <p class="text-[11px] text-gray-400">
                点击任意模型直接跳转「额度发放中心」发奖或直充
              </p>
            </div>
            <button
              type="button"
              class="inline-flex items-center gap-1 text-xs font-semibold text-brand-600 hover:text-brand-700 cursor-pointer"
              @click="router.push('/issuance')"
            >
              <Gift class="w-3.5 h-3.5" />
              <span>前往发放中心</span>
              <ArrowRight class="w-3.5 h-3.5" />
            </button>
          </div>

          <div
            v-if="featuredCapacityModels.length === 0"
            class="py-6 text-center text-xs text-gray-400"
          >
            正在读取模型容量评估快照…
          </div>

          <div
            v-else
            class="grid grid-cols-1 sm:grid-cols-2 gap-3"
          >
            <button
              v-for="m in featuredCapacityModels"
              :key="`${m.channel}:${m.model}`"
              type="button"
              class="p-3 rounded-xl border border-gray-200/80 hover:border-brand-300 bg-gray-50/40 hover:bg-brand-50/30 text-left transition-all cursor-pointer space-y-2"
              @click="router.push({ path: '/issuance', query: { model: m.model } })"
            >
              <div class="flex items-center justify-between gap-2">
                <div class="flex items-center gap-1.5 min-w-0">
                  <span
                    class="w-2 h-2 rounded-full shrink-0"
                    :class="{
                      'bg-emerald-500': m.evaluation.verdict === 'green',
                      'bg-amber-500': m.evaluation.verdict === 'yellow',
                      'bg-rose-500': m.evaluation.verdict === 'red',
                    }"
                  />
                  <span class="text-xs font-bold text-gray-900 truncate">
                    {{ shortModelTag(m.model) }}
                  </span>
                  <span class="text-[11px] font-mono text-gray-400 truncate">
                    {{ m.channel === 'pg' ? `${m.supply.accounts_healthy}/${m.supply.accounts_total}号` : '共享池' }}
                  </span>
                </div>

                <span
                  class="text-xs font-mono font-bold tabular-nums shrink-0"
                  :class="m.evaluation.safe_to_issue < 0 ? 'text-rose-600' : 'text-emerald-700'"
                >
                  可发 {{ m.evaluation.safe_to_issue }}
                </span>
              </div>

              <!-- Mini Progress Bar -->
              <div class="h-1.5 bg-gray-200/80 rounded-full overflow-hidden">
                <div
                  class="h-full rounded-full transition-all"
                  :class="{
                    'bg-brand-500': m.evaluation.verdict === 'green',
                    'bg-amber-500': m.evaluation.verdict === 'yellow',
                    'bg-rose-500': m.evaluation.verdict === 'red',
                  }"
                  :style="{
                    width: `${Math.min(100, Math.round((m.evaluation.full_utilization_ratio || 0) * 100))}%`,
                  }"
                />
              </div>

              <div class="flex items-center justify-between text-[10px] font-mono text-gray-500">
                <span>等效余 {{ m.supply.effective_remaining }} 次</span>
                <span>
                  未用承诺 {{ m.liabilities.outstanding_total }} ·
                  {{ m.channel === 'ge' ? 'GE' : m.supply.bottleneck === 'tokens' ? '瓶颈:Tok' : '瓶颈:次' }}
                </span>
              </div>
            </button>
          </div>
        </div>

        <!-- 每小时 PG / GE / 报错 柱状趋势图 -->
        <div class="bg-white border border-gray-200/85 rounded-2xl p-5 shadow-xs space-y-4">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <div class="flex items-center gap-2">
              <BarChart3 class="w-4 h-4 text-brand-600" />
              <h3 class="text-sm font-bold text-gray-900">
                每小时请求与报错趋势
              </h3>
            </div>

            <div class="flex items-center gap-3 text-[11px] text-gray-500">
              <span class="inline-flex items-center gap-1">
                <span class="w-2.5 h-2.5 rounded-xs bg-brand-500" /> PG 成功
              </span>
              <span class="inline-flex items-center gap-1">
                <span class="w-2.5 h-2.5 rounded-xs bg-blue-500" /> GE 成功
              </span>
              <span class="inline-flex items-center gap-1">
                <span class="w-2.5 h-2.5 rounded-xs bg-violet-500" /> 外部成功
              </span>
              <span class="inline-flex items-center gap-1">
                <span class="w-2.5 h-2.5 rounded-xs bg-rose-400" /> 报错
              </span>
            </div>
          </div>

          <div
            v-if="!overview?.hourly_series?.length"
            class="py-10 text-center text-xs text-gray-400"
          >
            {{ loading ? '正在加载分时趋势…' : '当前时间窗暂无分时调用记录' }}
          </div>

          <div
            v-else
            class="pt-2 overflow-x-auto"
          >
            <div class="min-w-[420px] h-40 flex items-end gap-1.5 px-1 border-b border-gray-100 pb-1">
              <div
                v-for="pt in overview.hourly_series"
                :key="pt.hour_ts"
                class="flex-1 min-w-[14px] h-full flex flex-col justify-end items-center group relative"
                :title="`${pt.label} · PG成功 ${pt.pg_ok} · GE成功 ${pt.ge_ok} · 外部成功 ${pt.ext_ok || 0} · 报错 ${pt.errors}`"
              >
                <div class="w-full max-w-[22px] h-full flex flex-col justify-end rounded-t overflow-hidden">
                  <div
                    v-if="pt.errors > 0"
                    class="w-full bg-rose-400 transition-all"
                    :style="{ height: `${barSegments(pt).errH}%` }"
                  />
                  <div
                    v-if="pt.ext_ok > 0"
                    class="w-full bg-violet-500 transition-all"
                    :style="{ height: `${barSegments(pt).extH}%` }"
                  />
                  <div
                    v-if="pt.ge_ok > 0"
                    class="w-full bg-blue-500 transition-all"
                    :style="{ height: `${barSegments(pt).geH}%` }"
                  />
                  <div
                    v-if="pt.pg_ok > 0"
                    class="w-full bg-brand-500 transition-all"
                    :style="{ height: `${barSegments(pt).pgH}%` }"
                  />
                </div>
              </div>
            </div>
            <div class="min-w-[420px] flex justify-between text-[10px] font-mono text-gray-400 pt-1.5 px-1">
              <span>{{ overview.hourly_series[0]?.label }}</span>
              <span v-if="overview.hourly_series.length > 4">
                {{ overview.hourly_series[Math.floor(overview.hourly_series.length / 2)]?.label }}
              </span>
              <span>{{ overview.hourly_series[overview.hourly_series.length - 1]?.label }}</span>
            </div>
          </div>
        </div>
      </div>

      <!-- Right 5 Cols -->
      <div class="xl:col-span-5 space-y-5">
        <!-- 异常告警待办 -->
        <div class="bg-white border border-gray-200/85 rounded-2xl p-5 shadow-xs space-y-3">
          <div class="flex items-center justify-between">
            <h3 class="text-sm font-bold text-gray-900">
              待处理异常告警
            </h3>
            <Badge
              size="sm"
              :variant="overview?.alerts?.length ? 'amber' : 'green'"
            >
              {{ overview?.alerts?.length ? `${overview.alerts.length} 项待关注` : '全部正常' }}
            </Badge>
          </div>

          <div
            v-if="!overview?.alerts?.length"
            class="p-3.5 rounded-xl bg-emerald-50/60 border border-emerald-200/70 text-xs text-emerald-800 flex items-center gap-2"
          >
            <CheckCircle2 class="w-4 h-4 text-emerald-600 shrink-0" />
            <span>当前 PG 号池与同机 GE 均无异常锁定或库存缺口告警。</span>
          </div>

          <div
            v-else
            class="space-y-2"
          >
            <button
              v-for="(al, idx) in overview.alerts"
              :key="`${al.code}:${idx}`"
              type="button"
              class="w-full p-3 rounded-xl border text-left text-xs flex items-start justify-between gap-2 transition-colors cursor-pointer"
              :class="
                al.level === 'error'
                  ? 'bg-rose-50/70 border-rose-200 text-rose-900 hover:bg-rose-50'
                  : 'bg-amber-50/70 border-amber-200 text-amber-900 hover:bg-amber-50'
              "
              @click="al.target_route && router.push(al.target_route)"
            >
              <div class="flex items-start gap-2">
                <AlertTriangle
                  class="w-4 h-4 shrink-0 mt-0.5"
                  :class="al.level === 'error' ? 'text-rose-600' : 'text-amber-600'"
                />
                <span class="leading-relaxed font-medium">
                  {{ privacyStore.sanitizeText(al.message) }}
                </span>
              </div>
              <ArrowRight class="w-3.5 h-3.5 shrink-0 mt-0.5 opacity-60" />
            </button>
          </div>
        </div>

        <!-- 活跃玩家 Top 榜 -->
        <div class="bg-white border border-gray-200/85 rounded-2xl p-5 shadow-xs space-y-3">
          <div class="flex items-center justify-between">
            <h3 class="text-sm font-bold text-gray-900">
              活跃玩家 Top 榜
            </h3>
            <button
              type="button"
              class="text-xs font-semibold text-brand-600 hover:text-brand-700 cursor-pointer"
              @click="router.push('/players')"
            >
              全部玩家 →
            </button>
          </div>

          <div
            v-if="!overview?.top_players?.length"
            class="py-8 text-center text-xs text-gray-400"
          >
            当前窗口暂无活跃玩家调用
          </div>

          <div
            v-else
            class="divide-y divide-gray-100"
          >
            <div
              v-for="(p, idx) in overview.top_players.slice(0, 8)"
              :key="p.player_id || idx"
              class="py-2.5 flex items-center justify-between gap-2 text-xs hover:bg-gray-50/70 px-2 -mx-2 rounded-lg cursor-pointer"
              @click="openPlayerInspect(p.player_id)"
            >
              <div class="flex items-center gap-2.5 min-w-0">
                <span
                  class="w-5 h-5 rounded-full text-[10px] font-mono font-bold flex items-center justify-center shrink-0"
                  :class="
                    idx === 0
                      ? 'bg-amber-100 text-amber-800'
                      : idx < 3
                        ? 'bg-emerald-50 text-emerald-700'
                        : 'bg-gray-100 text-gray-500'
                  "
                >
                  {{ idx + 1 }}
                </span>
                <span class="font-semibold text-gray-900 truncate">
                  {{ privacyStore.maskPlayerName(p.display_name, p.player_id) }}
                </span>
              </div>

              <div class="flex items-center gap-3 font-mono text-[11px] shrink-0 tabular-nums">
                <span class="text-gray-700">
                  <strong>{{ p.requests }}</strong> 次
                </span>
                <span class="text-orange-600">扣 {{ p.charged }}</span>
                <span
                  v-if="p.errors > 0"
                  class="text-rose-600"
                >错 {{ p.errors }}</span>
                <span class="text-gray-400 hidden sm:inline">
                  {{ formatLargeTokens(p.total_tokens) }}
                </span>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- 底部：最近失败列表 -->
    <div class="bg-white border border-gray-200/85 rounded-2xl shadow-xs overflow-hidden">
      <div class="px-5 py-3.5 border-b border-gray-100 flex items-center justify-between gap-2">
        <h3 class="text-sm font-bold text-gray-900">
          最近失败与免扣保护记录
        </h3>
        <button
          type="button"
          class="text-xs font-semibold text-brand-600 hover:text-brand-700 cursor-pointer"
          @click="router.push({ path: '/calls', query: { status: 'error' } })"
        >
          查看完整报错与批量补偿 →
        </button>
      </div>

      <div
        v-if="!overview?.recent_failures?.length"
        class="py-8 text-center text-xs text-gray-400"
      >
        近期无失败请求记录
      </div>

      <div
        v-else
        class="overflow-x-auto"
      >
        <table class="w-full text-left border-collapse text-xs">
          <thead>
            <tr class="bg-gray-50/80 border-b border-gray-100 text-[11px] font-semibold text-gray-500">
              <th class="py-2.5 px-4">
                时间
              </th>
              <th class="py-2.5 px-3">
                玩家
              </th>
              <th class="py-2.5 px-3">
                渠道 · 号位
              </th>
              <th class="py-2.5 px-3">
                请求模型
              </th>
              <th class="py-2.5 px-3">
                HTTP / 错误摘要
              </th>
              <th class="py-2.5 px-4 text-right">
                额度结算
              </th>
            </tr>
          </thead>
          <tbody class="divide-y divide-gray-100 font-mono">
            <tr
              v-for="f in overview.recent_failures"
              :key="f.request_id"
              class="hover:bg-gray-50/60"
            >
              <td class="py-2.5 px-4 text-gray-500 whitespace-nowrap">
                {{ formatBeijingTime(f.ts, { withSeconds: true }) }}
              </td>
              <td
                class="py-2.5 px-3 font-sans font-semibold text-gray-900 cursor-pointer hover:text-brand-600"
                @click="openPlayerInspect(f.discord_id || f.caller)"
              >
                {{ privacyStore.maskPlayerName(f.caller, f.discord_id) }}
              </td>
              <td class="py-2.5 px-3 whitespace-nowrap">
                <span
                  class="px-1.5 py-0.5 rounded text-[10px] font-bold uppercase mr-1"
                  :class="
                    f.channel === 'ge'
                      ? 'bg-blue-50 text-blue-700'
                      : 'bg-emerald-50 text-emerald-700'
                  "
                >
                  {{ f.channel }}
                </span>
                <span class="text-gray-700">
                  {{
                    privacyStore.maskAccountName(
                      f.account_name || f.account_id,
                      undefined,
                      f.account_id,
                      f.channel
                    )
                  }}
                </span>
              </td>
              <td class="py-2.5 px-3 text-gray-800">
                {{ f.model }}
              </td>
              <td class="py-2.5 px-3">
                <span class="px-1.5 py-0.5 rounded bg-rose-50 text-rose-700 font-bold mr-1.5">
                  {{ f.http_status }}
                </span>
                <span class="font-sans text-gray-600">
                  {{ privacyStore.sanitizeText(f.error_message || 'Upstream Error') }}
                </span>
              </td>
              <td class="py-2.5 px-4 text-right whitespace-nowrap font-sans">
                <span class="px-2 py-0.5 rounded-full bg-gray-100 text-gray-600 border border-gray-200 text-[11px] font-medium">
                  {{ f.settlement_label || '0 故障免扣' }}
                </span>
              </td>
            </tr>
          </tbody>
        </table>
      </div>
    </div>

    <!-- Player Inspection Drawer -->
    <PlayerDrawer
      v-model="drawerOpen"
      :player-id="drawerPlayerId"
      @updated="fetchOverview"
    />
  </div>
</template>
