<script setup lang="ts">
import { computed, ref } from 'vue'
import type { AvailableModelsCatalog } from '@/types/distribution.ts'
import { Check, Plus, Sparkles, X } from 'lucide-vue-next'

interface Props {
  modelValue: string[]
  catalog: AvailableModelsCatalog | null
  loading?: boolean
  allLabel?: string
}

const props = withDefaults(defineProps<Props>(), {
  loading: false,
  allLabel: '开放全部模型 (*)',
})

const emit = defineEmits<{
  'update:modelValue': [value: string[]]
}>()

const customPatternInput = ref('')

const isAllModels = computed(() => {
  return !props.modelValue.length || props.modelValue.includes('*')
})

const customList = computed(() => {
  return props.modelValue.filter((m) => m !== '*' && m.trim() !== '')
})

const quickPatterns = [
  { pattern: 'gemini-*', label: '全部 PG (gemini-*)' },
  { pattern: 'ge/*', label: '全部 GE (ge/*)' },
  { pattern: '*flash*', label: 'PG Flash (*flash*)' },
  { pattern: '*carbon*', label: 'PG Carbon (*carbon*)' },
  { pattern: '*neon*', label: 'PG Neon (*neon*)' },
]

function setMode(all: boolean) {
  if (all) {
    emit('update:modelValue', ['*'])
  } else {
    const existing = customList.value
    if (existing.length > 0) {
      emit('update:modelValue', [...existing])
    } else {
      const firstPg = props.catalog?.pg_models?.[0]?.id
      emit('update:modelValue', firstPg ? [firstPg] : ['gemini-*'])
    }
  }
}

function toggleItem(id: string) {
  const clean = id.trim()
  if (!clean) return
  const set = new Set(customList.value)
  if (set.has(clean)) {
    set.delete(clean)
  } else {
    set.add(clean)
  }
  emit('update:modelValue', Array.from(set))
}

function addCustomPattern() {
  const raw = customPatternInput.value.trim()
  if (!raw) return
  const parts = raw
    .split(',')
    .map((p) => p.trim())
    .filter(Boolean)
  if (!parts.length) return
  if (parts.includes('*')) {
    customPatternInput.value = ''
    emit('update:modelValue', ['*'])
    return
  }
  const set = new Set(customList.value)
  for (const p of parts) {
    set.add(p)
  }
  customPatternInput.value = ''
  emit('update:modelValue', Array.from(set))
}

function handleCustomKeydown(e: KeyboardEvent) {
  if (e.isComposing) return
  if (e.key === 'Enter') {
    e.preventDefault()
    addCustomPattern()
  }
}

function selectAllChannel(channel: 'pg' | 'ge') {
  const set = new Set(customList.value)
  const items = channel === 'pg' ? props.catalog?.pg_models || [] : props.catalog?.ge_models || []
  for (const item of items) {
    set.add(item.bare_id || item.id)
  }
  emit('update:modelValue', Array.from(set))
}

function clearChannel(channel: 'pg' | 'ge') {
  const items = channel === 'pg' ? props.catalog?.pg_models || [] : props.catalog?.ge_models || []
  const channelSet = new Set(items.flatMap((i) => [i.id, i.bare_id || i.id]))
  const next = customList.value.filter((x) => !channelSet.has(x))
  emit('update:modelValue', next)
}
</script>

