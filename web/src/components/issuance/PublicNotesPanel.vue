<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { distributionApi as api } from '@/api/distribution.ts'
import type { ClearNotes, NoteStatus, PublicNote, PublicNoteInput } from '@/types/distribution.ts'
import { useConfirm } from '@/composables/useConfirm.ts'
import { usePolling } from '@/composables/usePolling.ts'
import { useToastStore } from '@/stores/toast.ts'
import { formatBeijingTime } from '@/utils/beijingTime.ts'
import Button from '@/components/ui/Button.vue'
import PublicNoteForm from './PublicNoteForm.vue'

defineProps<{ models: string[] }>()
const { confirm } = useConfirm()
const toast = useToastStore()
const query = ref('')
const status = ref<NoteStatus>('all')
const notes = ref<PublicNote[]>([])
const selected = ref<number[]>([])
const editing = ref<number>()
const busy = ref(false)
const added = ref(0)
const now = ref(Date.now() / 1000)
const expired = (note: PublicNote) => note.expires_at !== null && note.expires_at <= now.value
const allSelected = computed(() => notes.value.length > 0 && selected.value.length === notes.value.length)
let version = 0

async function refresh() {
  const current = ++version
  try {
    const { items } = await api.getPublicNotes(query.value.trim(), status.value)
    if (current !== version) return
    now.value = Date.now() / 1000
    notes.value = items
    const ids = new Set(items.map(item => item.id))
    selected.value = selected.value.filter(id => ids.has(id))
    if (editing.value && !ids.has(editing.value)) editing.value = undefined
  } catch {
    if (current === version) toast.error('文本库刷新失败，请稍后重试')
  }
}

usePolling(refresh, 12000)
watch([query, status], (_, __, cleanup) => {
  version++
  selected.value = []
  const timer = window.setTimeout(refresh, 180)
  cleanup(() => clearTimeout(timer))
})

async function perform(action: () => Promise<unknown>, message: string) {
  if (busy.value) return
  busy.value = true
  try {
    await action()
    toast.success(message)
    await refresh()
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '操作失败')
  } finally {
    busy.value = false
  }
}

function save(value: PublicNoteInput, id?: number) {
  void perform(async () => {
    if (id) {
      await api.editPublicNote(id, value)
      editing.value = undefined
    } else {
      await api.addPublicNote(value)
      added.value++
    }
  }, id ? '已更新寄语' : '已添加寄语')
}

function renew(note: PublicNote, forever = false) {
  const expires_at = forever ? null : Math.max(note.expires_at ?? 0, Date.now() / 1000) + 86400
  void perform(() => api.editPublicNote(note.id, { expires_at }), forever ? '已设为长期保留' : '已延长 1 个额度日')
}

async function remove(target: PublicNote | ClearNotes) {
  const title = 'id' in target ? '删除寄语' : 'ids' in target ? '删除选中' :
    target.scope === 'expired' ? '清理过期' : '一键清空文本库'
  const subject = 'id' in target ? '「' + target.content + '」' : 'ids' in target ? '选中的 ' + target.ids.length + ' 条寄语' :
    target.scope === 'expired' ? '库中所有已过期寄语（不受搜索条件限制）' : '整个文本库，包含未显示的寄语'
  if (await confirm({ title, message: '确认删除' + subject + '？此操作无法撤销。', variant: 'danger', confirmText: title })) {
    await perform(() => 'id' in target ? api.deletePublicNote(target.id) : api.clearPublicNotes(target), '已删除寄语')
  }
}
</script>

<template>
  <section class="space-y-4 min-w-0">
    <div class="flex flex-wrap items-center gap-2">
      <h3 class="text-sm font-bold text-gray-900 mr-auto">
        💬 底部滑动文本库
      </h3>
      <Button
        size="sm"
        :disabled="busy || !selected.length"
        @click="remove({ ids: selected })"
      >
        删除选中 ({{ selected.length }})
      </Button>
      <Button
        size="sm"
        :disabled="busy"
        @click="remove({ scope: 'expired' })"
      >
        清理过期
      </Button>
      <Button
        size="sm"
        variant="danger"
        :disabled="busy"
        @click="remove({ scope: 'all' })"
      >
        一键清空文本库
      </Button>
    </div>
    <datalist id="note-models">
      <option
        v-for="name in models"
        :key="name"
        :value="name"
      />
    </datalist>
    <PublicNoteForm
      :key="added"
      :busy="busy"
      @save="save"
    />
    <div class="flex flex-wrap items-center gap-3">
      <input
        v-model="query"
        type="search"
        class="grow rounded-lg border border-gray-200 px-3 py-2"
        aria-label="检索寄语"
        placeholder="搜索文本、署名、模型或 Discord ID"
      >
      <select
        v-model="status"
        aria-label="展示状态"
        class="rounded-lg border border-gray-200 px-3 py-2"
      >
        <option value="all">
          全部
        </option>
        <option value="active">
          展示中
        </option>
        <option value="expired">
          已过期
        </option>
      </select>
      <label class="flex gap-1 items-center">
        <input
          type="checkbox"
          :checked="allSelected"
          :indeterminate="selected.length > 0 && !allSelected"
          @change="selected = allSelected ? [] : notes.map(n => n.id)"
        >
        全选 {{ notes.length }} 条
      </label>
    </div>
    <p
      v-if="!notes.length"
      class="py-5 text-center text-gray-400"
    >
      没有符合条件的寄语
    </p>
    <ul class="divide-y divide-gray-100 max-h-[32rem] overflow-y-auto">
      <li
        v-for="note in notes"
        :key="note.id"
        class="py-3"
      >
        <PublicNoteForm
          v-if="editing === note.id"
          :note="note"
          :busy="busy"
          @cancel="editing = undefined"
          @save="save($event, note.id)"
        />
        <div
          v-else
          class="flex flex-wrap items-center gap-3"
        >
          <input
            v-model="selected"
            type="checkbox"
            :value="note.id"
            :aria-label="'选择 ' + note.content"
          >
          <div class="grow basis-56 min-w-0 break-words">
            <p class="text-sm font-medium text-gray-900">
              {{ note.content }}
            </p>
            <p class="mt-1 text-gray-500">
              {{ note.author }} <span v-if="note.discord_id">· {{ note.discord_id }}</span>
              <span v-if="note.model"> · {{ note.model }}<template v-if="note.amount"> × {{ note.amount }}</template></span>
            </p>
          </div>
          <div class="w-36">
            <span :class="expired(note) ? 'text-gray-400' : 'text-emerald-700'">{{ expired(note) ? '已过期' : '展示中' }}</span>
            <p class="mt-1 text-gray-500">
              {{ note.expires_at ? formatBeijingTime(note.expires_at, { withYear: true }) : '长期保留' }}
            </p>
          </div>
          <div class="flex gap-1">
            <Button
              variant="ghost"
              size="sm"
              :disabled="busy"
              @click="editing = note.id"
            >
              编辑
            </Button>
            <Button
              variant="ghost"
              size="sm"
              :disabled="busy || !note.expires_at"
              @click="renew(note)"
            >
              +1额度日
            </Button>
            <Button
              variant="ghost"
              size="sm"
              :disabled="busy || !note.expires_at"
              @click="renew(note, true)"
            >
              设为长期
            </Button>
            <Button
              variant="danger"
              size="sm"
              :disabled="busy"
              @click="remove(note)"
            >
              删除
            </Button>
          </div>
        </div>
      </li>
    </ul>
  </section>
</template>
