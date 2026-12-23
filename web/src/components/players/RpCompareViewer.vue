<script setup lang="ts">
import { computed, ref, shallowRef, watch } from 'vue'
import { distributionApi } from '@/api/distribution.ts'
import type { EvidenceComparison, PlayerPair, RpComparison, Side } from '@/types/distribution.ts'
import { usePrivacyStore } from '@/stores/privacy.ts'
import { sides, sideLabel, slotLabel } from './evidence.ts'
import SlotPins from './SlotPins.vue'
import RpResult from './RpResult.vue'

const props = defineProps<{ data: EvidenceComparison; pair: PlayerPair }>()
defineEmits<{ released: [] }>()
const privacy = usePrivacyStore()
const chosen = ref<Record<Side,string>>({left:'',right:''})
const retry = ref(0)
const recommended = computed(() => {
  const first = props.data.recommendations.find(pair =>
    sides.every(side => props.data.rp_slots[side].some(slot =>
      (slot.has_body || slot.has_output) && slot.request_id === pair[props.pair[side === 'left' ? 'left_player_id' : 'right_player_id']]
    ))
  )
  return {
    left: first?.[props.pair.left_player_id] || '',
    right: first?.[props.pair.right_player_id] || '',
  }
})
watch(() => props.data, () => {
  function select(side: Side) {
    const slots = props.data.rp_slots[side].filter(slot => slot.has_body || slot.has_output)
    const has = (id: string) => slots.some(slot => slot.request_id === id)
    if (has(recommended.value[side])) return recommended.value[side]
    return has(chosen.value[side]) ? chosen.value[side] : slots[0]?.request_id || ''
  }
  const next = { left: select('left'), right: select('right') }
  if (next.left === chosen.value.left && next.right === chosen.value.right) retry.value++
  else chosen.value = next
}, { immediate: true })

const options = computed(() => {
  function list(side: Side) {
    const slots = props.data.rp_slots[side]
    const items = slots.map((slot,i) => ({
      id: slot.request_id, disabled: !slot.has_body && !slot.has_output,
      label: (slot.request_id === recommended.value[side] ? '推荐 · ' : '') + '#' + (i+1) + ' · ' + slotLabel(slot, privacy.screenshotMode),
    }))
    return items
  }
  return { left: list('left'), right: list('right') }
})
function pins(side: Side) {
  return props.data.rp_slots[side].find(s => s.request_id === chosen.value[side])?.pins ?? []
}
const payload = shallowRef<RpComparison>()
const loading = ref(false)
const error = ref('')

watch([() => privacy.screenshotMode, () => chosen.value.left, () => chosen.value.right, retry],
  async ([masked, left, right], _, cleanup) => {
    payload.value = undefined
    error.value = ''
    loading.value = false
    if (masked || !left || !right) return
    const controller = new AbortController()
    cleanup(() => controller.abort())
    loading.value = true
    try {
      const result = await distributionApi.comparePayloads({
        ...props.pair, left_request_id: left, right_request_id: right,
      }, controller.signal)
      if (!controller.signal.aborted && !privacy.screenshotMode) payload.value = result
    } catch {
      if (!controller.signal.aborted) error.value = '原文不可用或已过保留期，请切换样本或重试。'
    } finally {
      if (!controller.signal.aborted) loading.value = false
    }
  }, { immediate: true, flush: 'sync' })
</script>

<template>
  <section class="bg-white p-4 rounded-2xl border border-gray-200 shadow-xs space-y-4">
    <h2 class="text-sm font-bold">
      RP 请求与网关输出
    </h2>
    <p
      v-if="privacy.screenshotMode"
      class="bg-amber-50 text-amber-900 p-4 rounded-xl"
    >
      截图隐私模式已开启，RP 对话原文已隐藏；关闭截图模式后重新加载
    </p>
    <template v-else>
      <div class="grid gap-3 md:grid-cols-2">
        <div
          v-for="side in sides"
          :key="side"
          class="min-w-0 space-y-2"
        >
          <b>账号 {{ sideLabel[side] }} · {{ data.rp_slots[side].length }} 个留存样本</b>
          <select
            v-model="chosen[side]"
            class="w-full rounded-xl p-2 border border-gray-200"
            :aria-label="'账号 ' + sideLabel[side] + ' 样本'"
          >
            <option
              v-if="!options[side].length"
              value=""
            >
              暂无样本
            </option>
            <option
              v-for="item in options[side]"
              :key="item.id"
              :value="item.id"
              :disabled="item.disabled"
            >
              {{ item.label }}
            </option>
          </select>
          <div class="text-gray-500 break-words">
            {{ options[side].find(o => o.id === chosen[side])?.label }}
          </div>
          <SlotPins
            :pins="pins(side)"
            :peer="side === 'left' ? pair.right_player_id : pair.left_player_id"
            @released="$emit('released')"
          />
        </div>
      </div>
      <p
        v-if="loading"
        class="text-gray-500"
      >
        正在对齐留存原文…
      </p>
      <p
        v-else-if="error"
        class="text-rose-800"
      >
        {{ error }} <button
          class="underline"
          @click="retry++"
        >
          重试
        </button>
      </p>
      <RpResult
        v-else-if="payload"
        :payload="payload"
      />
      <p
        v-else
        class="text-gray-500"
      >
        两侧均有留存请求或回复后即可对照。
      </p>
    </template>
  </section>
</template>
