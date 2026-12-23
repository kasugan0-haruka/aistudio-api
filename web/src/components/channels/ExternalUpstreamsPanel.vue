<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { RouterLink } from 'vue-router'
import { distributionApi as api } from '@/api/distribution.ts'
import type { ExternalConfig, ExternalUpdate, ExternalUpstream } from '@/types/distribution.ts'
import { usePolling } from '@/composables/usePolling.ts'
import { useConfirm } from '@/composables/useConfirm.ts'
import { usePrivacyStore } from '@/stores/privacy.ts'
import { useToastStore } from '@/stores/toast.ts'
import {
  beijingDatetimeLocalToUnix,
  buildBeijingQuickPreset,
  formatBeijingTime,
  unixToBeijingDatetimeLocal,
} from '@/utils/beijingTime.ts'
import Button from '@/components/ui/Button.vue'
import Badge from '@/components/ui/Badge.vue'
import Modal from '@/components/ui/Modal.vue'
import { AlertCircle, RotateCcw, X } from 'lucide-vue-next'

interface UpstreamDraftCache {
  form: ExternalConfig
  expires: string
  credit: number
  creditExpires: string
  note: string
}

const DRAFT_STORAGE_KEY = 'asp_external_upstream_draft_v1'

const emit = defineEmits<{ changed: [] }>()
const toast = useToastStore()
const privacy = usePrivacyStore()
const { confirm } = useConfirm()
const items = ref<ExternalUpstream[]>([])
const loadingError = ref(false)
const busy = ref(false)
const open = ref(false)
const editing = ref<ExternalUpstream>()
const formError = ref('')

const statuses = {
  ok: ['正常', 'green'],
  disabled: ['已停用', 'gray'],
  tripped: ['已熔断', 'red'],
  expired: ['已到期', 'amber'],
  exhausted: ['预算耗尽', 'amber'],
} as const

const budgets = [
  { label: '次数', max: 'max_requests', used: 'used_requests' },
  { label: 'Token', max: 'max_tokens', used: 'used_tokens' },
] as const

const defaults: ExternalConfig = {
  name: '',
  model_id: '',
  target_model: '',
  base_url: '',
  outbound_mode: 'direct',
  rpm_limit: 0,
  max_concurrency: 0,
  max_requests: 0,
  used_requests: 0,
  max_tokens: 0,
  used_tokens: 0,
  expires_at: null,
  enabled: true,
}

const form = ref<ExternalConfig>({ ...defaults })
const key = ref('')
// 同标签页内存暂存新增草稿的 API Key（不写入 localStorage，误关弹窗也不丢失）
const draftSessionKey = ref('')
const expires = ref('')
const clearTrip = ref(false)
const credit = ref(0)
const creditExpires = ref('')
const note = ref('')
const suppressDraftSync = ref(false)
const hasStoredDraft = ref(Boolean(loadDraftFromStorage()))

function loadDraftFromStorage(): UpstreamDraftCache | null {
  if (typeof window === 'undefined') return null
  try {
    const raw = localStorage.getItem(DRAFT_STORAGE_KEY)
    if (!raw) return null
    const parsed = JSON.parse(raw) as Partial<UpstreamDraftCache>
    if (!parsed || typeof parsed !== 'object' || !parsed.form) return null
    const mergedForm: ExternalConfig = { ...defaults }
    for (const field of Object.keys(defaults) as (keyof ExternalConfig)[]) {
      const val = parsed.form[field]
      if (val !== undefined && typeof val === typeof defaults[field]) {
        Object.assign(mergedForm, { [field]: val })
      }
    }
    return {
      form: mergedForm,
      expires: typeof parsed.expires === 'string' ? parsed.expires : '',
      credit: typeof parsed.credit === 'number' && Number.isFinite(parsed.credit) ? parsed.credit : 0,
      creditExpires: typeof parsed.creditExpires === 'string' ? parsed.creditExpires : '',
      note: typeof parsed.note === 'string' ? parsed.note : '',
    }
  } catch {
    return null
  }
}

