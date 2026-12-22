<script setup lang="ts">
import { computed } from 'vue'
import ConfigSwitch from './ConfigSwitch.vue'
import ConfigTagList from './ConfigTagList.vue'
import type { ModelCatalogConfig } from './types.ts'

const props = defineProps<{ modelValue: ModelCatalogConfig }>()
const emit = defineEmits<{ 'update:modelValue': [value: ModelCatalogConfig] }>()
const variants = ['流式', '假流式', '抗截断']
const aliases: Record<string, string> = {
  stream: '流式', fake: '假流式', fake_stream: '假流式', nt: '抗截断', anti_truncation: '抗截断',
}
function update(changes: ModelCatalogConfig) {
  emit('update:modelValue', { ...props.modelValue, ...changes })
}
const enabled = computed({
  get: () => (props.modelValue.enabled_variants ?? variants).map(v => aliases[v.toLowerCase()] ?? v),
  set: (values: string[]) => update({ enabled_variants: [...new Set(values)] }),
})
</script>

<template>
  <div class="space-y-5">
    <div class="grid gap-3 md:grid-cols-2">
      <ConfigSwitch
        label="下发基础模型"
        description="显示原始模型名，也包括图像、语音等专用模型。"
        :model-value="modelValue.expose_base_models ?? true"
        @update:model-value="update({ expose_base_models: $event })"
      />
      <ConfigSwitch
        label="下发 :xhigh 档位"
        description="仅为上游明确支持 XHIGH 的对话模型添加此档位。"
        :model-value="modelValue.expose_xhigh ?? true"
        @update:model-value="update({ expose_xhigh: $event })"
      />
    </div>
    <fieldset class="space-y-2 text-xs text-gray-700">
      <legend class="font-semibold">
        对话模型渠道
      </legend>
      <div class="flex flex-wrap gap-3">
        <label
          v-for="variant in variants"
          :key="variant"
          class="flex cursor-pointer items-center gap-2 rounded-lg border border-gray-200 px-3 py-2"
        >
          <input
            v-model="enabled"
            type="checkbox"
            :value="variant"
            class="accent-brand-600"
          >
          {{ variant }}
        </label>
      </div>
      <p class="text-gray-500">
        假流式会在生成结束后分段发送。抗截断通过官方单字段 JSON 结构化输出实时剥壳流式传输，仅为支持结构化输出的对话模型下发此渠道。
      </p>
    </fieldset>
    <div class="space-y-4 rounded-xl border border-gray-200 p-4">
      <ConfigTagList
        label="仅下发匹配项"
        description="留空表示全部下发"
        placeholder="例如 gemini-4-*，按回车添加"
        :model-value="modelValue.include_models"
        @update:model-value="update({ include_models: $event.map(String) })"
      />
      <ConfigTagList
        label="排除匹配项"
        description="优先于上方规则"
        placeholder="例如 *-假流式*，按回车添加"
        :model-value="modelValue.exclude_models"
        @update:model-value="update({ exclude_models: $event.map(String) })"
      />
      <p class="text-xs leading-5 text-gray-500">
        可填完整模型名、前缀（gemma-）、关键词（neon）或通配符（*、?）。
        完整基础模型名会同时匹配其变体。规则只影响模型目录与详情查询。
      </p>
    </div>
  </div>
</template>
