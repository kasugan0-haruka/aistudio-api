<script setup lang="ts">
import { computed, nextTick, ref, watch } from 'vue'
import { distributionApi as api } from '@/api/distribution.ts'
import type { AvailableModelsCatalog, IssuancePreviewPayload, PublicPool, PublicPoolGroup, PublicPoolSettings } from '@/types/distribution.ts'
import { usePolling } from '@/composables/usePolling.ts'
import { useConfirm } from '@/composables/useConfirm.ts'
import { useToastStore } from '@/stores/toast.ts'
import {
  beijingDatetimeLocalToIso, buildBeijingQuickPreset, getBeijing16TargetUnix,
  unixToBeijingDatetimeLocal,
} from '@/utils/beijingTime.ts'
import { baseModels } from '@/utils/distributionModels.ts'
import Button from '@/components/ui/Button.vue'
import IssuancePreviewCard from './IssuancePreviewCard.vue'
import PublicPoolStock from './PublicPoolStock.vue'
import PublicNotesPanel from './PublicNotesPanel.vue'

const props = defineProps<{ catalog: AvailableModelsCatalog | null }>()
const model = defineModel<string>({ required: true })
const emit = defineEmits<{ changed: [] }>()
const { confirm } = useConfirm()
const toast = useToastStore()
const pool = ref<PublicPool>()
const draft = ref<PublicPoolSettings>()
const busy = ref(false)
const dirty = ref(false)
const amount = ref(10)
const expires = ref(buildBeijingQuickPreset('next16'))
const models = computed(() => baseModels(props.catalog?.items).map(item => item.id))
const balances = computed(() => new Map(pool.value?.models.map(row => [row.model, row])))
const names = computed(() => [...new Set([...balances.value.keys(), ...models.value])])
const selectedId = ref('')
const drawer = ref<HTMLDetailsElement>()
const manual = ref<HTMLFormElement>()
const selected = computed(() => draft.value?.groups.find(g => g.id === selectedId.value))
const owners = computed(() => {
  const result = new Map<string, PublicPoolGroup>()
  for (const group of draft.value?.groups ?? []) {
    for (const name of group.models) result.set(name, group)
  }
  return result
})
const ungrouped = computed(() => names.value.filter(name => !owners.value.has(name)))

function nextDrop(group: PublicPoolGroup) {
  const now = Date.now()
  const today = unixToBeijingDatetimeLocal(now / 1000).slice(0, 10)
  const last = pool.value?.groups.find(g => g.id === group.id)?.last_drop_date
  const time = group.drop_time_bjt || '16:01'
  const todayIso = beijingDatetimeLocalToIso(today + 'T' + time)!
  if (last !== today && Date.parse(todayIso) > now) return todayIso
  const tomorrow = unixToBeijingDatetimeLocal(now / 1000 + 86400).slice(0, 10)
  return beijingDatetimeLocalToIso(tomorrow + 'T' + time)!
}

const preview = computed<IssuancePreviewPayload>(() => {
  const group = selected.value
  if (!group) return {
    method: 'public_pool', recipient_count: 1, quota_requests: amount.value,
    allowed_models: model.value ? [model.value] : [],
    expires_at: beijingDatetimeLocalToIso(expires.value), ttl_hours: 0,
  }
  const quotas: Record<string, number> = {}
  for (const name of group.models) {
    const target = group.model_amounts[name] ?? group.daily_amount
    if (target > 0) quotas[name] = target
  }
  const draw = group.auto_drop_enabled ? nextDrop(group) : null
  return {
    method: 'public_pool_topup', recipient_count: 1, quota_requests: 0,
    allowed_models: Object.keys(quotas), model_quotas: quotas,
    exclude_public_group_id: group.id, draw_at: draw,
    expires_at: getBeijing16TargetUnix('next16', draw ? Date.parse(draw) : Date.now()),
  }
})

const previewLabel = computed(() => {
  if (!selected.value) return '临时添额 · 计入本周期已发未用额度'
  const draw = String(preview.value.draw_at || '')
  const when = draw ? draw.slice(5, 16).replace('T', ' ') + ' 北京时间' : '立即补齐'
  return `${selected.value.name} · ${when} · 仅核算水位差额`
})

