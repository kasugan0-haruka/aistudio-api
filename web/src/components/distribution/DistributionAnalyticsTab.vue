<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { distributionApi } from '@/api/distribution.ts'
import type {
  FailureSlotDetail,
  FailureSlotsResponse,
  UsageAnalyticsResponse,
} from '@/types/distribution.ts'
import { formatDurationMs, formatTokenCount } from '@/utils/format.ts'
import { useToastStore } from '@/stores/toast.ts'
import { useConfirm } from '@/composables/useConfirm.ts'
import { useClipboard } from '@/composables/useClipboard.ts'
import Button from '@/components/ui/Button.vue'
import Badge from '@/components/ui/Badge.vue'
import Modal from '@/components/ui/Modal.vue'
import StatCard from '@/components/ui/StatCard.vue'
import {
  Activity,
  AlertTriangle,
  Check,
  Copy,
  Cpu,
  Eye,
  Layers,
  RefreshCw,
  Trash2,
} from 'lucide-vue-next'

const toast = useToastStore()
const { confirm } = useConfirm()
const { copy, copied } = useClipboard()

const days = ref<1 | 7 | 30>(7)
const loading = ref(false)
const analytics = ref<UsageAnalyticsResponse | null>(null)
const failureSlots = ref<FailureSlotsResponse>({ capacity: 5, groups: [] })

const detailOpen = ref(false)
const detailLoading = ref(false)
const activeSlot = ref<FailureSlotDetail | null>(null)
const clearingCaller = ref<string | null>(null)

async function loadAll() {
  loading.value = true
  try {
    const [anaRes, slotRes] = await Promise.all([
      distributionApi.getAnalytics(days.value),
      distributionApi.getFailureSlots(),
    ])
    analytics.value = anaRes
    failureSlots.value = slotRes
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '加载统计与失败槽数据失败')
  } finally {
    loading.value = false
  }
}

function setDays(next: 1 | 7 | 30) {
  if (days.value === next) return
  days.value = next
  void loadAll()
}

onMounted(() => {
  void loadAll()
})

defineExpose({ reload: loadAll })

const totalFailureSlots = computed(() =>
  failureSlots.value.groups.reduce((sum, g) => sum + g.items.length, 0)
)

const successRateText = computed(() => {
  const tot = analytics.value?.totals.requests || 0
  if (!tot) return '暂无调用'
  const ok = analytics.value?.totals.ok || 0
  return `成功率 ${((ok / tot) * 100).toFixed(1)}% (${analytics.value?.totals.error || 0} 失败)`
})

function failureKindMeta(kind: string): {
  label: string
  variant: 'red' | 'amber' | 'blue' | 'gray'
} {
  switch (kind) {
    case 'empty_or_blocked':
      return { label: '空回 / 拦截', variant: 'amber' }
    case 'aborted_timeout':
      return { label: '超时中断', variant: 'amber' }
    case 'aborted_partial':
      return { label: '半截断流', variant: 'amber' }
    case 'stream_error':
      return { label: '流内报错', variant: 'red' }
    case 'http_error':
      return { label: 'HTTP 报错', variant: 'red' }
    default:
      return { label: kind, variant: 'gray' }
  }
}

async function openSlotDetail(slotId: string) {
  detailOpen.value = true
  detailLoading.value = true
  activeSlot.value = null
  try {
    activeSlot.value = await distributionApi.getFailureSlotDetail(slotId)
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '读取失败槽详情失败')
    detailOpen.value = false
  } finally {
    detailLoading.value = false
  }
}

async function handleClearSlots(caller?: string) {
  const ok = await confirm({
    title: caller ? `清空「${caller}」的失败槽` : '清空全部失败槽',
    message: caller
      ? `确定清空调用方「${caller}」的所有最近失败快照吗？`
      : '确定清空所有调用方的失败槽排障快照吗？',
    confirmText: '确认清空',
    variant: 'danger',
  })
  if (!ok) return

  clearingCaller.value = caller || '__ALL__'
  try {
    const res = await distributionApi.clearFailureSlots(caller)
    toast.success(`已清理 ${res.cleared} 条失败槽快照`)
    await loadAll()
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '清理失败槽异常')
  } finally {
    clearingCaller.value = null
  }
}