function isFormMeaningful(f: ExternalConfig, k: string, exp: string, cr: number, nt: string): boolean {
  return Boolean(
    f.name.trim() ||
      f.model_id.trim() ||
      f.target_model.trim() ||
      f.base_url.trim() ||
      k.trim() ||
      exp.trim() ||
      nt.trim() ||
      cr > 0 ||
      f.outbound_mode !== 'direct' ||
      f.rpm_limit > 0 ||
      f.max_concurrency > 0 ||
      f.max_requests > 0 ||
      f.used_requests > 0 ||
      f.max_tokens > 0 ||
      f.used_tokens > 0 ||
      !f.enabled
  )
}

function persistCreateDraft() {
  if (typeof window === 'undefined' || editing.value || suppressDraftSync.value) return
  draftSessionKey.value = key.value
  try {
    if (!isFormMeaningful(form.value, key.value, expires.value, credit.value, note.value)) {
      localStorage.removeItem(DRAFT_STORAGE_KEY)
      hasStoredDraft.value = false
      return
    }
    const payload: UpstreamDraftCache = {
      form: { ...form.value },
      expires: expires.value,
      credit: credit.value,
      creditExpires: creditExpires.value,
      note: note.value,
    }
    localStorage.setItem(DRAFT_STORAGE_KEY, JSON.stringify(payload))
    hasStoredDraft.value = true
  } catch {
    // ignore storage quota errors
  }
}

function clearCreateDraft() {
  draftSessionKey.value = ''
  hasStoredDraft.value = false
  if (typeof window !== 'undefined') {
    try {
      localStorage.removeItem(DRAFT_STORAGE_KEY)
    } catch {
      // ignore
    }
  }
}

function resetCreateFormToDefaults() {
  suppressDraftSync.value = true
  form.value = { ...defaults }
  key.value = ''
  expires.value = ''
  clearTrip.value = false
  credit.value = 0
  creditExpires.value = buildBeijingQuickPreset('next16')
  note.value = ''
  formError.value = ''
  clearCreateDraft()
  suppressDraftSync.value = false
}

const hasActiveDraft = computed(() => {
  if (open.value && editing.value) return false
  if (open.value && !editing.value) {
    return isFormMeaningful(form.value, key.value, expires.value, credit.value, note.value)
  }
  return hasStoredDraft.value || Boolean(draftSessionKey.value.trim())
})

watch(
  [form, key, expires, credit, creditExpires, note],
  () => {
    if (formError.value) formError.value = ''
    if (open.value && !editing.value) {
      persistCreateDraft()
    }
  },
  { deep: true }
)

watch(open, (visible) => {
  if (!visible) {
    if (editing.value) {
      key.value = ''
    } else {
      persistCreateDraft()
    }
  }
})

let version = 0
async function refresh() {
  const current = ++version
  try {
    const data = await api.listExternal()
    if (current === version) {
      items.value = data.items
      loadingError.value = false
    }
  } catch {
    if (current === version) loadingError.value = true
  }
}
usePolling(refresh, 8000)

function edit(slot?: ExternalUpstream) {
  suppressDraftSync.value = true
  editing.value = slot
  formError.value = ''
  clearTrip.value = false

  if (slot) {
    form.value = { ...defaults }
    for (const field of Object.keys(defaults) as (keyof ExternalConfig)[]) {
      Object.assign(form.value, { [field]: slot[field] })
    }
    key.value = ''
    expires.value = unixToBeijingDatetimeLocal(slot.expires_at)
    credit.value = 0
    creditExpires.value = buildBeijingQuickPreset('next16')
    note.value = ''
  } else {
    const cached = loadDraftFromStorage()
    if (cached) {
      form.value = { ...cached.form }
      expires.value = cached.expires
      credit.value = cached.credit
      creditExpires.value = cached.creditExpires || buildBeijingQuickPreset('next16')
      note.value = cached.note
    } else {
      form.value = { ...defaults }
      expires.value = ''
      credit.value = 0
      creditExpires.value = buildBeijingQuickPreset('next16')
      note.value = ''
    }
    key.value = draftSessionKey.value
  }

  suppressDraftSync.value = false
  open.value = true
}

async function perform(
  action: () => Promise<unknown>,
  message = '',
  inlineError = false
) {
  if (busy.value) return
  busy.value = true
  if (inlineError) formError.value = ''
  try {
    await action()
    if (message) toast.success(message)
    await refresh()
    emit('changed')
  } catch (error) {
    const msg = error instanceof Error ? error.message : '上游操作失败'
    if (inlineError) formError.value = msg
    toast.error(msg)
  } finally {
    busy.value = false
  }
}