watch([names, draft], () => {
  if (!draft.value) return
  for (const name of names.value) {
    draft.value.model_limits[name] ??= { rpm_limit: 0, max_concurrency: 0 }
  }
}, { flush: 'sync' })

function update(data: PublicPool) {
  pool.value = data
  if (!dirty.value) {
    const { enabled, rpm_limit, max_concurrency, model_limits, groups, ungrouped_policy } = data
    if (!draft.value && !model.value) selectedId.value = groups[0]?.id ?? ''
    draft.value = structuredClone({ enabled, rpm_limit, max_concurrency, model_limits, groups, ungrouped_policy })
  }
}

let version = 0
usePolling(async () => {
  if (busy.value) return
  const current = version
  try {
    const data = await api.getPublicPool()
    if (version === current) update(data)
  } catch {
    toast.error('公共池加载失败，请稍后刷新')
  }
}, 12000)

async function perform(action: () => Promise<PublicPool>, message: string, saving = false) {
  if (busy.value) return
  busy.value = true
  version++
  try {
    const data = await action()
    if (saving) dirty.value = false
    update(data)
    toast.success(message)
    emit('changed')
  } catch (err) {
    toast.error(err instanceof Error ? err.message : '操作失败')
  } finally {
    busy.value = false
  }
}

function save() {
  if (!draft.value) return
  const settings = { ...draft.value, model_limits: Object.fromEntries(
    Object.entries(draft.value.model_limits).filter(([, limit]) => limit.rpm_limit || limit.max_concurrency)
  ) }
  void perform(() => api.savePublicPool(settings), '公共池设置已生效', true)
}

function createGroup() {
  if (!draft.value) return
  const bytes = crypto.getRandomValues(new Uint8Array(8))
  const id = 'pgrp_' + Array.from(bytes, n => n.toString(16).padStart(2, '0')).join('')
  draft.value.groups.push({
    id, name: '模型分组 ' + (draft.value.groups.length + 1), models: [],
    auto_drop_enabled: false, drop_time_bjt: '16:01', daily_amount: 50,
    model_amounts: {}, window_minutes: 10, window_limit: 7, hold_limit: 10, last_drop_date: '',
  })
  selectedId.value = id
  dirty.value = true
  void nextTick(() => document.getElementById(id)?.scrollIntoView({ block: 'nearest' }))
}

async function removeGroup(group: PublicPoolGroup) {
  if (!draft.value || !await confirm({
    title: '删除分组', message: `保存后，「${group.name}」的模型将使用未分组策略，已有库存保持不变。`, variant: 'danger',
  })) return
  draft.value.groups = draft.value.groups.filter(g => g.id !== group.id)
  selectedId.value = draft.value.groups[0]?.id ?? ''
  dirty.value = true
}

function toggleModel(group: PublicPoolGroup, name: string) {
  if (group.models.includes(name)) {
    group.models = group.models.filter(m => m !== name)
    delete group.model_amounts[name]
  } else if (!owners.value.has(name)) group.models.push(name)
  dirty.value = true
}

function stock(group: PublicPoolGroup) {
  return group.models.reduce((total, name) => total + (balances.value.get(name)?.remaining ?? 0), 0)
}

async function clearGroup(group: PublicPoolGroup) {
  if (await confirm({
    title: '清零本组', message: `撤回「${group.name}」全部 ${stock(group)} 次待领额度？已领额度和每日补齐计划不受影响。`, variant: 'danger',
  })) await perform(() => api.clearPublicGroup(group.id), '已清零本组待领额度')
}

function openManual(name: string) {
  selectedId.value = ''
  model.value = name
  if (drawer.value) drawer.value.open = true
  void nextTick(() => manual.value?.scrollIntoView({ block: 'nearest' }))
}

watch(model, name => {
  if (name && drawer.value) {
    selectedId.value = ''
    drawer.value.open = true
  }
})

function add() {
  if (!model.value) return toast.warning('请先选择添额模型')
  void perform(() => api.addPublicCredit(model.value, amount.value, beijingDatetimeLocalToIso(expires.value)), '公共池添额成功')
}

