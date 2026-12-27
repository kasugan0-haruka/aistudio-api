<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue'
import { rewardModels } from '@/utils/distributionModels.ts'
import { distributionApi } from '@/api/distribution.ts'
import type {
  IssuancePreviewPayload,
  IssuancePreviewResponse,
  IssuancePreviewTarget,
} from '@/types/distribution.ts'
import {
  AlertTriangle,
  CalendarClock,
  CheckCircle2,
  Loader2,
  ShieldAlert,
  ShieldCheck,
  TrendingUp,
} from 'lucide-vue-next'

const props = withDefaults(
  defineProps<{
    payload: IssuancePreviewPayload
    contextLabel?: string
    sticky?: boolean
  }>(),
  {
    contextLabel: undefined,
    sticky: true,
  }
)

const preview = ref<IssuancePreviewResponse | null>(null)
const loading = ref(false)
const errorMsg = ref<string | null>(null)

let debounceTimer: ReturnType<typeof setTimeout> | undefined
let reqSeq = 0

const hasModels = computed(() => rewardModels(props.payload.allowed_models, props.payload.model_quotas).length > 0)
const hasValidInputs = computed(() => {
  const p = props.payload
  const hasQuota =
    (p.quota_requests && p.quota_requests > 0) ||
    Object.values(p.model_quotas || {}).some((v) => Number(v) > 0)
  return Boolean(hasModels.value && p.recipient_count >= 1 && hasQuota)
})

async function runPreview() {
  if (!hasValidInputs.value) {
    preview.value = null
    errorMsg.value = null
    return
  }
  const seq = ++reqSeq
  loading.value = true
  errorMsg.value = null
  try {
    const res = await distributionApi.previewIssuance(props.payload)
    if (seq === reqSeq) {
      preview.value = res
    }
  } catch (err: unknown) {
    if (seq === reqSeq) {
      errorMsg.value = err instanceof Error ? err.message : '算力预演请求失败'
    }
  } finally {
    if (seq === reqSeq) {
      loading.value = false
    }
  }
}

watch(
  () => props.payload,
  () => {
    clearTimeout(debounceTimer)
    reqSeq++
    loading.value = false
    if (!hasValidInputs.value) {
      preview.value = null
      errorMsg.value = null
      return
    }
    debounceTimer = setTimeout(() => {
      void runPreview()
    }, 300)
  },
  { deep: true, immediate: true }
)

onUnmounted(() => {
  clearTimeout(debounceTimer)
})

const overallVerdict = computed<'green' | 'yellow' | 'red'>(() => {
  const targets = preview.value?.targets || []
  if (targets.some((t) => t.verdict === 'red' || t.after_safe_to_issue < 0)) return 'red'
  if (targets.some((t) => t.verdict === 'yellow')) return 'yellow'
  return 'green'
})

function targetBarPct(t: IssuancePreviewTarget) {
  const denom = Math.max(1, t.effective_remaining || t.safe_capacity || 1)
  const existingPct = Math.min(100, Math.max(0, (t.existing_outstanding / denom) * 100))
  const added = Math.max(0, t.projected_outstanding - t.existing_outstanding)
  const addedPct = Math.min(100 - existingPct, Math.max(0, (added / denom) * 100))
  const safeLinePct = Math.min(100, Math.max(0, (t.safe_capacity / denom) * 100))
  return { existingPct, addedPct, safeLinePct }
}

defineExpose({ refresh: runPreview })
</script>