function save() {
  const slot = editing.value
  const data = { ...form.value }
  if (expires.value !== unixToBeijingDatetimeLocal(slot?.expires_at)) {
    data.expires_at = beijingDatetimeLocalToUnix(expires.value)
  }
  void perform(
    async () => {
      if (slot) {
        // Only send edited counters. Requests may finish while the dialog is open.
        const changes = Object.fromEntries(
          Object.entries(data).filter(
            ([field, value]) => value !== slot[field as keyof ExternalConfig]
          )
        )
        await api.updateExternal(slot.id, {
          ...changes,
          api_key: key.value,
          clear_trip: clearTrip.value,
        })
      } else {
        await api.createExternal({
          ...data,
          api_key: key.value,
          public_pool_credit: credit.value,
          public_pool_expires_at: beijingDatetimeLocalToUnix(creditExpires.value),
          public_note: credit.value > 0 ? note.value : '',
        })
        clearCreateDraft()
      }
      open.value = false
    },
    slot ? '捐赠上游已更新' : credit.value ? '已添加捐赠上游并投放公共池' : '已添加捐赠上游',
    true
  )
}

function update(slot: ExternalUpstream, patch: ExternalUpdate) {
  void perform(() => api.updateExternal(slot.id, patch), '上游状态已更新')
}

function probe(slot: ExternalUpstream) {
  void perform(async () => {
    const result = await api.probeExternal(slot.id)
    const summary =
      (result.http_status ? 'HTTP ' + result.http_status : '连接失败') +
      ' · ' +
      result.duration_ms +
      ' ms'
    if (result.ok) toast.success('探活成功 · ' + summary)
    else toast.error(summary + ' · ' + result.error)
  })
}

async function remove(slot: ExternalUpstream) {
  if (
    await confirm({
      title: '删除捐赠上游',
      variant: 'danger',
      message:
        '删除后无法恢复该槽位的密钥和用量。已发放的额度不会撤回，请确认该模型仍有可用上游。',
    })
  ) {
    await perform(() => api.deleteExternal(slot.id), '已删除捐赠上游')
  }
}
</script>