<template>
  <div class="space-y-3">
    <!-- Mode Switch -->
    <div class="inline-flex p-1 bg-gray-100 rounded-xl border border-gray-200/70">
      <button
        type="button"
        class="px-3.5 py-1.5 rounded-lg text-xs font-semibold transition-all cursor-pointer"
        :class="
          isAllModels
            ? 'bg-white text-brand-700 shadow-2xs ring-1 ring-gray-200/80'
            : 'text-gray-600 hover:text-gray-900'
        "
        @click="setMode(true)"
      >
        {{ allLabel }}
      </button>
      <button
        type="button"
        class="px-3.5 py-1.5 rounded-lg text-xs font-semibold transition-all cursor-pointer"
        :class="
          !isAllModels
            ? 'bg-white text-brand-700 shadow-2xs ring-1 ring-gray-200/80'
            : 'text-gray-600 hover:text-gray-900'
        "
        @click="setMode(false)"
      >
        自定义勾选模型 / 通配符
      </button>
    </div>

    <div
      v-if="isAllModels"
      class="px-3.5 py-2.5 rounded-xl bg-emerald-50/70 border border-emerald-200/70 text-xs text-emerald-800 flex items-center gap-2"
    >
      <Sparkles class="w-3.5 h-3.5 text-emerald-600 shrink-0" />
      <span>当前允许访问全部可用 PG 号池模型与同机 GE 通道模型（<code>*</code>）。</span>
    </div>

    <!-- Custom Whitelist Panel -->
    <div
      v-else
      class="p-3.5 rounded-xl bg-gray-50/80 border border-gray-200/80 space-y-3"
    >
      <!-- Quick Glob Chips -->
      <div class="space-y-1.5">
        <div class="text-[11px] font-semibold text-gray-500">
          快捷通配符规则
        </div>
        <div class="flex flex-wrap gap-1.5">
          <button
            v-for="qp in quickPatterns"
            :key="qp.pattern"
            type="button"
            class="inline-flex items-center gap-1 px-2.5 py-1 rounded-lg text-xs font-mono border transition-colors cursor-pointer"
            :class="
              customList.includes(qp.pattern)
                ? 'bg-brand-50 text-brand-700 border-brand-300 font-semibold'
                : 'bg-white text-gray-600 border-gray-200 hover:border-gray-300'
            "
            @click="toggleItem(qp.pattern)"
          >
            <Check
              v-if="customList.includes(qp.pattern)"
              class="w-3 h-3 text-brand-600"
            />
            <span>{{ qp.label }}</span>
          </button>
        </div>
      </div>

      <!-- Custom Glob Tag Input -->
      <div class="flex items-center gap-2">
        <input
          v-model="customPatternInput"
          type="text"
          autocorrect="off"
          autocapitalize="none"
          spellcheck="false"
          placeholder="自定义匹配（如 gemini-3.8-flash*, *carbon*, ge/*pro*）"
          class="flex-1 px-3 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl focus:outline-none focus:ring-2 focus:ring-brand-500/30 focus:border-brand-500"
          @keydown="handleCustomKeydown"
        >
        <button
          type="button"
          class="inline-flex items-center gap-1 px-3 py-1.5 text-xs font-medium bg-white border border-gray-200 hover:bg-gray-100 text-gray-700 rounded-xl transition-colors cursor-pointer"
          @click="addCustomPattern"
        >
          <Plus class="w-3.5 h-3.5" />
          <span>添加</span>
        </button>
      </div>

      <!-- Active Selected Pills -->
      <div
        v-if="customList.length > 0"
        class="flex flex-wrap gap-1.5 pt-0.5"
      >
        <span
          v-for="pat in customList"
          :key="pat"
          class="inline-flex items-center gap-1 px-2 py-0.5 rounded-md text-[11px] font-mono font-medium border"
          :class="
            pat.startsWith('ge/')
              ? 'bg-blue-50 text-blue-700 border-blue-200/80'
              : 'bg-emerald-50 text-emerald-700 border-emerald-200/80'
          "
        >
          <span>{{ pat }}</span>
          <button
            type="button"
            class="hover:opacity-75 p-0.5 cursor-pointer"
            title="移除该规则"
            @click="toggleItem(pat)"
          >
            <X class="w-3 h-3" />
          </button>
        </span>
      </div>
      <div
        v-else
        class="text-xs text-rose-600 font-medium"
      >
        请至少勾选或添加 1 项允许的模型规则
      </div>

      <!-- Grouped Model Checkboxes (PG vs GE) -->
      <div class="grid grid-cols-1 md:grid-cols-2 gap-3 pt-1">
        <!-- PG Models -->
        <div class="bg-white border border-gray-200/80 rounded-xl p-2.5 flex flex-col">
          <div class="flex items-center justify-between pb-2 mb-2 border-b border-gray-100">
            <span class="text-xs font-semibold text-gray-800">
              PG 号池模型 ({{ catalog?.pg_models?.length || 0 }})
            </span>
            <div class="flex items-center gap-2 text-[11px]">
              <button
                type="button"
                class="text-brand-600 hover:underline cursor-pointer"
                @click="selectAllChannel('pg')"
              >
                全选
              </button>
              <button
                type="button"
                class="text-gray-400 hover:text-gray-600 cursor-pointer"
                @click="clearChannel('pg')"
              >
                清空
              </button>
            </div>
          </div>

          <div
            v-if="loading"
            class="text-xs text-gray-400 py-3 text-center"
          >
            加载模型目录中…
          </div>
          <div
            v-else-if="!catalog?.pg_models?.length"
            class="text-xs text-gray-400 py-3 text-center"
          >
            暂无已探测 PG 模型，可使用上方通配符
          </div>
          <div
            v-else
            class="max-h-40 overflow-y-auto space-y-1 pr-1"
          >
            <label
              v-for="m in catalog.pg_models"
              :key="m.id"
              class="flex items-center gap-2 px-2 py-1 rounded-lg hover:bg-gray-50 text-xs cursor-pointer select-none"
            >
              <input
                type="checkbox"
                class="rounded text-brand-600 focus:ring-brand-500 accent-emerald-600"
                :checked="customList.includes(m.id)"
                @change="toggleItem(m.id)"
              >
              <span
                class="font-mono text-gray-800 truncate"
                :title="m.id"
              >{{ m.id }}</span>
            </label>
          </div>
        </div>

        <!-- GE Models -->
        <div class="bg-white border border-gray-200/80 rounded-xl p-2.5 flex flex-col">
          <div class="flex items-center justify-between pb-2 mb-2 border-b border-gray-100">
            <span class="text-xs font-semibold text-blue-800">
              GE 通道模型 ({{ catalog?.ge_models?.length || 0 }})
            </span>
            <div class="flex items-center gap-2 text-[11px]">
              <button
                type="button"
                class="text-blue-600 hover:underline cursor-pointer"
                @click="selectAllChannel('ge')"
              >
                全选
              </button>
              <button
                type="button"
                class="text-gray-400 hover:text-gray-600 cursor-pointer"
                @click="clearChannel('ge')"
              >
                清空
              </button>
            </div>
          </div>

          <div
            v-if="loading"
            class="text-xs text-gray-400 py-3 text-center"
          >
            加载模型目录中…
          </div>
          <div
            v-else-if="!catalog?.ge_models?.length"
            class="text-xs text-gray-400 py-3 text-center"
          >
            同机 GE (:8800) 暂无返回模型，可点选 <code>ge/*</code>
          </div>
          <div
            v-else
            class="max-h-40 overflow-y-auto space-y-1 pr-1"
          >
            <label
              v-for="m in catalog.ge_models"
              :key="m.id"
              class="flex items-center gap-2 px-2 py-1 rounded-lg hover:bg-blue-50/40 text-xs cursor-pointer select-none"
            >
              <input
                type="checkbox"
                class="rounded text-blue-600 focus:ring-blue-500 accent-blue-600"
                :checked="customList.includes(m.bare_id || m.id) || customList.includes(m.id)"
                @change="toggleItem(m.bare_id || m.id)"
              >
              <span
                class="font-mono text-gray-800 truncate"
                :title="m.display_name"
              >
                {{ m.bare_id || m.id }}
              </span>
            </label>
          </div>
        </div>
      </div>
    </div>
  </div>
</template>
