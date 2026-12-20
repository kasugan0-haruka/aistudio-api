<script setup lang="ts">
import { ref, watch } from 'vue'
import { Plus, Trash2 } from 'lucide-vue-next'

interface BucketRow {
  id: number
  pattern: string
  limit: number
}

const props = defineProps<{
  modelValue: Record<string, number>
}>()

const emit = defineEmits<{
  'update:modelValue': [value: Record<string, number>]
}>()

let rowSeq = 0
const rows = ref<BucketRow[]>([])
let syncingFromInternal = false

function dictToRows(map: Record<string, number>): BucketRow[] {
  return Object.entries(map || {}).map(([pattern, limit]) => ({
    id: ++rowSeq,
    pattern,
    limit: Math.max(0, Number(limit) || 0),
  }))
}

watch(
  () => props.modelValue,
  (next) => {
    if (syncingFromInternal) {
      syncingFromInternal = false
      return
    }
    rows.value = dictToRows(next)
  },
  { immediate: true, deep: true }
)

function emitRows() {
  const out: Record<string, number> = {}
  for (const r of rows.value) {
    const pat = r.pattern.trim()
    const lim = Math.max(0, Math.floor(Number(r.limit) || 0))
    if (!pat) continue
    if (pat === '*' && lim === 0) continue
    out[pat] = lim
  }
  syncingFromInternal = true
  emit('update:modelValue', out)
}

function addRow(pattern = '', limit = 20) {
  rows.value.push({
    id: ++rowSeq,
    pattern,
    limit,
  })
  if (pattern) emitRows()
}

function removeRow(id: number) {
  rows.value = rows.value.filter((r) => r.id !== id)
  emitRows()
}
</script>

<template>
  <div class="space-y-2.5">
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div class="flex flex-wrap items-center gap-1.5">
        <button
          type="button"
          class="inline-flex items-center gap-1 px-2.5 py-1 text-xs font-medium bg-white border border-gray-200 hover:bg-gray-50 text-gray-700 rounded-lg transition-colors cursor-pointer"
          @click="addRow('', 50)"
        >
          <Plus class="w-3.5 h-3.5 text-brand-600" />
          <span>添加分桶行</span>
        </button>
        <button
          type="button"
          class="px-2 py-1 text-[11px] font-mono bg-gray-100 hover:bg-gray-200/80 text-gray-600 rounded-lg transition-colors cursor-pointer"
          @click="addRow('*carbon*', 15)"
        >
          + *carbon* (15次)
        </button>
        <button
          type="button"
          class="px-2 py-1 text-[11px] font-mono bg-gray-100 hover:bg-gray-200/80 text-gray-600 rounded-lg transition-colors cursor-pointer"
          @click="addRow('ge/*', 30)"
        >
          + ge/* (30次)
        </button>
        <button
          type="button"
          class="px-2 py-1 text-[11px] font-mono bg-gray-100 hover:bg-gray-200/80 text-gray-600 rounded-lg transition-colors cursor-pointer"
          @click="addRow('*', 150)"
        >
          + * 兜底 (150次)
        </button>
      </div>
    </div>

    <div
      v-if="rows.length === 0"
      class="text-xs text-gray-400 bg-gray-50 border border-dashed border-gray-200 rounded-xl px-3 py-2.5"
    >
      未设置按模型分桶限额（仅受上方「总请求次数上限」约束；仅在真实成功响应后计费扣减）。
    </div>

    <div
      v-else
      class="space-y-2"
    >
      <div
        v-for="row in rows"
        :key="row.id"
        class="flex items-center gap-2"
      >
        <input
          v-model="row.pattern"
          type="text"
          autocorrect="off"
          autocapitalize="none"
          spellcheck="false"
          placeholder="模型匹配 (如 *carbon*, ge/*, *)"
          class="flex-1 px-3 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl focus:outline-none focus:ring-2 focus:ring-brand-500/30 focus:border-brand-500"
          @input="emitRows"
        >
        <div class="flex items-center gap-1.5 shrink-0">
          <input
            v-model.number="row.limit"
            type="number"
            min="0"
            step="1"
            class="w-24 px-3 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl focus:outline-none focus:ring-2 focus:ring-brand-500/30 focus:border-brand-500 tabular-nums"
            @input="emitRows"
          >
          <span class="text-xs text-gray-500">次</span>
        </div>
        <button
          type="button"
          class="p-1.5 text-gray-400 hover:text-rose-600 hover:bg-rose-50 rounded-lg transition-colors cursor-pointer"
          title="移除该分桶"
          @click="removeRow(row.id)"
        >
          <Trash2 class="w-4 h-4" />
        </button>
      </div>
    </div>
  </div>
</template>
