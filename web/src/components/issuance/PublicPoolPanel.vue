<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { distributionApi as api } from '@/api/distribution.ts'
import type { AvailableModelsCatalog, PublicPool, PublicPoolSettings } from '@/types/distribution.ts'
import { usePolling } from '@/composables/usePolling.ts'
import { useConfirm } from '@/composables/useConfirm.ts'
import { useToastStore } from '@/stores/toast.ts'
import { beijingDatetimeLocalToIso, buildBeijingQuickPreset, formatBeijingTime } from '@/utils/beijingTime.ts'
import { baseModels } from '@/utils/distributionModels.ts'
import Button from '@/components/ui/Button.vue'
import IssuancePreviewCard from './IssuancePreviewCard.vue'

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
const preview = computed(() => ({
  method: 'public_pool', recipient_count: 1, quota_requests: amount.value,
  allowed_models: model.value ? [model.value] : [],
  expires_at: beijingDatetimeLocalToIso(expires.value), ttl_hours: 0,
}))

watch([names, draft], () => {
  if (!draft.value) return
  for (const name of names.value) {
    draft.value.model_limits[name] ??= { rpm_limit: 0, max_concurrency: 0 }
  }
}, { flush: 'sync' })

function update(data: PublicPool) {
  pool.value = data
  if (!dirty.value) {
    const { enabled, rpm_limit, max_concurrency, model_limits } = data
    draft.value = { enabled, rpm_limit, max_concurrency, model_limits: structuredClone(model_limits) }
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

function add() {
  if (!model.value) return toast.warning('请先选择添额模型')
  void perform(() => api.addPublicCredit(model.value, amount.value, preview.value.expires_at), '公共池添额成功')
}

async function clear(name: string) {
  if (await confirm({ title: '清零未用次数', message: '确认撤回 ' + name + ' 的全部未用次数？已放行请求仍可完成。', variant: 'danger' })) {
    await perform(() => api.clearPublicCredit(name), '已清零未用额度')
  }
}
</script>

<template>
  <div class="grid grid-cols-1 xl:grid-cols-12 gap-5 items-start text-xs text-gray-700">
    <div class="xl:col-span-7 space-y-5 min-w-0">
      <form
        class="panel space-y-4"
        @submit.prevent="add"
      >
        <h3>向公共池添额</h3>
        <div class="grid grid-cols-1 sm:grid-cols-3 gap-3">
          <label>基础模型
            <select v-model="model">
              <option value="">请选择模型</option>
              <option
                v-for="name in models"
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
              step="1"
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
            :disabled="busy || !pool"
          >
            确认添额
          </Button>
        </div>
      </form>

      <form
        v-if="draft && pool"
        class="panel space-y-4"
        @input="dirty = true"
        @submit.prevent="save"
      >
        <div class="flex items-center gap-3">
          <h3>公共池限流</h3>
          <span class="text-gray-500">0 表示不限 · 在途 {{ pool.inflight }}</span>
          <label class="ml-auto flex items-center gap-1.5">
            <input
              v-model="draft.enabled"
              type="checkbox"
            >启用公共池
          </label>
        </div>
        <div class="grid grid-cols-2 gap-3">
          <label>整体 RPM
            <input
              v-model.number="draft.rpm_limit"
              type="number"
              min="0"
              required
            >
          </label>
          <label>整体最大并发
            <input
              v-model.number="draft.max_concurrency"
              type="number"
              min="0"
              required
            >
          </label>
        </div>
        <div class="overflow-x-auto">
          <table class="w-full text-left whitespace-nowrap tabular-nums">
            <thead>
              <tr><th>基础模型</th><th>可用</th><th>已用</th><th>在途</th><th>RPM</th><th>并发</th><th /></tr>
            </thead>
            <tbody>
              <tr
                v-for="name in names"
                :key="name"
              >
                <td class="font-mono">
                  {{ name }}
                </td>
                <td class="font-bold text-sky-700">
                  {{ balances.get(name)?.remaining ?? 0 }}
                </td>
                <td>{{ balances.get(name)?.used ?? 0 }}</td>
                <td>{{ balances.get(name)?.inflight ?? 0 }}</td>
                <td>
                  <input
                    v-model.number="draft.model_limits[name].rpm_limit"
                    :aria-label="name + ' RPM'"
                    type="number"
                    min="0"
                    required
                  >
                </td>
                <td>
                  <input
                    v-model.number="draft.model_limits[name].max_concurrency"
                    :aria-label="name + ' 最大并发'"
                    type="number"
                    min="0"
                    required
                  >
                </td>
                <td>
                  <button
                    type="button"
                    class="text-rose-600 disabled:text-gray-300"
                    :disabled="busy || !balances.get(name)?.remaining"
                    @click="clear(name)"
                  >
                    清零
                  </button>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <Button
          type="submit"
          :disabled="busy"
        >
          保存设置
        </Button>
      </form>

      <section class="panel">
        <h3>本额度日捐赠流水与近期留言</h3>
        <p
          v-if="!pool?.donations.length"
          class="mt-4 text-gray-500"
        >
          本额度日还没有捐赠
        </p>
        <div
          v-for="entry in pool?.donations"
          :key="entry.id"
          class="mt-3 pt-3 border-t border-gray-100 flex items-center gap-3"
        >
          <div class="flex-1 min-w-0 break-words">
            <span
              v-if="entry.previous_day"
              class="text-gray-500"
            >上个额度日留言 · </span>
            <span class="font-semibold">{{ entry.donor }}</span> · {{ entry.model }} × {{ entry.amount }}
            <span class="ml-2 text-gray-400">{{ formatBeijingTime(entry.created_at) }}</span>
            <p class="mt-1">
              {{ entry.note }}
            </p>
          </div>
          <button
            v-if="entry.note"
            type="button"
            class="text-rose-600"
            :disabled="busy"
            @click="perform(() => api.hidePublicNote(entry.id), '留言已清除')"
          >
            清除留言
          </button>
        </div>
      </section>
    </div>
    <div class="xl:col-span-5">
      <IssuancePreviewCard
        :payload="preview"
        context-label="添额后公共池将计入已发未用额度"
      />
    </div>
  </div>
</template>

<style scoped>
.panel { background: white; border: 1px solid #e5e7eb; border-radius: 16px; padding: 20px; }
h3 { font-size: 14px; font-weight: 700; color: #111827; }
input:not([type=checkbox]), select { display: block; width: 100%; margin-top: 6px; border: 1px solid #e5e7eb; border-radius: 10px; padding: 7px 9px; }
th, td { padding: 8px 6px; border-bottom: 1px solid #f3f4f6; }
td input[type=number] { width: 60px; margin: 0; }
button:enabled { cursor: pointer; }
</style>
