<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { distributionApi } from '@/api/distribution.ts'
import type {
  CapacityAccountBreakdown,
  CapacityModelRow,
} from '@/types/distribution.ts'
import type { AccountWithStats } from '@/types/accounts.ts'
import { useAccountsStore } from '@/stores/accounts.ts'
import { useCapacityStore } from '@/stores/capacity.ts'
import { usePrivacyStore } from '@/stores/privacy.ts'
import { useSystemStore } from '@/stores/system.ts'
import { useToastStore } from '@/stores/toast.ts'
import { useConfirm } from '@/composables/useConfirm.ts'
import { usePolling } from '@/composables/usePolling.ts'
import { formatBeijingTime } from '@/utils/beijingTime.ts'
import { formatLargeTokens, shortModelTag } from '@/utils/modelNames.ts'
import Button from '@/components/ui/Button.vue'
import Badge from '@/components/ui/Badge.vue'
import DualQuotaBar from '@/components/channels/DualQuotaBar.vue'
import CalibrateQuotaModal from '@/components/channels/CalibrateQuotaModal.vue'
import ExternalUpstreamsPanel from '@/components/channels/ExternalUpstreamsPanel.vue'
import AccountTable from '@/components/accounts/AccountTable.vue'
import AccountPresetsRibbon from '@/components/accounts/AccountPresetsRibbon.vue'
import AccountGroupTabs from '@/components/accounts/AccountGroupTabs.vue'
import SavePresetSnapshotModal from '@/components/accounts/SavePresetSnapshotModal.vue'
import CookieImportModal from '@/components/modals/CookieImportModal.vue'
import EditAccountModal from '@/components/modals/EditAccountModal.vue'
import {
  ArrowRightLeft,
  CheckCircle2,
  Globe,
  Plus,
  Radio,
  RefreshCw,
  RotateCcw,
  Server,
  Unlock,
} from 'lucide-vue-next'

const accountsStore = useAccountsStore()
const capacityStore = useCapacityStore()
const privacyStore = usePrivacyStore()
const systemStore = useSystemStore()
const toast = useToastStore()
const { confirm } = useConfirm()

// 原有账号凭据运维完整状态
const importModalOpen = ref(false)
const editModalOpen = ref(false)
const editingAccount = ref<AccountWithStats | null>(null)
const snapshotModalOpen = ref(false)
const selectedGroup = ref<string>('ALL')
const syncingGe = ref(false)

// 焦点模型与校准弹窗状态
const focusModelId = ref<string>('gemini-4-carbon')
const calibrateModalOpen = ref(false)
const calibratingAccount = ref<CapacityAccountBreakdown | null>(null)
const clearingAccId = ref<string | null>(null)

const pgModels = computed<CapacityModelRow[]>(() => capacityStore.pgModels)

watch(
  pgModels,
  (list) => {
    if (list.length > 0 && !list.some((m) => m.model === focusModelId.value)) {
      focusModelId.value = list[0].model
    }
  },
  { immediate: true }
)

const focusedModelRow = computed<CapacityModelRow | null>(() => {
  return pgModels.value.find((m) => m.model === focusModelId.value) || pgModels.value[0] || null
})

const geStatus = computed(() => capacityStore.snapshot?.ge_status || null)

const geUsedPercent = computed(() => {
  if (!geStatus.value || !geStatus.value.quota_daily) return 0
  return Math.min(100, Math.round((geStatus.value.used_today / geStatus.value.quota_daily) * 100))
})

onMounted(() => {
  void accountsStore.fetchPresets()
  void accountsStore.fetchGroups()
  window.addEventListener('asp:global-refresh', onGlobalRefresh)
})

onUnmounted(() => {
  window.removeEventListener('asp:global-refresh', onGlobalRefresh)
})

function onGlobalRefresh() {
  void Promise.all([accountsStore.fetchAll(), capacityStore.fetchCapacity()])
}

usePolling(
  async () => {
    await Promise.allSettled([accountsStore.fetchAll(), capacityStore.fetchCapacity()])
  },
  8000,
  { key: 'channels_view_poll' }
)