function prettyJson(val: unknown): string {
  try {
    return JSON.stringify(val ?? {}, null, 2)
  } catch {
    return String(val)
  }
}
</script>

<template>
  <div class="space-y-6">
    <!-- Toolbar -->
    <div class="flex flex-wrap items-center justify-between gap-3">
      <div class="inline-flex p-1 bg-gray-100 rounded-xl border border-gray-200/70">
        <button
          type="button"
          class="px-3.5 py-1.5 rounded-lg text-xs font-semibold transition-all cursor-pointer"
          :class="
            days === 1
              ? 'bg-white text-brand-700 shadow-2xs ring-1 ring-gray-200/80'
              : 'text-gray-600 hover:text-gray-900'
          "
          @click="setDays(1)"
        >
          近 24 小时
        </button>
        <button
          type="button"
          class="px-3.5 py-1.5 rounded-lg text-xs font-semibold transition-all cursor-pointer"
          :class="
            days === 7
              ? 'bg-white text-brand-700 shadow-2xs ring-1 ring-gray-200/80'
              : 'text-gray-600 hover:text-gray-900'
          "
          @click="setDays(7)"
        >
          近 7 天
        </button>
        <button
          type="button"
          class="px-3.5 py-1.5 rounded-lg text-xs font-semibold transition-all cursor-pointer"
          :class="
            days === 30
              ? 'bg-white text-brand-700 shadow-2xs ring-1 ring-gray-200/80'
              : 'text-gray-600 hover:text-gray-900'
          "
          @click="setDays(30)"
        >
          近 30 天
        </button>
      </div>

      <Button
        variant="secondary"
        size="sm"
        :loading="loading"
        @click="loadAll"
      >
        <RefreshCw class="w-3.5 h-3.5" />
        <span>刷新统计与失败槽</span>
      </Button>
    </div>

    <!-- Summary Cards -->
    <div class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
      <StatCard
        label="区间总请求"
        :value="analytics?.totals.requests || 0"
        :sub-value="successRateText"
        color="default"
      >
        <template #icon>
          <Activity class="w-4 h-4 text-gray-700" />
        </template>
      </StatCard>

      <StatCard
        label="PG 号池通道"
        :value="analytics?.by_channel.pg.requests || 0"
        :sub-value="`${formatTokenCount(analytics?.by_channel.pg.total_tokens || 0)} Tokens`"
        color="green"
      >
        <template #icon>
          <Cpu class="w-4 h-4 text-emerald-600" />
        </template>
      </StatCard>

      <StatCard
        label="GE 通道 (ge/*)"
        :value="analytics?.by_channel.ge.requests || 0"
        :sub-value="`${formatTokenCount(analytics?.by_channel.ge.total_tokens || 0)} Tokens`"
        color="blue"
      >
        <template #icon>
          <Layers class="w-4 h-4 text-blue-600" />
        </template>
      </StatCard>

      <StatCard
        label="总消耗 Tokens"
        :value="formatTokenCount(analytics?.totals.total_tokens || 0)"
        :sub-value="`推理 ${formatTokenCount(analytics?.totals.reasoning_tokens || 0)}`"
        color="amber"
      >
        <template #icon>
          <AlertTriangle class="w-4 h-4 text-amber-600" />
        </template>
      </StatCard>
    </div>

    <!-- Breakdown Tables: By Caller & By Channel/Model -->
    <div class="grid grid-cols-1 lg:grid-cols-2 gap-5">
      <!-- By Caller -->
      <div class="bg-white border border-gray-200/80 rounded-2xl p-5 shadow-xs space-y-3">
        <div class="flex items-center justify-between">
          <h3 class="text-sm font-bold text-gray-900">
            按调用方统计 (Caller)
          </h3>
          <span class="text-xs text-gray-400">{{ analytics?.by_caller.length || 0 }} 个调用方</span>
        </div>

        <div
          v-if="!analytics?.by_caller.length"
          class="py-8 text-center text-xs text-gray-400 border border-dashed border-gray-200 rounded-xl"
        >
          所选时间窗内暂无调用记录
        </div>

        <div
          v-else
          class="overflow-x-auto border border-gray-100 rounded-xl max-h-72 overflow-y-auto"
        >
          <table class="w-full text-left border-collapse text-xs">
            <thead>
              <tr class="bg-gray-50 text-gray-500 font-semibold border-b border-gray-100">
                <th class="py-2.5 px-3">
                  调用方备注
                </th>
                <th class="py-2.5 px-3 text-right">
                  总请求
                </th>
                <th class="py-2.5 px-3 text-right">
                  成功 / 失败
                </th>
                <th class="py-2.5 px-3 text-right">
                  总 Tokens
                </th>
              </tr>
            </thead>
            <tbody class="divide-y divide-gray-100">
              <tr
                v-for="row in analytics.by_caller"
                :key="row.caller"
                class="hover:bg-gray-50/70"
              >
                <td class="py-2.5 px-3 font-semibold text-gray-900">
                  {{ row.caller }}
                </td>
                <td class="py-2.5 px-3 text-right font-mono tabular-nums">
                  {{ row.requests }}
                </td>
                <td class="py-2.5 px-3 text-right font-mono tabular-nums">
                  <span class="text-emerald-600">{{ row.ok }}</span>
                  <span class="text-gray-300 mx-0.5">/</span>
                  <span :class="row.error > 0 ? 'text-rose-600 font-semibold' : 'text-gray-400'">
                    {{ row.error }}
                  </span>
                </td>
                <td class="py-2.5 px-3 text-right font-mono tabular-nums text-gray-600">
                  {{ formatTokenCount(row.total_tokens) }}
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>

      <!-- By Channel & Model -->
      <div class="bg-white border border-gray-200/80 rounded-2xl p-5 shadow-xs space-y-3">
        <div class="flex items-center justify-between">
          <h3 class="text-sm font-bold text-gray-900">
            按通道与模型统计 (PG vs GE)
          </h3>
          <span class="text-xs text-gray-400">{{ analytics?.by_model.length || 0 }} 项模型</span>
        </div>

        <div
          v-if="!analytics?.by_model.length"
          class="py-8 text-center text-xs text-gray-400 border border-dashed border-gray-200 rounded-xl"
        >
          所选时间窗内暂无模型调用数据
        </div>

        <div
          v-else
          class="overflow-x-auto border border-gray-100 rounded-xl max-h-72 overflow-y-auto"
        >
          <table class="w-full text-left border-collapse text-xs">
            <thead>
              <tr class="bg-gray-50 text-gray-500 font-semibold border-b border-gray-100">
                <th class="py-2.5 px-3">
                  通道 / 模型
                </th>
                <th class="py-2.5 px-3 text-right">
                  请求数
                </th>
                <th class="py-2.5 px-3 text-right">
                  成功 / 失败
                </th>
                <th class="py-2.5 px-3 text-right">
                  总 Tokens
                </th>
              </tr>
            </thead>
            <tbody class="divide-y divide-gray-100">
              <tr
                v-for="row in analytics.by_model"
                :key="`${row.channel}:${row.model}`"
                class="hover:bg-gray-50/70"
              >
                <td class="py-2.5 px-3">
                  <div class="flex items-center gap-1.5">
                    <Badge
                      size="sm"
                      :variant="row.channel === 'ge' ? 'blue' : 'green'"
                    >
                      {{ row.channel.toUpperCase() }}
                    </Badge>
                    <span
                      class="font-mono text-gray-900 truncate max-w-[200px]"
                      :title="row.model"
                    >
                      {{ row.model }}
                    </span>
                  </div>
                </td>
                <td class="py-2.5 px-3 text-right font-mono tabular-nums">
                  {{ row.requests }}
                </td>
                <td class="py-2.5 px-3 text-right font-mono tabular-nums">
                  <span class="text-emerald-600">{{ row.ok }}</span>
                  <span class="text-gray-300 mx-0.5">/</span>
                  <span :class="row.error > 0 ? 'text-rose-600 font-semibold' : 'text-gray-400'">
                    {{ row.error }}
                  </span>
                </td>
                <td class="py-2.5 px-3 text-right font-mono tabular-nums text-gray-600">
                  {{ formatTokenCount(row.total_tokens) }}
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>

    <!-- Failure Slots Viewer -->
    <div class="bg-white border border-gray-200/80 rounded-2xl p-5 shadow-xs space-y-4">
      <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-3">
        <div>
          <h3 class="text-sm font-bold text-gray-900">
            实时失败槽排障快照 (Failure Slots)
          </h3>
          <p class="text-xs text-gray-500 mt-0.5">
            每位调用方自动保留最近 {{ failureSlots.capacity }} 条脱敏失败现场（已剔除密钥与图片 Base64，支持识别酒馆预设拓扑）。
          </p>
        </div>

        <Button
          v-if="totalFailureSlots > 0"
          variant="danger"
          size="sm"
          :loading="clearingCaller === '__ALL__'"
          @click="handleClearSlots()"
        >
          <Trash2 class="w-3.5 h-3.5" />
          <span>清空全部 ({{ totalFailureSlots }})</span>
        </Button>
      </div>

      <div
        v-if="failureSlots.groups.length === 0"
        class="py-8 text-center text-xs text-gray-400 border border-dashed border-gray-200 rounded-xl"
      >
        当前没有任何失败槽记录，网关运行平稳。
      </div>

      <div
        v-else
        class="space-y-4"
      >
        <div
          v-for="group in failureSlots.groups"
          :key="group.caller"
          class="border border-gray-200/80 rounded-xl overflow-hidden"
        >
          <div class="px-4 py-2.5 bg-gray-50 border-b border-gray-200/70 flex items-center justify-between">
            <div class="flex items-center gap-2 text-xs">
              <span class="font-bold text-gray-900">{{ group.caller }}</span>
              <Badge
                variant="gray"
                size="sm"
              >
                {{ group.items.length }} / {{ failureSlots.capacity }} 槽位
              </Badge>
            </div>

            <button
              type="button"
              class="text-xs text-gray-400 hover:text-rose-600 inline-flex items-center gap-1 cursor-pointer"
              :disabled="clearingCaller !== null"
              @click="handleClearSlots(group.caller)"
            >
              <Trash2 class="w-3.5 h-3.5" />
              <span>清空该调用方</span>
            </button>
          </div>

          <div class="divide-y divide-gray-100">
            <div
              v-for="slot in group.items"
              :key="slot.slot_id"
              class="px-4 py-3 flex flex-col sm:flex-row sm:items-center justify-between gap-3 hover:bg-gray-50/60"
            >
              <div class="space-y-1 min-w-0 flex-1">
                <div class="flex items-center gap-2 flex-wrap text-xs">
                  <Badge
                    size="sm"
                    :variant="failureKindMeta(slot.failure_kind).variant"
                  >
                    {{ failureKindMeta(slot.failure_kind).label }}
                  </Badge>
                  <span class="font-mono font-bold text-rose-600">
                    HTTP {{ slot.error_context.http_status }}
                  </span>
                  <span class="font-mono text-gray-800">
                    {{ slot.inspection.requested_model }}
                  </span>
                  <span class="text-gray-400 font-mono">
                    {{ slot.time }} · {{ formatDurationMs(slot.duration_ms) }}
                  </span>
                  <span
                    v-for="marker in slot.inspection.message_topology.detected_markers"
                    :key="marker"
                    class="px-1.5 py-0.5 rounded bg-purple-50 text-purple-700 border border-purple-200/70 text-[11px]"
                  >
                    预设: {{ marker }}
                  </span>
                </div>

                <div class="text-xs text-gray-600 truncate">
                  {{ slot.error_context.error_message || slot.error_context.finish_reason || '无附加错误消息' }}
                </div>
              </div>

              <Button
                variant="secondary"
                size="sm"
                @click="openSlotDetail(slot.slot_id)"
              >
                <Eye class="w-3.5 h-3.5" />
                <span>查看详情</span>
              </Button>
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- Failure Slot Detail Modal -->
    <Modal
      v-model="detailOpen"
      :title="activeSlot ? `失败槽详情 · ${activeSlot.caller} (${activeSlot.time})` : '失败槽详情'"
      max-width="2xl"
    >
      <div
        v-if="detailLoading"
        class="py-10 text-center text-sm text-gray-400"
      >
        正在加载脱敏快照…
      </div>
      <div
        v-else-if="activeSlot"
        class="space-y-4 text-xs"
      >
        <div class="p-3.5 rounded-xl bg-rose-50/70 border border-rose-200/70 space-y-1.5">
          <div class="flex flex-wrap items-center gap-2 font-semibold text-rose-900">
            <span>HTTP {{ activeSlot.error_context.http_status }}</span>
            <span>·</span>
            <span>{{ failureKindMeta(activeSlot.failure_kind).label }}</span>
            <span v-if="activeSlot.error_context.account_id">
              · 账号 {{ activeSlot.error_context.account_id }}
            </span>
            <span v-if="activeSlot.error_context.finish_reason">
              · finish_reason={{ activeSlot.error_context.finish_reason }}
            </span>
          </div>
          <p class="text-rose-800 break-words font-mono">
            {{ activeSlot.error_context.error_message || '无错误描述' }}
          </p>
          <pre
            v-if="activeSlot.error_context.upstream_body"
            class="mt-2 p-2.5 rounded-lg bg-white/90 border border-rose-200/60 text-[11px] font-mono overflow-x-auto max-h-36 whitespace-pre-wrap break-all text-gray-700"
          >{{ activeSlot.error_context.upstream_body }}</pre>
        </div>

        <!-- Topology & Flags Summary -->
        <div class="grid grid-cols-1 sm:grid-cols-2 gap-3">
          <div class="p-3 rounded-xl bg-gray-50 border border-gray-200/80 space-y-1">
            <div class="font-bold text-gray-800">
              协议与网关特征
            </div>
            <div class="text-gray-600 font-mono">
              协议: {{ activeSlot.protocol }} · 路径: {{ activeSlot.path }}
            </div>
            <div class="text-gray-600 font-mono">
              流式: {{ activeSlot.inspection.gateway_flags.stream ? '是' : '否' }} ·
              假流式: {{ activeSlot.inspection.gateway_flags.fake_stream ? '是' : '否' }} ·
              抗截断: {{ activeSlot.inspection.gateway_flags.anti_truncation ? '是' : '否' }}
            </div>
            <div class="text-gray-600 font-mono">
              工具声明数: {{ activeSlot.inspection.tools_and_schema.tool_count }}
            </div>
          </div>

          <div class="p-3 rounded-xl bg-gray-50 border border-gray-200/80 space-y-1">
            <div class="font-bold text-gray-800">
              消息拓扑检查
            </div>
            <div class="text-gray-600 font-mono">
              消息段数: {{ activeSlot.inspection.message_topology.message_count }} ·
              总字符: {{ activeSlot.inspection.message_topology.text_chars.toLocaleString() }} ·
              图片: {{ activeSlot.inspection.message_topology.image_count }}
            </div>
            <div class="text-gray-600">
              预设标记:
              {{
                activeSlot.inspection.message_topology.detected_markers.length
                  ? activeSlot.inspection.message_topology.detected_markers.join('、')
                  : '未命中特征预设标记'
              }}
            </div>
          </div>
        </div>

        <!-- Sanitized Request Payload -->
        <div class="space-y-1.5">
          <div class="flex items-center justify-between">
            <span class="font-bold text-gray-800">脱敏请求载荷 (request_payload)</span>
            <button
              type="button"
              class="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg bg-gray-100 hover:bg-gray-200 text-gray-700 font-medium cursor-pointer"
              @click="copy(prettyJson(activeSlot.request_payload), activeSlot.slot_id, '已复制脱敏请求 JSON')"
            >
              <Check
                v-if="copied === activeSlot.slot_id"
                class="w-3.5 h-3.5 text-emerald-600"
              />
              <Copy
                v-else
                class="w-3.5 h-3.5"
              />
              <span>复制 JSON</span>
            </button>
          </div>
          <pre class="p-3 rounded-xl bg-gray-900 text-gray-100 font-mono text-[11px] overflow-auto max-h-72">{{
            prettyJson(activeSlot.request_payload)
          }}</pre>
        </div>
      </div>

      <template #footer>
        <Button
          variant="secondary"
          @click="detailOpen = false"
        >
          关闭
        </Button>
      </template>
    </Modal>
  </div>
</template>
