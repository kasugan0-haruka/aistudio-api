<script setup lang="ts">
import { computed, onMounted, onUnmounted } from 'vue'
import { useRouter } from 'vue-router'
import {
  Activity,
  Clock,
  EyeOff,
  Key,
  Menu,
  RefreshCw,
  Server,
  ShieldCheck,
} from 'lucide-vue-next'
import { useAuthStore } from '@/stores/auth.ts'
import { useCapacityStore } from '@/stores/capacity.ts'
import { usePrivacyStore } from '@/stores/privacy.ts'
import { usePolling } from '@/composables/usePolling.ts'

defineProps<{
  title: string
  refreshing?: boolean
}>()

const emit = defineEmits<{
  toggleSidebar: []
  openTokenModal: []
  refresh: []
}>()

const router = useRouter()
const authStore = useAuthStore()
const capacityStore = useCapacityStore()
const privacyStore = usePrivacyStore()

usePolling(
  async () => {
    await capacityStore.fetchCapacity()
  },
  10000,
  {
    key: 'topbar_global_capacity',
  }
)

function onGlobalRefresh() {
  void capacityStore.fetchCapacity()
}

onMounted(() => {
  window.addEventListener('asp:global-refresh', onGlobalRefresh)
})

onUnmounted(() => {
  window.removeEventListener('asp:global-refresh', onGlobalRefresh)
})

const geStatus = computed(() => capacityStore.snapshot?.ge_status || null)
const pgReset = computed(() => capacityStore.snapshot?.pg_reset || null)

const pgResetModeLabel = computed(() => {
  if (!pgReset.value) return '北京时间 16:00'
  return pgReset.value.mode === 'pacific_midnight' ? '太平洋午夜' : '北京 16:00'
})

function goToCalls() {
  void router.push('/calls')
}
</script>