<template>
  <div
    class="bg-white border border-gray-200/90 rounded-2xl p-5 shadow-xs space-y-4"
    :class="props.sticky ? 'sticky top-20' : ''"
  >
    <!-- Card Header -->
    <div class="flex items-center justify-between gap-2 pb-3 border-b border-gray-100">
      <div class="flex items-center gap-2">
        <TrendingUp class="w-4 h-4 text-brand-600 shrink-0" />
        <div>
          <h3 class="text-sm font-bold text-gray-900">
            实时发放影响预演卡
          </h3>
          <p class="text-[11px] text-gray-400">
            {{ contextLabel || '修改参数后 300ms 自动核算供需水位' }}
          </p>
        </div>
      </div>

      <Loader2
        v-if="loading"
        class="w-4 h-4 text-brand-600 animate-spin shrink-0"
      />
    </div>

    <!-- Empty / Incomplete Form Prompt -->
    <div
      v-if="!hasValidInputs"
      class="py-8 px-4 rounded-xl bg-gray-50 border border-dashed border-gray-200 text-center space-y-1.5"
    >
      <div class="text-xs font-semibold text-gray-600">
        {{ hasModels ? '等待填写有效发放份额' : '请先选择开放模型以预演容量影响' }}
      </div>
      <p
        v-if="hasModels"
        class="text-[11px] text-gray-400 leading-relaxed"
      >
        请填写发放人数或库存，以及每份可用次数。
      </p>
    </div>

    <!-- Error State -->
    <div
      v-else-if="errorMsg"
      class="p-3.5 rounded-xl bg-rose-50 border border-rose-200 text-xs text-rose-700 flex items-start gap-2"
    >
      <AlertTriangle class="w-4 h-4 shrink-0 mt-0.5" />
      <span>{{ errorMsg }}</span>
    </div>

    <!-- Live Preview Result -->
    <div
      v-else-if="preview"
      class="space-y-3.5"
    >
      <div
        v-if="preview.evaluates_next_period"
        class="p-3 rounded-xl border border-cyan-200 bg-cyan-50 text-xs text-cyan-900 leading-relaxed"
      >
        <strong class="flex items-center gap-1.5">
          <CalendarClock class="w-4 h-4" />
          按目标配额日重置后的满血算力预演
        </strong>
        {{ preview.period_note }}
      </div>

      <!-- Overall Verdict Banner -->
      <div
        class="p-3 rounded-xl border flex items-center justify-between gap-2"
        :class="{
          'bg-emerald-50/80 border-emerald-200 text-emerald-900': overallVerdict === 'green',
          'bg-amber-50/80 border-amber-200 text-amber-900': overallVerdict === 'yellow',
          'bg-rose-50/90 border-rose-200 text-rose-900': overallVerdict === 'red',
        }"
      >
        <div class="flex items-center gap-2 text-xs font-bold">
          <CheckCircle2
            v-if="overallVerdict === 'green'"
            class="w-4 h-4 text-emerald-600 shrink-0"
          />
          <AlertTriangle
            v-else-if="overallVerdict === 'yellow'"
            class="w-4 h-4 text-amber-600 shrink-0"
          />
          <ShieldAlert
            v-else
            class="w-4 h-4 text-rose-600 shrink-0"
          />
          <span>
            {{
              overallVerdict === 'green'
                ? '🟢 算力充裕 · 可放心发放'
                : overallVerdict === 'yellow'
                  ? '🟡 水位偏紧 · 接近安全留底线'
                  : '🔴 容量缺口警示 · 超出安全可发上限'
            }}
          </span>
        </div>

        <span class="font-mono text-xs font-bold tabular-nums shrink-0">
          拟发 +{{ preview.projected_issuance }} 次
        </span>
      </div>

      <!-- Cross 16:00 Reset Carryover Note -->
      <div
        v-if="preview.crosses_reset && preview.cross_reset_note"
        class="p-3 rounded-xl bg-indigo-50/70 border border-indigo-200/80 text-xs text-indigo-900 space-y-1"
      >
        <div class="flex items-center justify-between font-semibold">
          <span class="inline-flex items-center gap-1.5">
            <CalendarClock class="w-3.5 h-3.5 text-indigo-600" />
            <span>跨重置周期分摊</span>
          </span>
          <span class="font-mono text-[11px] text-indigo-700">
            生效周期承压 ≈{{ Math.round((preview.today_window_fraction || 0) * 100) }}%
          </span>
        </div>
        <p class="text-[11px] text-indigo-800/90 leading-relaxed">
          {{ preview.cross_reset_note }}
        </p>
      </div>

      <!-- Throughput / System Warnings -->
      <div
        v-if="preview.throughput_warning || (preview.warnings && preview.warnings.length > 0)"
        class="p-3 rounded-xl bg-amber-50/80 border border-amber-200/80 text-[11px] text-amber-900 space-y-1"
      >
        <div
          v-if="preview.throughput_warning"
          class="flex items-start gap-1.5 font-medium"
        >
          <AlertTriangle class="w-3.5 h-3.5 text-amber-600 shrink-0 mt-0.5" />
          <span>{{ preview.throughput_warning }}</span>
        </div>
        <div
          v-for="(w, idx) in preview.warnings"
          :key="idx"
          class="flex items-start gap-1.5"
        >
          <AlertTriangle class="w-3.5 h-3.5 text-amber-600 shrink-0 mt-0.5" />
          <span>{{ w }}</span>
        </div>
      </div>

      <!-- Per-Target Model Evaluation Cards -->
      <div class="space-y-3 max-h-[52vh] overflow-y-auto pr-0.5">
        <div
          v-for="t in preview.targets"
          :key="t.model"
          class="p-3.5 rounded-xl border space-y-2.5"
          :class="{
            'bg-gray-50/60 border-gray-200/90': t.verdict === 'green',
            'bg-amber-50/30 border-amber-200': t.verdict === 'yellow',
            'bg-rose-50/30 border-rose-200': t.verdict === 'red',
          }"
        >
          <!-- Model Title & Utilization -->
          <div class="flex items-center justify-between gap-2">
            <div class="min-w-0">
              <div class="text-xs font-bold text-gray-900 truncate">
                {{ t.display_name || t.model }}
              </div>
              <div class="text-[11px] font-mono text-gray-400 truncate">
                {{ t.model }}
              </div>
            </div>
            <span
              class="px-2 py-0.5 rounded-full text-[11px] font-mono font-bold tabular-nums shrink-0"
              :class="{
                'bg-emerald-100 text-emerald-800': t.verdict === 'green',
                'bg-amber-100 text-amber-800': t.verdict === 'yellow',
                'bg-rose-100 text-rose-800': t.verdict === 'red',
              }"
            >
              {{ t.unlimited ? '未设预算上限' : '占等效容量 ' + Math.round((t.full_utilization_ratio || 0) * 100) + '%' }}
            </span>
          </div>

          <!-- Commitment Formula -->
          <div class="text-xs text-gray-700 bg-white px-2.5 py-2 rounded-lg border border-gray-200/70 font-mono tabular-nums flex flex-wrap items-center justify-between gap-1">
            <span>
              本轮 <strong class="text-brand-700">+{{ Math.max(0, t.projected_outstanding - t.existing_outstanding) }}</strong>
              + 存量 <strong>{{ t.existing_outstanding }}</strong>
            </span>
            <span>
              = 总承诺 <strong class="text-gray-900">{{ t.projected_outstanding }}</strong> / {{ t.unlimited ? '不限' : t.effective_remaining + ' 次' }}
            </span>
          </div>

          <!-- Stacked Progress Bar with Safe Capacity Marker -->
          <div
            v-if="!t.unlimited"
            class="space-y-1"
          >
            <div class="relative h-2.5 w-full bg-gray-200/80 rounded-full overflow-hidden flex">
              <!-- Existing Outstanding -->
              <div
                class="h-full bg-slate-500 transition-all"
                :style="{ width: `${targetBarPct(t).existingPct}%` }"
                :title="`存量未用 + 待开奖承诺: ${t.existing_outstanding} 次`"
              />
              <!-- This Batch Added -->
              <div
                class="h-full transition-all"
                :class="{
                  'bg-brand-500': t.verdict === 'green',
                  'bg-amber-500': t.verdict === 'yellow',
                  'bg-rose-500': t.verdict === 'red',
                }"
                :style="{ width: `${targetBarPct(t).addedPct}%` }"
                :title="`本轮新增承诺: ${Math.max(0, t.projected_outstanding - t.existing_outstanding)} 次`"
              />
              <!-- Safe Capacity Line -->
              <div
                class="absolute top-0 bottom-0 w-0.5 bg-gray-900/60"
                :style="{ left: `${targetBarPct(t).safeLinePct}%` }"
                :title="`扣除安全留底后的安全容量上限: ${t.safe_capacity} 次`"
              />
            </div>

            <div class="flex items-center justify-between text-[10px] text-gray-500 font-mono">
              <span>预计实耗压力 ≈{{ Math.round(t.expected_pressure) }} 次 ({{ Math.round((t.expected_utilization_ratio || 0) * 100) }}%)</span>
              <span>安全线 {{ t.safe_capacity }} 次</span>
            </div>
          </div>

          <!-- Actionable Headroom & N-1 Account Fault Tolerance -->
          <div
            v-if="!t.unlimited"
            class="pt-1 border-t border-gray-200/60 space-y-1.5 text-xs"
          >
            <div class="flex items-center justify-between gap-2">
              <span class="text-gray-600">发完仍可安全再发</span>
              <span
                class="font-mono font-bold tabular-nums"
                :class="t.after_safe_to_issue < 0 ? 'text-rose-600' : 'text-emerald-700'"
              >
                {{ t.after_safe_to_issue }} 次
                <span
                  v-if="!payload.method.startsWith('public_pool')"
                  class="font-normal text-[11px] text-gray-500"
                >
                  ({{
                    t.additional_safe_recipients >= 0
                      ? `可再加 ${t.additional_safe_recipients} 人`
                      : `超额 ${Math.abs(t.additional_safe_recipients)} 人`
                  }})
                </span>
              </span>
            </div>

            <div
              v-if="t.channel === 'pg'"
              class="flex items-center gap-1.5 text-[11px] px-2.5 py-1.5 rounded-lg"
              :class="
                t.n_minus_1_account_margin >= 0
                  ? 'bg-emerald-50/70 text-emerald-800 border border-emerald-200/60'
                  : 'bg-amber-50/80 text-amber-900 border border-amber-200/70'
              "
            >
              <ShieldCheck
                v-if="t.n_minus_1_account_margin >= 0"
                class="w-3.5 h-3.5 text-emerald-600 shrink-0"
              />
              <AlertTriangle
                v-else
                class="w-3.5 h-3.5 text-amber-600 shrink-0"
              />
              <span v-if="t.n_minus_1_account_margin >= 0">
                掉 1 个 PG 号后仍余 <strong class="font-mono">{{ t.n_minus_1_account_margin }}</strong> 次缓冲，不会穿仓
              </span>
              <span v-else>
                若中途再掉 1 个 PG 号，将出现 <strong class="font-mono text-rose-600">{{ t.n_minus_1_account_margin }}</strong> 次缺口
              </span>
            </div>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>
