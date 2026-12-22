<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { segments, labels, type Hit } from './rpText.ts'

const props = defineProps<{ text: string; hits?: Hit[]; diff?: Uint8Array; focus?: Hit }>()
const chars = computed(() => Array.from(props.text))
const size = 12000
const page = ref(0)
const total = computed(() => Math.max(1,Math.ceil(chars.value.length / size)))
watch([() => props.text, () => props.focus], ([text, focus], [previous]) => {
  if (focus) page.value = Math.floor(focus.start / size)
  else if (text !== previous) page.value = 0
}, { immediate: true })
const parts = computed(() => {
  const offset = page.value * size
  return segments(chars.value.slice(offset,offset+size), offset, props.hits ?? [], props.diff, props.focus)
})
</script>

<template>
  <div>
    <div
      v-if="total > 1"
      class="flex flex-wrap items-center gap-2 py-2 text-[11px] text-gray-600"
    >
      <span>{{ chars.length.toLocaleString() }} 字 · 分页加载 {{ page+1 }}/{{ total }}</span>
      <button
        :disabled="!page"
        @click="page=0"
      >
        展开开头
      </button>
      <button
        :disabled="!page"
        @click="page--"
      >
        上一页
      </button>
      <button
        :disabled="page+1>=total"
        @click="page++"
      >
        下一页
      </button>
    </div>
    <div
      :key="page"
      class="font-mono text-xs leading-6 whitespace-pre-wrap max-h-96 overflow-auto p-1 [overflow-wrap:anywhere]"
    >
      <template
        v-for="(part,i) in parts"
        :key="i"
      >
        <mark
          v-if="part.color"
          :data-focus="part.active || undefined"
          :title="part.kind ? labels[part.kind] : '差异'"
          :class="[part.color, { 'underline decoration-amber-600 decoration-2': part.changed, 'ring-2 ring-brand-600': part.active }]"
        >{{ part.text }}</mark>
        <span v-else>{{ part.text }}</span>
      </template>
    </div>
  </div>
</template>

<style scoped>
button { color: var(--color-brand-700); cursor: pointer; }
button:disabled { color: #9ca3af; cursor: default; }
</style>
