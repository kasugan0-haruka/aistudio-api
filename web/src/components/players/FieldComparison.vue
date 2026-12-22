<script setup lang="ts">
import { computed, ref } from 'vue'
import type { EvidenceComparison, ComparedField } from '@/types/distribution.ts'
import { fieldNames, frequency, groupNames, sides, sideLabel, sourceName } from './evidence.ts'
import { formatBeijingTime as time } from '@/utils/beijingTime.ts'
import FieldValue from './FieldValue.vue'

const props = defineProps<{ data: EvidenceComparison; busy: boolean; manual: Record<'left' | 'right', number | null> }>()
defineEmits<{ snapshot: [side: 'left' | 'right', id: number | null] }>()
const filters = ['全部', '只看稀缺命中 (k ≤ 5)', '只看相同项', '只看差异项', '隐藏未观测项']
const filter = ref(0)
const meanings = {
  rare: '稀缺吻合', common: '大众公版 / 常见环境',
  different: '差异（可能换设备或分流，不自动减分）', unobserved: '未采集 / 仅走 API',
}
function matches(row: ComparedField) {
  const kind = row.classification
  switch (filter.value) {
    case 1: return kind === 'rare'
    case 2: return kind === 'common' || kind === 'rare'
    case 3: return kind === 'different'
    case 4: return kind !== 'unobserved'
    default: return true
  }
}
const groups = computed(() => props.data.groups.map(g => ({ group: g.group, fields: g.fields.filter(matches) })).filter(g => g.fields.length))
const count = computed(() => groups.value.reduce((n,g) => n + g.fields.length,0))
const collapsed = ref(new Set<string>())
function toggle(name: string) {
  if (collapsed.value.has(name)) collapsed.value.delete(name)
  else collapsed.value.add(name)
}
</script>

<template>
  <section class="rounded-2xl bg-white border border-gray-200 shadow-xs overflow-hidden">
    <div class="p-4 space-y-3">
      <div class="flex justify-between gap-3 items-center">
        <h2 class="text-sm font-bold">
          指纹与网络逐项对照 · {{ count }} 项
        </h2>
        <button
          class="text-brand-700 hover:underline cursor-pointer"
          @click="collapsed = collapsed.size ? new Set() : new Set(data.groups.map(g => g.group))"
        >
          {{ collapsed.size ? '展开全部' : '折叠全部' }}
        </button>
      </div>
      <div class="grid sm:grid-cols-2 gap-3">
        <label
          v-for="side in sides"
          :key="side"
          class="flex items-center gap-2 min-w-0"
        >
          <b class="whitespace-nowrap">快照 {{ sideLabel[side] }}</b>
          <select
            :value="manual[side] ?? ''"
            :disabled="busy || !data.snapshots[side].length"
            class="min-w-0 flex-1 p-2 rounded-lg border border-gray-200"
            @change="$emit('snapshot', side, Number(($event.target as HTMLSelectElement).value) || null)"
          >
            <option value="">{{ data.snapshots[side].length ? '自动选择最新完整快照 #' + (side === 'left' ? data.left_snapshot_id : data.right_snapshot_id) : '无快照 · 历史观测' }}</option>
            <option
              v-for="(s,i) in data.snapshots[side]"
              :key="s.snapshot_id"
              :value="s.snapshot_id"
            >
              {{ i === 0 ? '最新 · ' : '' }}#{{ s.snapshot_id }} · {{ sourceName(s.source) }} · {{ time(s.last_at,{withYear:true,withSeconds:true}) }} · {{ s.hits }} 次
            </option>
          </select>
        </label>
      </div>
      <div class="flex flex-wrap gap-1.5">
        <button
          v-for="(label,i) in filters"
          :key="label"
          class="rounded-lg px-3 py-1.5 cursor-pointer"
          :class="filter === i ? 'bg-brand-600 text-white' : 'bg-gray-100 text-gray-600 hover:bg-gray-200'"
          @click="filter=i"
        >
          {{ label }}
        </button>
      </div>
    </div>
    <div class="overflow-auto max-h-[68vh]">
      <table class="w-full min-w-[780px] table-fixed text-left">
        <thead class="sticky top-0 bg-gray-100 text-gray-600 z-10">
          <tr>
            <th class="w-[19%]">
              指标
            </th><th>账号 A</th><th>账号 B</th><th class="w-[23%]">
              站内频次与定性
            </th>
          </tr>
        </thead>
        <tbody
          v-for="g in groups"
          :key="g.group"
          class="divide-y divide-gray-100"
        >
          <tr>
            <th
              colspan="4"
              class="bg-slate-50"
            >
              <button
                class="w-full text-left cursor-pointer text-gray-700"
                :aria-expanded="!collapsed.has(g.group)"
                @click="toggle(g.group)"
              >
                {{ collapsed.has(g.group) ? '▸' : '▾' }} {{ groupNames[g.group] }} · {{ g.fields.length }}
              </button>
            </th>
          </tr>
          <template v-if="!collapsed.has(g.group)">
            <tr
              v-for="f in g.fields"
              :key="f.field"
              :class="f.classification === 'rare' ? 'bg-teal-50/60' : 'hover:bg-gray-50'"
            >
              <td class="font-semibold">
                {{ fieldNames[f.field] || '其他指标' }}<div class="font-mono text-[10px] break-all text-gray-400">
                  {{ f.field }}
                </div>
              </td>
              <td
                v-for="side in sides"
                :key="side"
              >
                <FieldValue
                  :row="f"
                  :side="side"
                  :group="g.group"
                />
              </td>
              <td class="text-[11px] text-gray-500">
                <div :class="{'font-bold text-teal-800': f.classification === 'rare', 'text-amber-800': f.classification === 'different'}">
                  {{ meanings[f.classification] }}
                </div>
                <div v-if="f.left">
                  {{ f.right && f.classification !== 'different' ? '' : 'A · ' }}{{ frequency(f.left) }}
                </div>
                <div v-if="f.right && (!f.left || f.classification === 'different')">
                  B · {{ frequency(f.right) }}
                </div>
              </td>
            </tr>
          </template>
        </tbody>
      </table>
      <p
        v-if="!count"
        class="p-6 text-center text-gray-500"
      >
        没有符合筛选条件的指标
      </p>
    </div>
  </section>
</template>

<style scoped>
th, td { padding: 10px 14px; vertical-align: top; }
</style>