<template>
  <header class="min-h-16 bg-white/85 backdrop-blur-md border-b border-gray-200/80 px-4 sm:px-6 py-2 flex flex-wrap items-center justify-between gap-2.5 sticky top-0 z-30">
    <!-- Left: Hamburger & Page Title -->
    <div class="flex items-center gap-2.5 min-w-0">
      <button
        type="button"
        class="lg:hidden p-2 rounded-xl text-gray-600 hover:bg-gray-100 transition-colors cursor-pointer"
        @click="emit('toggleSidebar')"
      >
        <Menu class="w-5 h-5" />
      </button>
      <h1 class="text-base sm:text-lg font-bold text-gray-900 tracking-tight truncate">
        {{ title }}
      </h1>
    </div>

    <!-- Right: Global Resident Operational Telemetry + Screenshot Mode -->
    <div class="flex items-center gap-1.5 sm:gap-2 flex-wrap">
      <!-- 1. PG 重置倒计时 -->
      <div
        class="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-xl bg-gray-50 border border-gray-200/80 text-xs text-gray-700"
        :title="`PG 配额日: ${pgReset?.quota_date || '-'} · 重置基准: ${pgResetModeLabel}`"
      >
        <Clock class="w-3.5 h-3.5 text-brand-600 shrink-0" />
        <span class="hidden md:inline text-gray-500">PG 重置</span>
        <span class="md:hidden text-gray-500">PG</span>
        <strong class="font-mono font-bold text-gray-900 tabular-nums">
          {{ capacityStore.pgCountdownText }}
        </strong>
      </div>

      <!-- 2. GE 今日剩余 & 重置倒计时 -->
      <div
        class="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-xl border text-xs transition-colors"
        :class="
          geStatus?.online
            ? 'bg-blue-50/60 border-blue-200/80 text-blue-900'
            : 'bg-gray-50 border-gray-200/80 text-gray-500'
        "
        :title="
          geStatus
            ? `GE (:8800) ${geStatus.online ? '在线' : '离线'} · 今日已答 ${geStatus.answered_today} + 跳过 ${geStatus.skipped_today} = 已耗 ${geStatus.used_today}/${geStatus.quota_daily}`
            : '等待获取 GE (:8800) 实时配额快照'
        "
      >
        <span
          class="w-2 h-2 rounded-full shrink-0"
          :class="
            geStatus?.online
              ? geStatus.remaining_today <= 20
                ? 'bg-amber-500'
                : 'bg-blue-500'
              : 'bg-gray-300'
          "
        />
        <Server class="w-3.5 h-3.5 text-blue-600 shrink-0 hidden sm:inline" />
        <span class="text-blue-700/80 font-medium">GE</span>
        <template v-if="geStatus">
          <strong class="font-mono font-bold tabular-nums">
            {{ geStatus.remaining_today }}/{{ geStatus.quota_daily }}
          </strong>
          <span class="hidden xl:inline text-blue-400">·</span>
          <span class="hidden xl:inline font-mono text-[11px] text-blue-700 tabular-nums">
            {{ capacityStore.geCountdownText }}
          </span>
        </template>
        <span
          v-else
          class="font-mono text-gray-400"
        >--/--</span>
      </div>

      <!-- 3. 当前在途 N（点击直跳 /calls） -->
      <button
        type="button"
        class="inline-flex items-center gap-1.5 px-2.5 py-1.5 rounded-xl border text-xs font-medium transition-all cursor-pointer"
        :class="
          capacityStore.inflightTotal > 0
            ? 'bg-emerald-50 border-emerald-200 text-emerald-800 hover:bg-emerald-100/80 shadow-2xs'
            : 'bg-gray-50 border-gray-200/80 text-gray-600 hover:bg-gray-100'
        "
        :title="`点击查看实时在途与调用流水（PG 在途 ${capacityStore.snapshot?.pg_inflight ?? 0} · GE 在途 ${capacityStore.snapshot?.ge_inflight ?? 0}）`"
        @click="goToCalls"
      >
        <Activity
          class="w-3.5 h-3.5 shrink-0"
          :class="capacityStore.inflightTotal > 0 ? 'text-emerald-600 animate-pulse' : 'text-gray-400'"
        />
        <span class="hidden sm:inline">在途</span>
        <strong class="font-mono font-bold tabular-nums">
          {{ capacityStore.inflightTotal }}
        </strong>
      </button>

      <!-- 4. 🙈 截图模式全局开关（持久化 localStorage） -->
      <button
        type="button"
        role="switch"
        :aria-checked="privacyStore.screenshotMode"
        class="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-xl border text-xs font-semibold transition-all cursor-pointer select-none"
        :class="
          privacyStore.screenshotMode
            ? 'bg-amber-500 text-white border-amber-600 shadow-xs ring-2 ring-amber-400/30'
            : 'bg-white hover:bg-gray-50 text-gray-700 border-gray-200/90'
        "
        title="开启后：玩家名变稳定哈希代号、隐藏 Discord ID 与 Key、Google 邮箱映射为 PG-01..07、隐藏代理 IP、锁定 RP 请求原文展开，并使排障卡输出脱敏文本"
        @click="privacyStore.toggleScreenshotMode()"
      >
        <span class="text-sm leading-none">🙈</span>
        <span class="hidden sm:inline">{{ privacyStore.screenshotMode ? '截图模式已开' : '截图模式' }}</span>
        <EyeOff
          v-if="privacyStore.screenshotMode"
          class="w-3.5 h-3.5 sm:hidden"
        />
      </button>

      <!-- 刷新按钮 -->
      <button
        type="button"
        :disabled="refreshing"
        class="p-2 text-gray-500 hover:text-gray-800 hover:bg-gray-100 rounded-xl transition-all cursor-pointer disabled:opacity-50"
        title="全局立即刷新数据"
        @click="emit('refresh')"
      >
        <RefreshCw
          class="w-4 h-4 transition-transform"
          :class="{ 'animate-spin text-brand-600': refreshing }"
        />
      </button>

      <!-- 鉴权状态 / 密码设置 -->
      <button
        v-if="authStore.authEnabled"
        type="button"
        class="hidden md:inline-flex items-center gap-1 px-2.5 py-1.5 text-xs font-medium text-emerald-800 bg-emerald-50 hover:bg-emerald-100/80 border border-emerald-200/70 rounded-xl transition-colors cursor-pointer"
        title="控制台密码设置"
        @click="emit('openTokenModal')"
      >
        <ShieldCheck class="w-3.5 h-3.5 text-emerald-600" />
        <Key class="w-3 h-3 text-emerald-600" />
      </button>
    </div>
  </header>
</template>
