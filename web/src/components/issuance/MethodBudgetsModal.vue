<script setup lang="ts">
import { ref, watch } from 'vue'
import { distributionApi } from '@/api/distribution.ts'
import type { MethodBudgetsConfig } from '@/types/distribution.ts'
import { useToastStore } from '@/stores/toast.ts'
import Modal from '@/components/ui/Modal.vue'
import Button from '@/components/ui/Button.vue'
import ModelQuotaBucketsField from '@/components/distribution/ModelQuotaBucketsField.vue'
import { Shield } from 'lucide-vue-next'

const props = defineProps<{
  modelValue: boolean
}>()

const emit = defineEmits<{
  'update:modelValue': [val: boolean]
}>()

const toast = useToastStore()
const loading = ref(false)
const saving = ref(false)
const gameEnabled = ref(false)
const gameDailyModelCaps = ref<Record<string, number>>({})
const rawBudgets = ref<MethodBudgetsConfig>({})

async function loadBudgets() {
  loading.value = true
  try {
    const res = await distributionApi.getMethodBudgets()
    rawBudgets.value = res || {}
    const gameCfg = res?.game
    gameEnabled.value = Boolean(gameCfg?.enabled)
    gameDailyModelCaps.value = { ...(gameCfg?.daily_model_caps || { 'gemini-4-carbon': 100 }) }
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '加载自动发放预算闸配置失败')
  } finally {
    loading.value = false
  }
}

watch(
  () => props.modelValue,
  (open) => {
    if (open) {
      void loadBudgets()
    }
  }
)

async function handleSave() {
  saving.value = true
  try {
    const payload: MethodBudgetsConfig = {
      ...rawBudgets.value,
      game: {
        enabled: gameEnabled.value,
        daily_model_caps: gameDailyModelCaps.value,
      },
    }
    await distributionApi.updateMethodBudgets(payload)
    toast.success('自动发放方法级每日预算闸已保存')
    emit('update:modelValue', false)
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '保存预算闸失败')
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <Modal
    :model-value="modelValue"
    title="自动发放 / 外部活动每日预算安全闸"
    max-width="lg"
    @update:model-value="emit('update:modelValue', $event)"
  >
    <div
      v-if="loading"
      class="py-8 text-center text-xs text-gray-400"
    >
      正在读取预算安全闸配置…
    </div>

    <div
      v-else
      class="space-y-4"
    >
      <div class="p-3.5 rounded-xl bg-blue-50/60 border border-blue-200/70 text-xs text-blue-900 flex items-start gap-2.5">
        <Shield class="w-4 h-4 text-blue-600 shrink-0 mt-0.5" />
        <div class="leading-relaxed">
          预留给未来外部小游戏或自动化钩子（<code>source_type = "game"</code>）的硬性安全护栏：除强制校验幂等键外，任何自动渠道单配额日累计发出的某模型次数绝不允许超过下方硬上限，防止异常脚本刷穿号池。
        </div>
      </div>

      <label class="flex items-center justify-between p-3.5 rounded-xl bg-gray-50 border border-gray-200/80 cursor-pointer">
        <div>
          <div class="text-xs font-bold text-gray-900">
            允许 <code>source_type="game"</code> 自动发放接口调用
          </div>
          <div class="text-[11px] text-gray-500 mt-0.5">
            日常未接入网页小游戏前建议保持关闭
          </div>
        </div>
        <input
          v-model="gameEnabled"
          type="checkbox"
          class="w-4 h-4 rounded accent-emerald-600"
        >
      </label>

      <div class="space-y-2">
        <div class="text-xs font-bold text-gray-800">
          单配额日每模型自动发放硬上限 (daily_model_caps)
        </div>
        <ModelQuotaBucketsField v-model="gameDailyModelCaps" />
      </div>
    </div>

    <template #footer>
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
        @click="handleSave"
      >
        保存安全闸配置
      </Button>
    </template>
  </Modal>
</template>
