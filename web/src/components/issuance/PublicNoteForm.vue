<script setup lang="ts">
import { computed, reactive, ref } from 'vue'
import type { PublicNote, PublicNoteInput } from '@/types/distribution.ts'
import { beijingDatetimeLocalToUnix, getBeijing16TargetUnix, unixToBeijingDatetimeLocal } from '@/utils/beijingTime.ts'
import Button from '@/components/ui/Button.vue'

const props = defineProps<{ note?: PublicNote; busy: boolean }>()
const emit = defineEmits<{ save: [value: PublicNoteInput]; cancel: [] }>()
const draft = reactive({
  content: props.note?.content ?? '', author: props.note?.author ?? '',
  model: props.note?.model ?? '', amount: props.note?.amount ?? 0,
})
const length = computed(() => Array.from(draft.content.trim()).length)
const term = ref(props.note ? 'keep' : 'day')
const custom = ref(unixToBeijingDatetimeLocal(props.note?.expires_at))

function submit() {
  const value: PublicNoteInput = { ...draft, amount: Number(draft.amount) }
  if (term.value === 'custom') value.expires_at = beijingDatetimeLocalToUnix(custom.value)
  if (term.value === 'next16') value.expires_at = getBeijing16TargetUnix('next16')
  if (term.value === 'forever') value.expires_at = null
  if (term.value === 'now') value.expires_at = Date.now() / 1000
  if (term.value === 'day' && props.note) value.expires_at = Date.now() / 1000 + 86400
  emit('save', value)
}
</script>

<template>
  <form
    class="flex flex-wrap items-end gap-2 rounded-xl bg-slate-50 p-3"
    @submit.prevent="submit"
  >
    <label class="grow basis-60">
      寄语 <span
        class="float-right tabular-nums"
        :class="length > 20 ? 'text-rose-600' : 'text-gray-400'"
      >{{ length }} / 20</span>
      <input
        v-model="draft.content"
        required
        placeholder="写一句想分享的话"
      >
    </label>
    <label class="basis-32">署名
      <input
        v-model="draft.author"
        placeholder="公益站寄语"
      >
    </label>
    <label class="basis-44">关联模型
      <input
        v-model.trim="draft.model"
        list="note-models"
        placeholder="可选"
      >
    </label>
    <label class="basis-20">次数
      <input
        v-model.number="draft.amount"
        type="number"
        min="0"
        step="1"
      >
    </label>
    <label>有效期
      <select v-model="term">
        <option
          v-if="note"
          value="keep"
        >保持原有效期</option>
        <option value="day">保留 24h（1 个额度日）</option>
        <option value="next16">本额度日 16:00</option>
        <option value="forever">长期保留</option>
        <option value="custom">自定义时间</option>
        <option
          v-if="note"
          value="now"
        >立即过期</option>
      </select>
    </label>
    <label v-if="term === 'custom'">到期时间（北京）
      <input
        v-model="custom"
        required
        type="datetime-local"
      >
    </label>
    <Button
      type="submit"
      variant="primary"
      :disabled="busy || !length || length > 20"
    >
      {{ note ? '保存' : '＋ 添加' }}
    </Button>
    <Button
      v-if="note"
      :disabled="busy"
      @click="emit('cancel')"
    >
      取消
    </Button>
  </form>
</template>

<style scoped>
input, select { display: block; width: 100%; height: 34px; margin-top: 6px; border: 1px solid #e2e8f0; border-radius: 9px; background: white; padding: 0 9px; }
</style>
