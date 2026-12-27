<script setup lang="ts">
import type { PoolLimits, PublicClaimPolicy, PublicPool } from '@/types/distribution.ts'

defineProps<{
  models: string[]
  balances: Map<string, PublicPool['models'][number]>
  defaultAmount?: number
}>()
const emit = defineEmits<{ add: [name: string]; clear: [name: string] }>()
const policy = defineModel<PublicClaimPolicy>('policy', { required: true })
const limits = defineModel<Record<string, PoolLimits>>('limits', { required: true })
const overrides = defineModel<Record<string, number> | undefined>('overrides', { default: undefined })

function updateTarget(name: string, event: Event) {
  if (!overrides.value) return
  const input = event.target as HTMLInputElement
  if (input.value === '') delete overrides.value[name]
  else overrides.value[name] = input.valueAsNumber
}
</script>

<template>
  <div class="space-y-3">
    <div class="flex flex-wrap gap-3 items-center">
      <label>每
        <input
          v-model.number="policy.window_minutes"
          form="pool-strategies"
          aria-label="限领窗口分钟数"
          type="number"
          min="0"
          required
        > 分钟
      </label>
      <label>限领
        <input
          v-model.number="policy.window_limit"
          form="pool-strategies"
          type="number"
          min="0"
          required
        > 条组内额度
      </label>
      <label>组内公共池持有上限
        <input
          v-model.number="policy.hold_limit"
          form="pool-strategies"
          type="number"
          min="0"
          required
        > 条
      </label>
      <span class="text-gray-500">0 表示不限制</span>
    </div>
    <div
      v-if="models.length"
      class="overflow-x-auto"
    >
      <table class="w-full text-left tabular-nums">
        <thead>
          <tr>
            <th>基础模型</th><th>待领</th><th>已领</th><th>在途</th>
            <th v-if="overrides">
              每日单独条数
            </th>
            <th>RPM</th><th>并发</th><th>操作</th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="name in models"
            :key="name"
          >
            <td class="font-mono">
              {{ name }}
            </td>
            <td class="font-bold text-sky-700">
              {{ balances.get(name)?.remaining ?? 0 }}
            </td>
            <td>{{ balances.get(name)?.used ?? 0 }}</td>
            <td>{{ balances.get(name)?.inflight ?? 0 }}</td>
            <td v-if="overrides">
              <input
                class="target"
                :value="overrides[name]"
                form="pool-strategies"
                :aria-label="name + ' 每日单独条数'"
                :placeholder="'跟随组默认 ' + defaultAmount"
                type="number"
                min="0"
                @input="updateTarget(name, $event)"
              >
            </td>
            <td>
              <input
                v-model.number="limits[name].rpm_limit"
                form="pool-strategies"
                :aria-label="name + ' RPM'"
                type="number"
                min="0"
                required
              >
            </td>
            <td>
              <input
                v-model.number="limits[name].max_concurrency"
                form="pool-strategies"
                :aria-label="name + ' 最大并发'"
                type="number"
                min="0"
                required
              >
            </td>
            <td>
              <button
                type="button"
                class="text-sky-700 mr-2"
                @click.stop="emit('add', name)"
              >
                +临时添额
              </button>
              <button
                type="button"
                class="text-rose-600 disabled:text-gray-300"
                :disabled="!balances.get(name)?.remaining"
                @click="emit('clear', name)"
              >
                清零
              </button>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
    <p
      v-else
      class="text-gray-500"
    >
      {{ overrides ? '点选上方模型加入本组，即可查看库存和设置单独水位。' : '所有模型均已分组。' }}
    </p>
  </div>
</template>

<style scoped>
input { width: 60px; padding: 6px; background: white; border: 1px solid #e5e7eb; border-radius: 8px; }
input.target { width: 115px; }
th, td { padding: 8px 5px; white-space: nowrap; border-bottom: 1px solid #f3f4f6; }
th { color: #6b7280; font-weight: 500; }
td:first-child { min-width: 100px; white-space: normal; overflow-wrap: anywhere; }
button:enabled { cursor: pointer; }
</style>