const allGroups = computed(() => {
  const set = new Set<string>()
  accountsStore.accounts.forEach((a) => {
    if (a.group) set.add(a.group)
  })
  accountsStore.groups.forEach((g) => {
    if (g) set.add(g)
  })
  return Array.from(set).sort()
})

const filteredAccounts = computed(() => {
  if (selectedGroup.value === 'ALL') {
    return accountsStore.accountRows
  }
  return accountsStore.accountRows.filter((a) => (a.group || 'default') === selectedGroup.value)
})

const enabledCount = computed(() => accountsStore.accounts.filter((a) => a.enabled !== false).length)

function handleEditName(acc: AccountWithStats) {
  editingAccount.value = acc
  editModalOpen.value = true
}

async function handleClearAllCooldowns() {
  if (
    await confirm({
      title: '重置所有冷却锁定',
      message: '确定要清除全部 PG 账号的所有模型 429 锁定吗？',
      confirmText: '重置锁定',
      variant: 'danger',
    })
  ) {
    await systemStore.clearCooldown()
    await Promise.all([accountsStore.fetchAll(), capacityStore.fetchCapacity()])
  }
}

async function handleClearSingleAccountModelLock(accountId: string, modelId: string) {
  clearingAccId.value = accountId
  try {
    await systemStore.clearCooldown({ account_id: accountId, model: modelId })
    await Promise.all([accountsStore.fetchAll(), capacityStore.fetchCapacity()])
    toast.success('已解除该号位在此模型上的 429 锁定标记')
  } finally {
    clearingAccId.value = null
  }
}

async function handleForceNext() {
  await systemStore.forceNextAccount()
  await accountsStore.fetchAll()
}

async function handleApplyPreset(presetId: string) {
  await accountsStore.applyPreset(presetId)
  await capacityStore.fetchCapacity()
}

async function handleDeletePreset(presetId: string, name: string) {
  if (
    await confirm({
      title: '删除预设方案',
      message: `确定删除自定义方案「${name}」吗？`,
      confirmText: '删除',
      variant: 'danger',
    })
  ) {
    await accountsStore.deletePreset(presetId)
  }
}

async function handleSyncGeKeys() {
  syncingGe.value = true
  try {
    const res = await distributionApi.syncGeKeys()
    if (!res.ok) {
      toast.error(`GE 密钥同步失败：${res.reason || '配置文件读写异常'}`)
    } else if (res.skipped) {
      toast.warning(`未执行 GE 同步：${res.reason || '同机 GE 未启用'}`)
    } else {
      toast.success(`已热同步 ${res.synced} 把授权密钥至同机 GE (:8800)`)
    }
    await capacityStore.fetchCapacity()
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '同步 GE 密钥失败')
  } finally {
    syncingGe.value = false
  }
}

function openCalibrateModal(acc: CapacityAccountBreakdown) {
  calibratingAccount.value = acc
  calibrateModalOpen.value = true
}
</script>

