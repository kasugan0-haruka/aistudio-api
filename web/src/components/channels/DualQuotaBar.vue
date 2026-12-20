<script setup lang="ts">
import { computed } from 'vue'
import type { CapacityAccountBreakdown } from '@/types/distribution.ts'
import { formatLargeTokens } from '@/utils/modelNames.ts'
import { SlidersHorizontal } from 'lucide-vue-next'

const props = withDefaults(
  defineProps<{
    account: CapacityAccountBreakdown
    compact?: boolean
    showCalibrate?: boolean
  }>(),
  {
    compact: false,
    showCalibrate: false,
  }
)

const emit = defineEmits<{
  calibrate: [account: CapacityAccountBreakdown]
}>()

const isLockedOrOffline = computed(() => {
  return !props.account.enabled || !props.account.healthy || props.account.status !== 'healthy'
})

// 请求次数分段百分比
const reqSegments = computed(() => {
  const limit = Math.max(1, props.account.req_limit || 1)
  const usedPct = Math.min(100, Math.max(0, ((props.account.req_used || 0) / limit) * 100))
  const loss503Pct = Math.min(
    100 - usedPct,
    Math.max(0, ((props.account.loss_503 || 0) / limit) * 100)
  )
  const calLoss = Math.max(0, props.account.calibrated_req_offset || 0)
  const calPct = Math.min(100 - usedPct - loss503Pct, (calLoss / limit) * 100)
  const remainSpace = Math.max(0, 100 - usedPct - loss503Pct - calPct)
  const lockedPct = isLockedOrOffline.value ? remainSpace : 0
  return { usedPct, loss503Pct, calPct, lockedPct }
})

// Token 分段百分比
const tokSegments = computed(() => {
  const limit = Math.max(1, props.account.tok_limit || 1)
  const usedPct = Math.min(100, Math.max(0, ((props.account.tok_used || 0) / limit) * 100))
  const remainSpace = Math.max(0, 100 - usedPct)
  const lockedPct = isLockedOrOffline.value ? remainSpace : 0
  return { usedPct, lockedPct }
})

const bottleneckLabel = computed(() => {
  if (isLockedOrOffline.value) {
    if (!props.account.enabled) return '已停用'
    if (props.account.status === 'locked') return '429 日锁'
    return '离线不可用'
  }
  if (props.account.bottleneck === 'tokens') return '瓶颈: Token'
  if (props.account.bottleneck === 'requests') return '瓶颈: 次数'
  return '均衡'
})

const stripeStyle = {
  backgroundImage:
    'repeating-linear-gradient(135deg, rgba(244,63,94,0.32) 0px, rgba(244,63,94,0.32) 5px, rgba(244,63,94,0.08) 5px, rgba(244,63,94,0.08) 10px)',
}
</script>