<template>
  <section class="rounded-2xl border border-violet-200/80 bg-white p-4 sm:p-5 shadow-xs text-xs text-gray-600">
    <div class="flex flex-wrap items-center justify-between gap-3">
      <div>
        <h3 class="text-sm font-bold text-gray-900">
          🔌 外部 API 捐赠上游
        </h3>
        <p class="mt-1">
          仅支持 OpenAI 对话。同一模型的多个槽位自动轮转，预算累计至手动调整。
        </p>
      </div>
      <Button
        size="sm"
        variant="primary"
        :disabled="busy"
        @click="edit()"
      >
        {{ hasActiveDraft ? '继续填写捐赠上游（已缓存）' : '新增捐赠上游' }}
      </Button>
    </div>
    <p
      v-if="loadingError"
      class="mt-3 text-rose-600"
    >
      上游列表刷新失败，稍后自动重试。
    </p>
    <article
      v-for="slot in items"
      :key="slot.id"
      class="border-t border-gray-100 mt-4 pt-4 grid gap-4 lg:grid-cols-3"
    >
      <div class="space-y-1.5 min-w-0">
        <div class="flex flex-wrap gap-2 items-center">
          <strong class="text-sm text-gray-900 break-all">{{ privacy.maskAccountName(slot.name, undefined, slot.id, 'ext') }}</strong>
          <Badge
            size="sm"
            :variant="statuses[slot.status][1]"
          >
            {{ statuses[slot.status][0] }}
          </Badge>
        </div>
        <p class="font-mono text-gray-800 break-all">
          {{ slot.model_id }} → {{ slot.target_model || slot.model_id }}
        </p>
        <p
          v-if="!privacy.screenshotMode"
          class="break-all text-gray-500"
        >
          {{ slot.base_url }} · {{ slot.masked_key }}
        </p>
        <p class="tabular-nums">
          {{ slot.outbound_mode === 'direct' ? '直连' : '代理' }} · 在途 {{ slot.inflight }} / 并发 {{ slot.max_concurrency || '不限' }} · RPM {{ slot.rpm }}/{{ slot.rpm_limit || '不限' }}
        </p>
        <p
          v-if="slot.tripped_at"
          class="text-rose-600"
        >
          {{ slot.tripped_reason }}
        </p>
      </div>
      <div class="space-y-2.5 tabular-nums">
        <div
          v-for="budget in budgets"
          :key="budget.max"
        >
          <div class="flex justify-between gap-1">
            <span>{{ budget.label }}预算</span>
            <strong class="text-gray-800">{{ slot[budget.used].toLocaleString() }} / {{ slot[budget.max] ? slot[budget.max].toLocaleString() : '不限' }}</strong>
          </div>
          <div class="h-1.5 rounded-full bg-gray-100 overflow-hidden mt-1">
            <div
              class="h-full rounded-full"
              :class="slot[budget.used] >= slot[budget.max] ? 'bg-amber-500' : 'bg-violet-500'"
              :style="{ width: (slot[budget.max] ? Math.min(100, slot[budget.used] * 100 / slot[budget.max]) : 0) + '%' }"
            />
          </div>
        </div>
        <p>{{ slot.expires_at ? formatBeijingTime(slot.expires_at, { withYear: true }) + ' 到期（北京时间）' : '长期有效' }}</p>
      </div>
      <div class="flex flex-wrap items-center content-center gap-2">
        <Button
          size="sm"
          :disabled="busy"
          @click="edit(slot)"
        >
          手动调预算 / 编辑
        </Button>
        <Button
          size="sm"
          :disabled="busy"
          @click="probe(slot)"
        >
          ⚡ 探活
        </Button>
        <Button
          v-if="slot.tripped_at"
          size="sm"
          :disabled="busy"
          @click="update(slot, { clear_trip: true })"
        >
          解除熔断
        </Button>
        <Button
          size="sm"
          :disabled="busy"
          @click="update(slot, { enabled: !slot.enabled })"
        >
          {{ slot.enabled ? '停用' : '启用' }}
        </Button>
        <RouterLink
          class="font-semibold text-brand-700 hover:underline px-1"
          :to="{ path: '/issuance', query: { tab: 'public', model: slot.model_id } }"
        >
          公共池添额 ↗
        </RouterLink>
        <Button
          size="sm"
          variant="ghost"
          class="text-rose-600"
          :disabled="busy"
          @click="remove(slot)"
        >
          删除
        </Button>
      </div>
    </article>
  </section>

  <Modal
    v-model="open"
    :title="editing ? '手动调预算 / 编辑捐赠上游' : '新增捐赠上游'"
    max-width="2xl"
    :close-on-backdrop="false"
  >
    <form
      id="external-upstream-form"
      class="donation space-y-4 text-xs text-gray-700"
      @submit.prevent="save"
    >
      <!-- 弹窗内直显报错横幅（无需关闭弹窗即可清晰定位问题） -->
      <div
        v-if="formError"
        role="alert"
        class="flex items-start gap-2.5 p-3 rounded-xl bg-rose-50 border border-rose-200 text-rose-800"
      >
        <AlertCircle
          class="w-4 h-4 text-rose-600 shrink-0 mt-0.5"
          aria-hidden="true"
        />
        <span class="flex-1 font-medium leading-relaxed break-words">{{ formError }}</span>
        <button
          type="button"
          class="text-rose-400 hover:text-rose-700 p-0.5 rounded cursor-pointer"
          aria-label="关闭错误提示"
          @click="formError = ''"
        >
          <X class="w-3.5 h-3.5" />
        </button>
      </div>

      <!-- 草稿自动缓存状态提示条 -->
      <div
        v-if="!editing && hasActiveDraft"
        class="flex items-center justify-between gap-2 px-3 py-2 rounded-xl bg-violet-50/70 border border-violet-200/70 text-[11px] text-violet-900"
      >
        <span>已自动缓存当前填写的草稿，关闭弹窗不会丢失。</span>
        <button
          type="button"
          class="inline-flex items-center gap-1 font-semibold text-violet-700 hover:text-rose-600 cursor-pointer shrink-0"
          @click="resetCreateFormToDefaults"
        >
          <RotateCcw
            class="w-3 h-3"
            aria-hidden="true"
          />
          <span>清空草稿</span>
        </button>
      </div>

      <fieldset class="grid sm:grid-cols-2 gap-3">
        <label>捐赠署名 / 备注<input
          v-model.trim="form.name"
          required
          maxlength="128"
          placeholder="群友捐赠 · 火山豆包"
        ></label>
        <label>出站方式<select v-model="form.outbound_mode"><option value="direct">直连</option><option value="proxy">跟随系统代理配置</option></select></label>
        <label>对外模型 ID（支持多级 /、:tag 与中文）<input
          v-model.trim="form.model_id"
          required
          placeholder="如 ark/doubao-pro 或 Pro/deepseek-ai/DeepSeek-V3"
        ></label>
        <label>上游模型 ID<input
          v-model.trim="form.target_model"
          placeholder="如 ep-xxxx，留空沿用对外模型"
        ></label>
        <label class="sm:col-span-2">Base URL<input
          v-model.trim="form.base_url"
          type="url"
          required
          placeholder="https://ark.cn-beijing.volces.com/api/v3"
        ></label>
        <label>上游 API Key<input
          v-model.trim="key"
          type="password"
          autocomplete="new-password"
          :required="!editing"
          :placeholder="editing ? '留空保留原密钥' : '仅用于上游鉴权'"
        ></label>
        <label>到期时间（北京时间，留空不限）<input
          v-model="expires"
          type="datetime-local"
        ></label>
      </fieldset>

      <fieldset class="grid grid-cols-2 gap-3 bg-violet-50/60 p-3 rounded-xl">
        <div class="col-span-2 flex flex-wrap gap-2 justify-between items-center">
          <strong>预算与限流 · 上限填 0 表示不限</strong>
          <Button
            size="sm"
            @click="form.used_requests = form.used_tokens = 0"
          >
            已用归零
          </Button>
        </div>
        <template
          v-for="budget in budgets"
          :key="budget.max"
        >
          <label>{{ budget.label }}上限<input
            v-model.number="form[budget.max]"
            type="number"
            required
            min="0"
          ></label>
          <label>已用{{ budget.label }}<input
            v-model.number="form[budget.used]"
            type="number"
            required
            min="0"
          ></label>
        </template>
        <label>RPM 上限<input
          v-model.number="form.rpm_limit"
          type="number"
          required
          min="0"
        ></label>
        <label>并发上限<input
          v-model.number="form.max_concurrency"
          type="number"
          required
          min="0"
        ></label>
      </fieldset>

      <fieldset
        v-if="!editing"
        class="grid sm:grid-cols-2 gap-3"
      >
        <label>同步投放公共池（0 不投放）<input
          v-model.number="credit"
          type="number"
          min="0"
          required
        ></label>
        <template v-if="credit > 0">
          <label>公共池到期时间（北京时间）<input
            v-model="creditExpires"
            type="datetime-local"
          ></label>
          <label class="sm:col-span-2">公开寄语（选填，使用捐赠署名）<input
            v-model.trim="note"
            maxlength="20"
            placeholder="最多 20 字"
          ></label>
        </template>
      </fieldset>
      <div class="flex gap-4 items-center">
        <label><input
          v-model="form.enabled"
          type="checkbox"
        > 启用上游</label>
        <label v-if="editing?.tripped_at"><input
          v-model="clearTrip"
          type="checkbox"
        > 保存时解除熔断</label>
      </div>
    </form>
    <template #footer>
      <Button
        v-if="!editing && hasActiveDraft"
        size="sm"
        variant="ghost"
        class="mr-auto text-rose-600"
        :disabled="busy"
        @click="resetCreateFormToDefaults"
      >
        清空草稿
      </Button>
      <Button
        size="sm"
        @click="open = false"
      >
        {{ editing ? '取消' : '暂存关闭' }}
      </Button>
      <Button
        size="sm"
        variant="primary"
        type="submit"
        form="external-upstream-form"
        :loading="busy"
      >
        保存
      </Button>
    </template>
  </Modal>
</template>

<style scoped>
.donation label { min-width: 0; }
.donation input:not([type="checkbox"]), .donation select {
  display: block; width: 100%; margin-top: 0.35rem; padding: 0.5rem 0.65rem;
  background: white; border: 1px solid #e5e7eb; border-radius: 0.625rem;
}
</style>
