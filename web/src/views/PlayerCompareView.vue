<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { ArrowLeft, ArrowLeftRight, RefreshCw } from 'lucide-vue-next'
import { distributionApi } from '@/api/distribution.ts'
import { usePrivacyStore } from '@/stores/privacy.ts'
import { useToastStore } from '@/stores/toast.ts'
import { formatBeijingTime as time } from '@/utils/beijingTime.ts'
import type { EvidenceComparison, Side, EvidenceRuleHit } from '@/types/distribution.ts'
import Button from '@/components/ui/Button.vue'
import ComparePlayerSelect from '@/components/players/ComparePlayerSelect.vue'
import FieldComparison from '@/components/players/FieldComparison.vue'
import RpCompareViewer from '@/components/players/RpCompareViewer.vue'
import { fieldNames, frequency, verdicts } from '@/components/players/evidence.ts'

const privacy = usePrivacyStore()
const toast = useToastStore()
const route = useRoute()
const router = useRouter()
const left = ref('')
const right = ref('')
const pair = computed(() => ({ left_player_id: left.value, right_player_id: right.value }))
const ready = computed(() => !!left.value && !!right.value && left.value !== right.value)
const data = ref<EvidenceComparison>()
const error = ref('')
const loading = ref(false)
const saving = ref(false)
const verdict = ref('')
const note = ref('')
const dirty = ref(false)
const levels = {
  strong: '🔴 强关联', suspected: '🟠 疑似关联', public_overlap: '⚪ 仅公网重叠或无强关联',
}
const reasons = {
  gateway_echo: '网关独有回声', static_overlap: '静态重叠', dynamic_growth: '生长对话', personal_quota: '个人额度接力',
}
function explain(rule: EvidenceRuleHit) {
  return [
    rule.reason && reasons[rule.reason], rule.field && fieldNames[rule.field],
    rule.delta != null && '间隔 ' + +(rule.delta / 60).toFixed(1) + ' 分钟',
    rule.components?.join(' + '), rule.markers?.map(m => m === 'dock' ? '桌面停靠栏' : fieldNames[m]).join('、'),
    rule.snapshots && '快照 #' + rule.snapshots.join(' / #'),
    rule.window?.map(t => time(t, { withSeconds: true })).join(' / '),
    !privacy.screenshotMode && privacy.sanitizeText(rule.note),
  ].filter(Boolean).join(' · ')
}

const manual = ref<Record<Side, number | null>>({ left: null, right: null })
let sequence = 0
async function load(side?: Side, id?: number | null) {
  if (side) manual.value[side] = id ?? null
  const current = ++sequence
  error.value = ''
  loading.value = ready.value
  if (!ready.value) return
  try {
    const result = await distributionApi.comparePlayers({
      ...pair.value,
      left_snapshot_id: manual.value.left,
      right_snapshot_id: manual.value.right,
    })
    if (sequence !== current) return
    data.value = result
    if (!dirty.value) {
      verdict.value = result.review?.verdict ?? ''
      note.value = result.review?.note ?? ''
    }
  } catch {
    if (sequence === current) {
      error.value = '比对失败，请检查账号或快照是否仍可用，再刷新比对。'
      data.value = undefined
    }
  } finally {
    if (sequence === current) loading.value = false
  }
}

function syncUrl() {
  const state = { left: left.value, right: right.value }
  if (privacy.screenshotMode) {
    if (route.query.left || route.query.right) {
      void router.replace({ name: 'player-compare', state })
    } else {
      history.replaceState({ ...history.state, ...state }, '')
    }
  } else if ((route.query.left || '') !== left.value || (route.query.right || '') !== right.value) {
    void router.replace({ name: 'player-compare', query: { left: left.value || undefined, right: right.value || undefined } })
  }
}

function choose(a: string, b: string) {
  if (a !== left.value || b !== right.value) {
    const swap = ready.value && a === right.value && b === left.value
    manual.value = swap ? { left: manual.value.right, right: manual.value.left } : { left: null, right: null }
    left.value = a
    right.value = b
    data.value = undefined
    if (!swap) {
      dirty.value = false
      note.value = verdict.value = ''
    }
    void load()
  }
  syncUrl()
}

watch(() => route.query, q => {
  if (route.name !== 'player-compare') return
  const source = q.left || q.right ? q : history.state
  choose(String(source?.left || ''), String(source?.right || ''))
}, { immediate: true })
watch(() => privacy.screenshotMode, syncUrl, { flush: 'sync' })

async function save() {
  if (privacy.screenshotMode || !data.value || saving.value) return
  const current = pair.value
  saving.value = true
  try {
    await distributionApi.saveEvidenceReview({ ...current, verdict: verdict.value, note: note.value })
    if (current !== pair.value || !data.value) return
    dirty.value = false
    toast.success('复核结论已保存')
    await load()
  } catch {
    toast.error('保存失败，请确认两个账号都有观测记录')
  } finally {
    saving.value = false
  }
}
</script>