<template>
  <div class="space-y-1.5">
    <!-- Top Summary Line -->
    <div class="flex items-center justify-between gap-2 text-[11px]">
      <div class="flex items-center gap-1.5 flex-wrap">
        <span
          class="font-mono font-bold tabular-nums"
          :class="
            isLockedOrOffline || account.effective_remaining <= 0
              ? 'text-rose-600'
              : account.effective_remaining <= 20
                ? 'text-amber-700'
                : 'text-gray-900'
          "
        >
          等效剩 {{ account.effective_remaining }} 次
        </span>
        <span class="text-gray-300">·</span>
        <span
          class="px-1.5 py-0.2 rounded text-[10px] font-semibold"
          :class="
            isLockedOrOffline
              ? 'bg-rose-50 text-rose-700 border border-rose-200/70'
              : account.bottleneck === 'tokens'
                ? 'bg-purple-50 text-purple-700 border border-purple-200/70'
                : 'bg-blue-50 text-blue-700 border border-blue-200/70'
          "
        >
          {{ bottleneckLabel }}
        </span>
        <span
          v-if="account.is_calibrated"
          class="px-1.5 py-0.2 rounded bg-teal-50 text-teal-700 border border-teal-200/70 text-[10px] font-semibold"
          title="今日已通过人工实测校准余量"
        >
          已校准
        </span>
      </div>

      <button
        v-if="showCalibrate"
        type="button"
        class="inline-flex items-center gap-1 px-2 py-0.5 rounded-lg text-[11px] font-medium text-gray-600 hover:text-brand-700 bg-gray-100/80 hover:bg-brand-50 border border-gray-200/70 transition-colors cursor-pointer shrink-0"
        title="按 AI Studio 网页实测剩余次数校准今日配额"
        @click.stop="emit('calibrate', account)"
      >
        <SlidersHorizontal class="w-3 h-3" />
        <span>校准余量</span>
      </button>
    </div>

    <!-- Bar 1: 请求次数进度条 -->
    <div class="space-y-0.5">
      <div class="flex items-center justify-between text-[10px] font-mono text-gray-500">
        <span>
          次数: 已用 <strong class="text-gray-700">{{ account.req_used }}</strong>
          <template v-if="account.loss_503 > 0">
            <span class="text-amber-600"> + 503折损 {{ account.loss_503 }}</span>
          </template>
        </span>
        <span class="tabular-nums">
          剩 <strong class="text-gray-800">{{ isLockedOrOffline ? 0 : account.req_remaining }}</strong> / {{ account.req_limit }}
        </span>
      </div>
      <div
        class="w-full bg-gray-100 rounded-full overflow-hidden flex border border-gray-200/60"
        :class="compact ? 'h-1.5' : 'h-2'"
      >
        <!-- 已用实心 -->
        <div
          v-if="reqSegments.usedPct > 0"
          class="h-full bg-brand-600 transition-all"
          :style="{ width: `${reqSegments.usedPct}%` }"
          :title="`已用请求: ${account.req_used} 次`"
        />
        <!-- 503 琥珀虚色折损 -->
        <div
          v-if="reqSegments.loss503Pct > 0"
          class="h-full bg-amber-400/85 border-l border-dashed border-amber-700/40 transition-all"
          :style="{ width: `${reqSegments.loss503Pct}%` }"
          :title="`503 暗扣估算折损: -${account.loss_503} 次 (今日 503 共 ${account.count_503} 次)`"
        />
        <!-- 校准偏移 -->
        <div
          v-if="reqSegments.calPct > 0"
          class="h-full bg-teal-400/70 transition-all"
          :style="{ width: `${reqSegments.calPct}%` }"
          title="手动校准扣减偏移"
        />
        <!-- 429 日锁 / 离线斜纹 -->
        <div
          v-if="reqSegments.lockedPct > 0"
          class="h-full transition-all"
          :style="{ width: `${reqSegments.lockedPct}%`, ...stripeStyle }"
          :title="account.status_reason || '账号处于 429 日锁或离线不可用状态，当日剩余容量按 0 计'"
        />
      </div>
    </div>

    <!-- Bar 2: Token 配额进度条 -->
    <div
      v-if="account.tok_limit > 0"
      class="space-y-0.5"
    >
      <div class="flex items-center justify-between text-[10px] font-mono text-gray-500">
        <span>
          Token: 已用 <strong class="text-gray-700">{{ formatLargeTokens(account.tok_used) }}</strong>
        </span>
        <span class="tabular-nums">
          剩 <strong class="text-gray-800">{{ isLockedOrOffline ? '0' : formatLargeTokens(account.tok_remaining) }}</strong> / {{ formatLargeTokens(account.tok_limit) }}
        </span>
      </div>
      <div
        class="w-full bg-gray-100 rounded-full overflow-hidden flex border border-gray-200/60"
        :class="compact ? 'h-1.5' : 'h-2'"
      >
        <!-- 已用 Token 实心 -->
        <div
          v-if="tokSegments.usedPct > 0"
          class="h-full bg-indigo-500 transition-all"
          :style="{ width: `${tokSegments.usedPct}%` }"
          :title="`已用 Token: ${account.tok_used.toLocaleString()}`"
        />
        <!-- 429 日锁 / 离线斜纹 -->
        <div
          v-if="tokSegments.lockedPct > 0"
          class="h-full transition-all"
          :style="{ width: `${tokSegments.lockedPct}%`, ...stripeStyle }"
          :title="account.status_reason || '账号处于 429 日锁或离线不可用状态'"
        />
      </div>
    </div>
  </div>
</template>
