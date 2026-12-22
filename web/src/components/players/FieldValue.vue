<script setup lang="ts">
import { computed } from 'vue'
import type { ComparedField, EvidenceGroup, Side } from '@/types/distribution.ts'
import { usePrivacyStore } from '@/stores/privacy.ts'
import { formatBeijingTime as time } from '@/utils/beijingTime.ts'
import { rawValue, sourceName, extraFonts } from './evidence.ts'

const props = defineProps<{ row: ComparedField; side: Side; group: EvidenceGroup }>()
const privacy = usePrivacyStore()
const cell = computed(() => props.row[props.side])
const lists = computed(() => {
  const value = cell.value?.value
  if (!Array.isArray(value) || privacy.screenshotMode) return
  const other = props.row[props.side === 'left' ? 'right' : 'left']?.value
  const set = new Set(Array.isArray(other) ? other.map(rawValue) : [])
  const items = value.map(rawValue)
  const shared = items.filter(v => set.has(v))
  return {
    items,
    shared,
    extras: props.row.field === 'fonts' ? extraFonts(shared) : [],
    unique: items.filter(v => !set.has(v)),
    comparable: Array.isArray(other),
  }
})

const display = computed(() => {
  const value = rawValue(cell.value?.value)
  if (!privacy.screenshotMode) return value
  if (props.group === 'identity') return privacy.maskDeviceId(value)
  if (props.group === 'network' && /^(?:gateway_ip|cn_direct_ip|ipv6|ipv6_prefix|webrtc_ipv[46]|dns_ip|trace_.+)$/.test(props.row.field)) return privacy.maskIp(value)
  return '已隐藏'
})
</script>

<template>
  <div
    v-if="cell"
    class="min-w-0 break-all"
  >
    <details v-if="lists">
      <summary class="cursor-pointer text-brand-800">
        {{ lists.comparable ? '共同 ' + lists.shared.length + ' · 独有 ' + lists.unique.length : '已采集 ' + lists.items.length + ' 项' }}
        <span v-if="lists.extras.length"> · 共同第三方字体 {{ lists.extras.length }}</span>
      </summary>
      <div class="flex flex-wrap gap-1 mt-2">
        <span
          v-for="(v,i) in lists.items"
          :key="i"
          class="rounded-md px-1.5 py-1"
          :class="lists.extras.includes(v) ? 'bg-teal-200 font-semibold text-teal-900' : lists.shared.includes(v) ? 'bg-teal-50 text-teal-800' : 'bg-amber-50 text-amber-900'"
        >
          {{ v }}
        </span>
      </div>
      <small v-if="lists.comparable">青色为共同项，琥珀色为单侧项</small>
    </details>
    <details v-else-if="display.length > 180">
      <summary class="cursor-pointer">
        {{ display.slice(0,100) }}… 展开
      </summary>
      <span class="whitespace-pre-wrap">{{ display }}</span>
    </details>
    <span
      v-else
      class="whitespace-pre-wrap"
    >{{ display }}</span>
    <div class="mt-1 text-[10px] text-gray-500 tabular-nums">
      {{ sourceName(cell.source) }} · {{ time(cell.first_at) }} 至 {{ time(cell.last_at) }}
    </div>
  </div>
  <span
    v-else
    class="text-gray-400"
  >未观测</span>
</template>