<template>
  <div class="space-y-4 text-xs text-gray-800">
    <header class="flex items-center justify-between flex-wrap gap-3">
      <h1 class="text-xl font-bold tracking-tight">
        双号证据并排比对
      </h1>
      <div class="flex items-center gap-2">
        <Button
          size="sm"
          @click="router.push({ name: 'players' })"
        >
          <ArrowLeft class="size-4" />返回玩家列表
        </Button>
        <Button
          size="sm"
          variant="primary"
          :disabled="!ready || saving"
          :loading="loading"
          @click="load()"
        >
          <RefreshCw class="size-4" />刷新比对
        </Button>
      </div>
    </header>
    <section class="rounded-2xl border border-gray-200 shadow-xs p-4 bg-white grid gap-4 md:grid-cols-[1fr_auto_1fr] items-center">
      <ComparePlayerSelect
        :id="left"
        label="A"
        :other="right"
        @select="choose($event,right)"
      />
      <Button
        size="sm"
        :disabled="!ready"
        @click="choose(right,left)"
      >
        <ArrowLeftRight class="size-4" />互换左右
      </Button>
      <ComparePlayerSelect
        :id="right"
        label="B"
        :other="left"
        @select="choose(left,$event)"
      />
    </section>
    <p
      v-if="!ready"
      class="py-16 text-center text-gray-500"
    >
      请分别选择两个不同账号，查看规则、环境与 RP 样本。
    </p>
    <p
      v-else-if="error"
      class="rounded-xl bg-rose-50 text-rose-800 p-4"
    >
      {{ error }}
    </p>
    <p
      v-else-if="!data"
      class="py-12 text-center text-gray-500"
    >
      正在汇总两个账号的观测记录…
    </p>
    <template v-if="data">
      <div class="grid lg:grid-cols-[1.6fr_1fr] gap-4">
        <section class="bg-white rounded-2xl border border-gray-200 p-4 shadow-xs space-y-3">
          <h2 class="text-base font-bold">
            {{ data.dismissed ? '⚪ 已排除误报' : levels[data.summary.level] }}
          </h2>
          <p class="text-gray-500">
            规则汇总账号历史。切换快照仅影响下方逐项对照。
          </p>
          <div
            v-for="rule in data.summary.rules"
            :key="rule.rule_code"
            class="p-3 rounded-xl space-y-1"
            :class="data.dismissed ? 'bg-gray-50 text-gray-600' : rule.rule_code.startsWith('R') ? 'bg-rose-50 text-rose-900' : 'bg-orange-50 text-orange-900'"
          >
            <div class="flex justify-between gap-1 flex-wrap">
              <b>[{{ rule.rule_code }}] {{ rule.label }}</b><span>站内 {{ frequency(rule) }}</span>
            </div>
            <p
              v-if="explain(rule)"
              class="leading-relaxed"
            >
              {{ explain(rule) }}
            </p>
          </div>
        </section>
        <form
          class="rounded-2xl bg-white border border-gray-200 p-4 shadow-xs space-y-3"
          @submit.prevent="save"
        >
          <h2 class="font-bold text-sm">
            人工复核
          </h2>
          <div
            v-if="data.review?.verdict === 'false_positive' && data.pending_review"
            role="status"
            class="rounded-xl border border-amber-300 bg-amber-50 p-3 leading-relaxed text-amber-900"
          >
            <strong class="block">排除误报后新触发 · 待复核</strong>
            上次排除误报后检测到新证据。核实后若仍属误报，保留「排除误报」并点击「保存复核结论」，即可将本次证据加入豁免快照。
          </div>
          <p class="text-gray-500">
            {{ data.review ? '上次复核 · ' + time(data.review.updated_at, { withYear: true, withSeconds: true }) : '尚无复核记录' }}
          </p>
          <select
            v-model="verdict"
            class="w-full border border-gray-200 p-2 rounded-xl"
            aria-label="复核结论"
            :disabled="privacy.screenshotMode || saving"
            @change="dirty=true"
          >
            <option
              v-for="(label,key) in verdicts"
              :key="key"
              :value="key"
            >
              {{ label }}
            </option>
            <option
              v-if="verdict && !verdicts[verdict]"
              :value="verdict"
            >
              {{ privacy.screenshotMode ? '其他结论' : verdict }}
            </option>
          </select>
          <p
            v-if="privacy.screenshotMode"
            class="text-gray-500"
          >
            截图模式已隐藏复核备注并锁定编辑
          </p>
          <template v-else>
            <textarea
              v-model="note"
              :disabled="saving"
              maxlength="4000"
              rows="3"
              class="w-full p-3 rounded-xl border border-gray-200"
              placeholder="记录判断依据与待核实事项"
              @input="dirty=true"
            />
            <Button
              type="submit"
              variant="primary"
              size="sm"
              :loading="saving"
              :disabled="loading"
            >
              保存复核结论
            </Button>
          </template>
        </form>
      </div>
      <FieldComparison
        :data="data"
        :manual="manual"
        :busy="loading || saving"
        @snapshot="load"
      />
      <RpCompareViewer
        :data="data"
        :pair="pair"
        @released="load()"
      />
    </template>
  </div>
</template>
