<script setup lang="ts">
import { ref } from 'vue'
import { distributionApi } from '@/api/distribution.ts'
import { useConfirm } from '@/composables/useConfirm.ts'
import { useToastStore } from '@/stores/toast.ts'
import { usePrivacyStore } from '@/stores/privacy.ts'
import type { RpSlotItem } from '@/types/distribution.ts'
import { formatBeijingTime as time } from '@/utils/beijingTime.ts'

const props = defineProps<{ pins: RpSlotItem['pins']; peer?: string }>()
const emit = defineEmits<{ released: [] }>()
const { confirm } = useConfirm()
const toast = useToastStore()
const privacy = usePrivacyStore()
const busy = ref(false)

async function release(pin: RpSlotItem['pins'][number]) {
  if (!await confirm({
    title: '解除 ' + pin.rule_code + ' 物证固定',
    message: '解除后将立即执行留存清理，超出滚动槽的原文可能永久丢失。确认解除这条固定吗？',
    confirmText: '确认解除', variant: 'danger',
  }) || privacy.screenshotMode) return
  if (props.peer && pin.peer_player_id !== props.peer) return
  busy.value = true
  try {
    await distributionApi.releaseEvidencePin(pin.pin_id)
    toast.success('已解除固定')
    emit('released')
  } catch {
    toast.error('解除失败，请刷新核对固定状态')
  } finally {
    busy.value = false
  }
}
</script>

<template>
  <div
    v-for="pin in pins"
    :key="pin.pin_id"
    class="flex flex-wrap items-center gap-2 mt-1 text-xs text-amber-800"
  >
    📌 {{ pin.rule_code }} · {{ time(pin.created_at) }} 至 {{ time(pin.expires_at) }}
    · 对方 {{ privacy.maskPlayerName(pin.peer_player_id, pin.peer_player_id) }}
    <span v-if="peer && pin.peer_player_id !== peer">与另一账号关联固定</span>
    <button
      v-else-if="!privacy.screenshotMode"
      class="underline cursor-pointer"
      :disabled="busy"
      @click="release(pin)"
    >
      解除固定
    </button>
  </div>
</template>