async function clear(name: string) {
  if (await confirm({ title: '清零待领次数', message: '确认撤回 ' + name + ' 的全部待领次数？已领取的个人额度不受影响。', variant: 'danger' })) {
    await perform(() => api.clearPublicCredit(name), '已清零未用额度')
  }
}
</script>

<template>
  <div class="grid grid-cols-1 xl:grid-cols-12 gap-5 items-start text-xs text-gray-700">
    <div
      v-if="draft && pool"
      class="xl:col-span-7 min-w-0 space-y-4"
    >
      <form
        id="pool-strategies"
        class="space-y-4"
        @input="dirty = true"
        @submit.prevent="save"
      >
        <fieldset
          :disabled="busy"
          class="panel flex flex-wrap items-center gap-3"
        >
          <label class="flex items-center gap-2 font-bold text-sm">
            <input
              v-model="draft.enabled"
              type="checkbox"
            >启用公共池
          </label>
          <span class="text-gray-500">在途 {{ pool.inflight }} · 0 不限</span>
          <label>全局总 RPM
            <input
              v-model.number="draft.rpm_limit"
              type="number"
              min="0"
              required
            >
          </label>
          <label>全局最大并发
            <input
              v-model.number="draft.max_concurrency"
              type="number"
              min="0"
              required
            >
          </label>
          <div class="ml-auto flex gap-2 items-center">
            <span
              v-if="dirty"
              class="text-amber-700 font-semibold"
            >有未保存改动</span>
            <Button
              type="submit"
              variant="primary"
              :class="{ 'ring-2 ring-amber-300 ring-offset-2': dirty }"
            >
              保存全部策略
            </Button>
          </div>
        </fieldset>

        <div class="flex items-center justify-between gap-3">
          <h3>模型分组 · {{ draft.groups.length }}</h3>
          <Button
            size="sm"
            :disabled="busy"
            @click="createGroup"
          >
            + 新建模型分组
          </Button>
        </div>
        <fieldset
          v-for="group in draft.groups"
          :id="group.id"
          :key="group.id"
          :disabled="busy"
          class="panel space-y-4 scroll-mt-20"
          :class="{ 'ring-2 ring-sky-200': selectedId === group.id }"
          @click="selectedId = group.id"
          @focusin="selectedId = group.id"
        >
          <div class="flex items-center gap-2 flex-wrap">
            <input
              v-model.trim="group.name"
              class="group-name"
              aria-label="分组名称"
              placeholder="分组名称"
              maxlength="40"
              required
            >
            <span class="text-gray-500">{{ group.models.length }} 个模型 · 待领 <b class="text-sky-700">{{ stock(group) }}</b> 次</span>
            <Button
              size="sm"
              class="ml-auto"
              :disabled="dirty || !group.models.length"
              :title="dirty ? '请先保存全部策略' : '只补齐不足的部分，不影响每日计划'"
              @click="perform(() => api.topupPublicGroup(group.id), '本组水位已补齐')"
            >
              ⚡ 立即补齐水位
            </Button>
            <Button
              size="sm"
              variant="danger"
              :disabled="dirty || !stock(group)"
              :title="dirty ? '请先保存全部策略' : undefined"
              @click="clearGroup(group)"
            >
              清零本组
            </Button>
            <button
              type="button"
              class="text-gray-500 hover:text-rose-600"
              @click="removeGroup(group)"
            >
              删除分组
            </button>
          </div>
          <div class="flex flex-wrap gap-1.5">
            <button
              v-for="name in names"
              :key="name"
              type="button"
              class="chip"
              :aria-pressed="group.models.includes(name)"
              :disabled="owners.has(name) && owners.get(name)?.id !== group.id"
              @click="toggleModel(group, name)"
            >
              {{ name }}
              <span v-if="owners.has(name) && owners.get(name)?.id !== group.id"> · {{ owners.get(name)?.name }}</span>
            </button>
          </div>
          <div class="flex items-center gap-3 flex-wrap rounded-xl bg-sky-50/70 p-3">
            <label class="flex items-center gap-1.5 font-semibold text-sky-900">
              <input
                v-model="group.auto_drop_enabled"
                type="checkbox"
              >每日自动补齐水位
            </label>
            <label>北京时间
              <input
                v-model="group.drop_time_bjt"
                type="time"
                required
              >
            </label>
            <button
              type="button"
              class="text-sky-700 font-semibold"
              @click="group.drop_time_bjt = '16:01'; dirty = true"
            >
              设为 16:01
            </button>
            <label>默认水位
              <input
                v-model.number="group.daily_amount"
                type="number"
                min="0"
                required
              > 条/模型，下个 16:00 到期
            </label>
          </div>
          <PublicPoolStock
            v-model:limits="draft.model_limits"
            v-model:overrides="group.model_amounts"
            :policy="group"
            :default-amount="group.daily_amount"
            :models="group.models"
            :balances="balances"
            @add="openManual"
            @clear="clear"
          />
        </fieldset>
      </form>

      <details
        ref="drawer"
        class="panel"
        :open="!!model || !draft.groups.length"
      >
        <summary class="cursor-pointer text-sm font-bold text-gray-900">
          未分组模型与手动添额 · {{ ungrouped.length }}
        </summary>
        <form
          ref="manual"
          class="my-4 p-3 bg-gray-50 rounded-xl space-y-3"
          @click="selectedId = ''"
          @focusin="selectedId = ''"
          @submit.prevent="add"
        >
          <h3>临时添额</h3>
          <div class="manual-fields grid grid-cols-1 sm:grid-cols-3 gap-3">
            <label>基础模型
              <select
                v-model="model"
                required
              >
                <option value="">请选择模型</option>
                <option
                  v-for="name in names"
                  :key="name"
                >{{ name }}</option>
              </select>
            </label>
            <label>增加次数
              <input
                v-model.number="amount"
                type="number"
                required
                min="1"
              >
            </label>
            <label>失效时间（北京时间）
              <input
                v-model="expires"
                type="datetime-local"
              >
            </label>
          </div>
          <div class="flex flex-wrap items-center gap-3">
            <button
              type="button"
              class="text-emerald-700"
              @click="expires = buildBeijingQuickPreset('next16')"
            >
              当个额度日 16:00 到期
            </button>
            <button
              type="button"
              class="text-gray-500"
              @click="expires = ''"
            >
              {{ expires ? '设为不过期' : '已设为不过期' }}
            </button>
            <Button
              class="ml-auto"
              type="submit"
              :disabled="busy"
            >
              确认添额
            </Button>
          </div>
        </form>
        <fieldset
          :disabled="busy"
          @input="dirty = true"
        >
          <h3 class="mb-3">
            未分组默认策略
          </h3>
          <PublicPoolStock
            v-model:limits="draft.model_limits"
            :policy="draft.ungrouped_policy"
            :models="ungrouped"
            :balances="balances"
            @add="openManual"
            @clear="clear"
          />
        </fieldset>
      </details>
    </div>
    <IssuancePreviewCard
      class="xl:col-span-5 min-w-0"
      :payload="preview"
      :context-label="previewLabel"
    />
    <PublicNotesPanel
      class="panel xl:col-span-12"
      :models="names"
    />
  </div>
</template>

<style scoped>
.panel { min-width: 0; background: white; border: 1px solid #e5e7eb; border-radius: 16px; padding: 18px; }
h3 { font-size: 14px; font-weight: 700; color: #111827; }
input:not([type=checkbox]), select { min-width: 0; background: white; border: 1px solid #e5e7eb; border-radius: 9px; padding: 7px 8px; }
input[type=number] { width: 70px; }
input.group-name { flex: 1 1 140px; font-size: 14px; font-weight: 700; }
.manual-fields label > :is(input, select):not([type=checkbox]) { display: block; width: 100%; margin-top: 5px; }
.chip { padding: 5px 9px; border-radius: 999px; border: 1px solid #e5e7eb; overflow-wrap: anywhere; }
.chip[aria-pressed=true] { color: #0369a1; background: #e0f2fe; border-color: #7dd3fc; }
.chip:disabled { color: #9ca3af; background: #f9fafb; }
button:enabled { cursor: pointer; }
</style>
