<script setup lang="ts">
import { ref, watch } from 'vue'
import type { CapacityAccountBreakdown } from '@/types/distribution.ts'
import { useCapacityStore } from '@/stores/capacity.ts'
import { usePrivacyStore } from '@/stores/privacy.ts'
import { useToastStore } from '@/stores/toast.ts'
import Modal from '@/components/ui/Modal.vue'
import Button from '@/components/ui/Button.vue'
import { RotateCcw } from 'lucide-vue-next'

const props = defineProps<{
  modelValue: boolean
  account: CapacityAccountBreakdown | null
  model: string
  modelDisplayName?: string
}>()

const emit = defineEmits<{
  'update:modelValue': [val: boolean]
  calibrated: []
}>()

const capacityStore = useCapacityStore()
const privacyStore = usePrivacyStore()
const toast = useToastStore()

const actualRequests = ref<string>('')
const actualTokensWan = ref<string>('')
const saving = ref(false)

watch(
  () => [props.modelValue, props.account] as const,
  ([open, acc]) => {
    if (open && acc) {
      actualRequests.value = String(Math.max(0, acc.req_remaining))
      actualTokensWan.value =
        acc.tok_limit > 0 ? String(Math.max(0, Math.round(acc.tok_remaining / 10_000))) : ''
    }
  },
  { immediate: true }
)

async function handleSave(clear = false) {
  if (!props.account || !props.model) return
  saving.value = true
  try {
    if (clear) {
      await capacityStore.calibrateAccount({
        account_id: props.account.account_id,
        model: props.model,
        clear: true,
      })
      toast.success('已清除今日手动校准，恢复自动账本估算')
    } else {
      const reqVal = actualRequests.value.trim() !== '' ? Number(actualRequests.value) : null
      const tokVal =
        actualTokensWan.value.trim() !== ''
          ? Math.round(Number(actualTokensWan.value) * 10_000)
          : null

      if (reqVal !== null && (!Number.isFinite(reqVal) || reqVal < 0)) {
        toast.error('剩余次数必须为非负整数')
        saving.value = false
        return
      }
      if (tokVal !== null && (!Number.isFinite(tokVal) || tokVal < 0)) {
        toast.error('剩余 Token 必须为非负数')
        saving.value = false
        return
      }

      await capacityStore.calibrateAccount({
        account_id: props.account.account_id,
        model: props.model,
        actual_remaining_requests: reqVal !== null ? Math.floor(reqVal) : null,
        actual_remaining_tokens: tokVal,
        clear: false,
      })
      toast.success('本配额日余量校准已生效')
    }
    emit('calibrated')
    emit('update:modelValue', false)
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '校准配额余量失败')
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <Modal
    :model-value="modelValue"
    title="校准单号本配额日实测余量"
    max-width="md"
    @update:model-value="emit('update:modelValue', $event)"
  >
    <div
      v-if="account"
      class="space-y-4"
    >
      <div class="p-3 rounded-xl bg-gray-50 border border-gray-200/80 text-xs space-y-1">
        <div class="flex items-center justify-between">
          <span class="text-gray-500">目标账号</span>
          <strong class="font-mono text-gray-900">
            {{ privacyStore.maskAccountName(account.name, undefined, account.account_id) }} ({{ account.tier }})
          </strong>
        </div>
        <div class="flex items-center justify-between">
          <span class="text-gray-500">目标模型</span>
          <strong class="font-mono text-brand-700">{{ modelDisplayName || model }}</strong>
        </div>
        <div class="flex items-center justify-between">
          <span class="text-gray-500">当前账面估算</span>
          <span class="font-mono text-gray-700">
            剩 {{ account.req_remaining }}/{{ account.req_limit }} 次 · 等效 {{ account.effective_remaining }} 次
          </span>
        </div>
      </div>

      <div class="space-y-3">
        <div>
          <label class="block text-xs font-semibold text-gray-700 mb-1">
            实测剩余请求次数（本配额日 16:00 重置后自动失效）
          </label>
          <input
            v-model="actualRequests"
            type="number"
            min="0"
            :max="account.req_limit"
            step="1"
            class="w-full px-3.5 py-2 text-sm font-mono bg-white border border-gray-200 rounded-xl focus:outline-none focus:ring-2 focus:ring-brand-500/30 focus:border-brand-500"
          >
        </div>

        <div v-if="account.tok_limit > 0">
          <label class="block text-xs font-semibold text-gray-700 mb-1">
            实测剩余 Token（单位：万 Token，可选）
          </label>
          <div class="flex items-center gap-2">
            <input
              v-model="actualTokensWan"
              type="number"
              min="0"
              step="10"
              placeholder="留空则不覆盖 Token 计数"
              class="flex-1 px-3.5 py-2 text-sm font-mono bg-white border border-gray-200 rounded-xl focus:outline-none focus:ring-2 focus:ring-brand-500/30 focus:border-brand-500"
            >
            <span class="text-xs text-gray-500 shrink-0">万 Token</span>
          </div>
        </div>
      </div>

      <p class="text-[11px] text-gray-500 leading-relaxed">
        当你在 AI Studio 网页看到该账号剩余配额少于网关账面值（例如曾被网页手动消耗或额外暗扣）时，填入当前真实剩余值，后续调用将以此为新基准往下扣减。
      </p>
    </div>

    <template #footer>
      <div class="w-full flex items-center justify-between gap-2">
        <Button
          v-if="account?.is_calibrated"
          variant="outline"
          size="sm"
          :loading="saving"
          @click="handleSave(true)"
        >
          <RotateCcw class="w-3.5 h-3.5" />
          <span>清除校准</span>
        </Button>
        <span v-else />

        <div class="flex items-center gap-2">
          <Button
            variant="secondary"
            size="sm"
            :disabled="saving"
            @click="emit('update:modelValue', false)"
          >
            取消
          </Button>
          <Button
            variant="primary"
            size="sm"
            :loading="saving"
            @click="handleSave(false)"
          >
            保存今日校准
          </Button>
        </div>
      </div>
    </template>
  </Modal>
</template>