<template>
  <div class="space-y-6">
    <!-- Top Operational Bar (完整保留全部既有账号运维按钮) -->
    <div class="flex flex-col lg:flex-row lg:items-center justify-between gap-4">
      <div>
        <h2 class="text-xl font-bold text-gray-900 tracking-tight">
          上游渠道与号池运维
        </h2>
        <p class="text-xs text-gray-500 mt-0.5">
          7 个 PG 号位双阈值实时算力体检、手动余量校准、Cookie 凭据轮换与同机 GE (:8800) 共享池监控。
        </p>
      </div>

      <div class="flex items-center gap-2 flex-wrap">
        <Button
          variant="outline"
          size="sm"
          :loading="systemStore.resettingCooldown"
          title="清除所有账号的 429 冷却与配额耗尽标记"
          @click="handleClearAllCooldowns"
        >
          <RotateCcw class="w-3.5 h-3.5" />
          <span>重置全部锁定</span>
        </Button>

        <Button
          variant="outline"
          size="sm"
          :loading="accountsStore.refreshingTiers"
          title="向 Google AI Studio 重新探测全部账号邮箱与订阅等级"
          @click="accountsStore.refreshAllTiers()"
        >
          <RefreshCw class="w-3.5 h-3.5" />
          <span>重检订阅等级</span>
        </Button>

        <Button
          variant="outline"
          size="sm"
          :loading="systemStore.switchingNext"
          title="手动顺延切换至下一个可用账号"
          @click="handleForceNext"
        >
          <ArrowRightLeft class="w-3.5 h-3.5" />
          <span>切换下一账号</span>
        </Button>

        <Button
          variant="primary"
          size="sm"
          @click="importModalOpen = true"
        >
          <Plus class="w-3.5 h-3.5" />
          <span>导入 Cookies</span>
        </Button>
      </div>
    </div>

    <!-- 1. GE 企业共享池 (:8800) 实时状态卡 -->
    <section class="bg-white border border-blue-200/80 rounded-2xl p-4 sm:p-5 shadow-xs space-y-3">
      <div class="flex flex-col md:flex-row md:items-center justify-between gap-3">
        <div class="flex items-center gap-3">
          <div class="w-9 h-9 rounded-xl bg-blue-50 border border-blue-200/70 text-blue-600 flex items-center justify-center shrink-0">
            <Server class="w-4 h-4" />
          </div>
          <div>
            <div class="flex items-center gap-2 flex-wrap">
              <h3 class="text-sm font-bold text-gray-900">
                GE 企业共享池 (:8800)
              </h3>
              <Badge
                size="sm"
                :variant="geStatus?.online ? 'blue' : 'red'"
              >
                {{ geStatus?.online ? (geStatus.stale ? '在线 (缓存)' : '在线运行中') : '离线 / 未连接' }}
              </Badge>
              <span
                v-if="geStatus"
                class="text-[11px] font-mono text-gray-400"
              >
                距太平洋零点重置 {{ capacityStore.geCountdownText }}
              </span>
            </div>
            <p class="text-xs text-gray-500 mt-0.5">
              美国太平洋时间每日零点重置（北京时间夏季 15:00、冬季 16:00）。回答与跳过均计入配额。
              <span
                v-if="geStatus?.stale"
                class="text-amber-700"
              >当前为网关流水估算。</span>
            </p>
          </div>
        </div>

        <div class="flex items-center gap-3 flex-wrap">
          <div
            v-if="geStatus"
            class="flex items-center gap-3 text-xs font-mono bg-blue-50/50 border border-blue-100 px-3 py-1.5 rounded-xl"
          >
            <span>已回答 <strong class="text-emerald-700">{{ geStatus.answered_today }}</strong></span>
            <span class="text-gray-300">|</span>
            <span>已跳过 <strong class="text-amber-700">{{ geStatus.skipped_today }}</strong></span>
            <span class="text-gray-300">|</span>
            <span>在途 <strong class="text-blue-700">{{ geStatus.inflight }}</strong></span>
            <span class="text-gray-300">|</span>
            <span>
              剩余 <strong class="text-blue-900 text-sm">{{ geStatus.remaining_today }}</strong> / {{ geStatus.quota_daily }}
            </span>
          </div>

          <Button
            variant="secondary"
            size="sm"
            :loading="syncingGe"
            @click="handleSyncGeKeys"
          >
            <RefreshCw class="w-3.5 h-3.5 text-blue-600" />
            <span>一键同步 GE 密钥</span>
          </Button>
        </div>
      </div>

      <div
        v-if="geStatus"
        class="h-2 bg-gray-100 rounded-full overflow-hidden border border-gray-200/60"
      >
        <div
          class="h-full bg-blue-500 transition-all rounded-full"
          :style="{ width: `${geUsedPercent}%` }"
        />
      </div>
    </section>

    <ExternalUpstreamsPanel @changed="capacityStore.fetchCapacity()" />

    <!-- 2. PG 号池：焦点模型切换条 + 单号「请求次数 + Token 双维配额进度条」面板 -->
    <section
      v-if="pgModels.length > 0"
      class="bg-white border border-gray-200/85 rounded-2xl p-5 shadow-xs space-y-4"
    >
      <!-- Focus Model Switcher Ribbon -->
      <div class="flex flex-col xl:flex-row xl:items-center justify-between gap-3 pb-3 border-b border-gray-100">
        <div class="space-y-1">
          <h3 class="text-sm font-bold text-gray-900">
            PG 号池焦点模型双维配额透视（次数 × Token 短板 + 斜纹日锁 + 手动校准）
          </h3>
          <div class="flex items-center gap-3 text-[11px] text-gray-500 flex-wrap">
            <span class="inline-flex items-center gap-1">
              <span class="w-2.5 h-2.5 rounded-xs bg-brand-600" /> 已用次数
            </span>
            <span class="inline-flex items-center gap-1">
              <span class="w-2.5 h-2.5 rounded-xs bg-indigo-500" /> 已用 Token
            </span>
            <span class="inline-flex items-center gap-1">
              <span class="w-2.5 h-2.5 rounded-xs bg-amber-400 border border-dashed border-amber-700" /> 503 暗扣估算
            </span>
            <span class="inline-flex items-center gap-1">
              <span class="w-2.5 h-2.5 rounded-xs bg-rose-200" /> 斜纹 = 429 日锁 / 离线锁死容量
            </span>
          </div>
        </div>

        <!-- Focus Model Pills -->
        <div class="flex flex-wrap gap-1.5">
          <button
            v-for="m in pgModels"
            :key="m.model"
            type="button"
            class="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-xl text-xs font-semibold border transition-all cursor-pointer"
            :class="
              focusModelId === m.model
                ? 'bg-brand-600 text-white border-brand-600 shadow-2xs'
                : 'bg-gray-50 hover:bg-gray-100 text-gray-700 border-gray-200/80'
            "
            @click="focusModelId = m.model"
          >
            <span>{{ shortModelTag(m.model) }}</span>
            <span
              class="px-1.5 py-0.2 rounded text-[10px] font-mono tabular-nums"
              :class="
                focusModelId === m.model
                  ? 'bg-white/20 text-white'
                  : 'bg-white text-gray-600 border border-gray-200/60'
              "
            >
              {{ m.supply.effective_remaining }}
            </span>
          </button>
        </div>
      </div>

      <!-- Focused Model Summary Strip -->
      <div
        v-if="focusedModelRow"
        class="space-y-4"
      >
        <div class="flex flex-wrap items-center justify-between gap-2 px-3.5 py-2.5 rounded-xl bg-gray-50 border border-gray-200/70 text-xs">
          <div class="flex flex-wrap items-center gap-x-4 gap-y-1">
            <span class="font-bold text-gray-900">
              {{ focusedModelRow.display_name }} (<code>{{ focusedModelRow.model }}</code>)
            </span>
            <span>
              健康号位: <strong class="font-mono">{{ focusedModelRow.supply.accounts_healthy }}/{{ focusedModelRow.supply.accounts_total }}</strong>
            </span>
            <span>
              物理剩余: <strong class="font-mono">{{ focusedModelRow.supply.remaining_requests_raw }} 次</strong> /
              <strong class="font-mono">{{ formatLargeTokens(focusedModelRow.supply.remaining_tokens_raw) }}</strong>
            </span>
            <span>
              平衡点: <strong class="font-mono">{{ formatLargeTokens(focusedModelRow.supply.breakeven_tokens) }}/次</strong>
              (实测 P75: <strong class="font-mono">{{ formatLargeTokens(focusedModelRow.supply.p75_tokens_per_call) }}/次</strong>)
            </span>
          </div>

          <div class="font-mono font-bold text-emerald-700">
            全池真实等效余 {{ focusedModelRow.supply.effective_remaining }} 次 · 安全可再发 {{ focusedModelRow.evaluation.safe_to_issue }} 次
          </div>
        </div>

        <!-- Per-PG-Account Dual Quota Cards -->
        <div class="grid grid-cols-1 md:grid-cols-2 xl:grid-cols-3 gap-3.5">
          <div
            v-for="(acc, idx) in focusedModelRow.accounts"
            :key="acc.account_id"
            class="p-4 rounded-2xl border transition-all space-y-3"
            :class="
              !acc.enabled
                ? 'bg-gray-50/70 border-gray-200 opacity-65'
                : !acc.healthy || acc.status !== 'healthy'
                  ? 'bg-rose-50/20 border-rose-200/90'
                  : 'bg-white border-gray-200/85 hover:border-gray-300 shadow-2xs'
            "
          >
            <!-- Card Header: Account Identity & Health Signals -->
            <div class="flex items-start justify-between gap-2">
              <div class="min-w-0">
                <div class="flex items-center gap-1.5 flex-wrap">
                  <span class="font-bold text-xs text-gray-900 font-mono truncate">
                    {{ privacyStore.maskAccountName(acc.name, idx, acc.account_id) }}
                  </span>
                  <span class="px-1.5 py-0.2 rounded-md bg-gray-100 text-gray-700 text-[10px] font-mono font-semibold">
                    {{ acc.tier }}
                  </span>
                  <span
                    v-if="acc.inflight > 0"
                    class="px-1.5 py-0.2 rounded-md bg-emerald-50 text-emerald-700 border border-emerald-200 text-[10px] font-mono font-bold"
                  >
                    在途 {{ acc.inflight }}
                  </span>
                </div>

                <!-- 3 Compact Hardcore Health Signals -->
                <div class="flex flex-wrap items-center gap-x-2.5 gap-y-0.5 text-[10px] text-gray-500 font-mono mt-1">
                  <span
                    class="inline-flex items-center gap-0.5"
                    :class="acc.extension_connected ? 'text-emerald-600' : 'text-gray-400'"
                  >
                    <Radio class="w-2.5 h-2.5" />
                    {{ acc.extension_connected ? '保活已连' : '无扩展心跳' }}
                  </span>
                  <span
                    class="inline-flex items-center gap-0.5"
                    :class="acc.proxy_ok ? 'text-indigo-600' : 'text-rose-600'"
                  >
                    <Globe class="w-2.5 h-2.5" />
                    {{ acc.proxy_ok ? '代理正常' : '代理异常' }}
                  </span>
                  <span v-if="acc.last_used">
                    最近 {{ formatBeijingTime(acc.last_used) }}
                  </span>
                </div>
              </div>

              <!-- Quick Unlock Button if Locked -->
              <button
                v-if="acc.status === 'locked'"
                type="button"
                :disabled="clearingAccId === acc.account_id"
                class="inline-flex items-center gap-1 px-2 py-1 rounded-lg bg-rose-50 hover:bg-rose-100 text-rose-700 border border-rose-200 text-[11px] font-medium cursor-pointer shrink-0"
                title="解除该账号在当前焦点模型上的 429 日锁"
                @click="handleClearSingleAccountModelLock(acc.account_id, focusedModelRow.model)"
              >
                <Unlock class="w-3 h-3" />
                <span>解锁</span>
              </button>
              <CheckCircle2
                v-else-if="acc.healthy && acc.enabled"
                class="w-4 h-4 text-emerald-500 shrink-0"
              />
            </div>

            <!-- Dual-Dimension Quota Bar + One-Click Calibrate -->
            <DualQuotaBar
              :account="acc"
              show-calibrate
              @calibrate="openCalibrateModal"
            />
          </div>
        </div>
      </div>
    </section>

    <!-- 3. 原有完整账号凭据导入、预设方案、分组与子账号调度运维台 -->
    <section class="space-y-4">
      <div class="flex items-center justify-between">
        <h3 class="text-sm font-bold text-gray-800">
          PG 账号凭据库、分组方案与 Cookie 探活管理
        </h3>
      </div>

      <AccountPresetsRibbon
        :presets="accountsStore.presets"
        :applying-preset-id="accountsStore.applyingPresetId"
        @open-snapshot-modal="snapshotModalOpen = true"
        @apply-preset="handleApplyPreset"
        @delete-preset="handleDeletePreset"
      />

      <AccountGroupTabs
        v-model:selected-group="selectedGroup"
        :groups="allGroups"
        :total-count="accountsStore.accounts.length"
      />

      <AccountTable
        :accounts="filteredAccounts"
        :active-id="accountsStore.activeId"
        @edit-name="handleEditName"
      />
    </section>

    <!-- Modals -->
    <CalibrateQuotaModal
      v-model="calibrateModalOpen"
      :account="calibratingAccount"
      :model="focusedModelRow?.model || focusModelId"
      :model-display-name="focusedModelRow?.display_name"
    />

    <SavePresetSnapshotModal
      v-model="snapshotModalOpen"
      :enabled-count="enabledCount"
    />

    <CookieImportModal v-model="importModalOpen" />

    <EditAccountModal
      v-model="editModalOpen"
      :account="editingAccount"
    />
  </div>
</template>
