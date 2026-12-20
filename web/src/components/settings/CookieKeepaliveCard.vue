<script setup lang="ts">
import { computed, ref } from 'vue'
import { systemApi } from '@/api/system.ts'
import { useAccountsStore } from '@/stores/accounts.ts'
import { useToastStore } from '@/stores/toast.ts'
import { usePolling } from '@/composables/usePolling.ts'
import type {
  CookieKeepaliveConfig,
  ExtensionStatusResponse,
  PoolCookiesResponse,
} from '@/types/system.ts'
import Badge from '@/components/ui/Badge.vue'
import Button from '@/components/ui/Button.vue'
import ConfigInput from '@/components/config/ConfigInput.vue'
import ConfigSwitch from '@/components/config/ConfigSwitch.vue'
import {
  Clock,
  Download,
  Puzzle,
  RefreshCw,
  Save,
  ShieldCheck,
  Sparkles,
} from 'lucide-vue-next'

const emit = defineEmits<{
  saved: [config: CookieKeepaliveConfig]
}>()

const toast = useToastStore()
const accountsStore = useAccountsStore()

const keepaliveData = ref<PoolCookiesResponse | null>(null)
const extStatus = ref<ExtensionStatusResponse | null>(null)

const enabled = ref(true)
const refreshOnExpired = ref(true)
const intervalMinutes = ref<number>(7)
const extensionIntervalMinutes = ref<number>(5)
const formDirty = ref(false)

const saving = ref(false)
const refreshingCookies = ref(false)
const triggeringRefresh = ref(false)
const triggeringImport = ref(false)

const connectedInstances = computed(() => extStatus.value?.connected_instances ?? [])
const isExtensionOnline = computed(() => Boolean(extStatus.value?.connected))

const lastSyncSummary = computed(() => {
  const res = extStatus.value?.last_sync_result
  const ts = extStatus.value?.last_sync_at
  if (!res && !ts) return '尚未收到扩展同步记录'
  const timeText = ts
    ? new Date(ts * 1000).toLocaleTimeString('zh-CN', { hour12: false })
    : '-'
  const detail = res?.message || res?.error || (res?.ok ? '同步成功' : '同步未完成')
  return `${timeText} · ${detail}`
})

function applyServerConfig(cfg: CookieKeepaliveConfig) {
  enabled.value = Boolean(cfg.enabled)
  refreshOnExpired.value = Boolean(cfg.refresh_on_expired)
  intervalMinutes.value = Number(cfg.interval_minutes) || 7
  extensionIntervalMinutes.value = Number(cfg.extension_interval_minutes) || 5
  formDirty.value = false
}

async function fetchStatus(syncForm = false) {
  const [cookiesRes, extRes] = await Promise.all([
    systemApi.getPoolCookies(),
    systemApi.getExtensionStatus(),
  ])
  keepaliveData.value = cookiesRes
  extStatus.value = extRes
  if (syncForm || !formDirty.value) {
    applyServerConfig(cookiesRes.config)
  }
}

usePolling(
  async () => {
    await fetchStatus(false)
  },
  15000,
  { key: 'cookie_keepalive_and_extension_status', immediate: true },
)

function onEnabledChange(val: boolean) {
  enabled.value = val
  formDirty.value = true
}

function onRefreshOnExpiredChange(val: boolean) {
  refreshOnExpired.value = val
  formDirty.value = true
}

function onIntervalChange(val: string | number | null) {
  const num = Number(val)
  intervalMinutes.value = Number.isFinite(num) ? num : 7
  formDirty.value = true
}

function onExtIntervalChange(val: string | number | null) {
  const num = Number(val)
  extensionIntervalMinutes.value = Number.isFinite(num) ? num : 5
  formDirty.value = true
}

function shortInstanceId(iid: string): string {
  return iid.length > 6 ? iid.slice(-6) : iid
}

async function handleSave() {
  if (
    !Number.isFinite(intervalMinutes.value) ||
    intervalMinutes.value < 1 ||
    intervalMinutes.value > 240
  ) {
    toast.error('服务端轮换间隔必须在 1 ~ 240 分钟之间')
    return
  }
  if (
    !Number.isFinite(extensionIntervalMinutes.value) ||
    extensionIntervalMinutes.value < 1 ||
    extensionIntervalMinutes.value > 240
  ) {
    toast.error('扩展同步间隔必须在 1 ~ 240 分钟之间')
    return
  }
  saving.value = true
  try {
    const res = await systemApi.updatePoolCookies({
      enabled: enabled.value,
      interval_minutes: intervalMinutes.value,
      extension_interval_minutes: extensionIntervalMinutes.value,
      refresh_on_expired: refreshOnExpired.value,
    })
    applyServerConfig(res.config)
    await fetchStatus(false)
    toast.success('Cookie 自动保活与扩展同步配置已保存并立即下发')
    emit('saved', res.config)
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : '保存保活配置失败'
    toast.error(msg)
  } finally {
    saving.value = false
  }
}

async function handleRefreshCookiesNow() {
  refreshingCookies.value = true
  try {
    const res = await systemApi.refreshPoolCookies()
    if (!res.ok) {
      toast.error(res.error || 'Cookie 续期未完成')
      return
    }
    await fetchStatus(false)
    const failCount = res.failed_count ?? 0
    const summaryMsg = `Cookie 立即续期完成：成功 ${res.ok_count ?? 0}，变更 ${res.changed_count ?? 0}，失败 ${failCount}`
    if (failCount > 0) {
      toast.warning(summaryMsg, 4500)
    } else {
      toast.success(summaryMsg)
    }
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : '立即续期 Cookie 失败'
    toast.error(msg)
  } finally {
    refreshingCookies.value = false
  }
}

async function handleTriggerExtensionRefresh() {
  triggeringRefresh.value = true
  try {
    const res = await systemApi.triggerExtension({
      mode: 'update_only',
      force_tab: true,
      reason: 'manual_ui',
    })
    await fetchStatus(false)
    if (!res.ok) {
      toast.error(res.error_summary || res.error || '通知扩展刷新未成功')
      return
    }
    const failCount = res.failed_count ?? 0
    if (failCount > 0) {
      const baseMsg =
        res.message ||
        `已同步更新 ${res.updated_count ?? 0} 个号池账号（失败 ${failCount} 个）`
      toast.warning(
        res.error_summary && !baseMsg.includes(res.error_summary)
          ? `${baseMsg}（${res.error_summary}）`
          : baseMsg,
        5000,
      )
    } else {
      toast.success(res.message || `已同步更新 ${res.updated_count ?? 0} 个号池账号`)
    }
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : '通知扩展刷新失败'
    toast.error(msg)
  } finally {
    triggeringRefresh.value = false
  }
}

async function handleTriggerExtensionImportAll() {
  triggeringImport.value = true
  try {
    const res = await systemApi.triggerExtension({
      mode: 'import_all',
      force_tab: false,
      reason: 'console_import_all',
    })
    await fetchStatus(false)
    if (!res.ok) {
      toast.error(res.error_summary || res.error || '从扩展一键导入未成功')
      return
    }
    await accountsStore.fetchAll().catch(() => {})
    const failCount = res.failed_count ?? 0
    if (failCount > 0) {
      const baseMsg =
        res.message ||
        `扩展导入完成：新增 ${res.imported_count ?? 0} 个，更新 ${res.updated_count ?? 0} 个，失败 ${failCount} 个`
      toast.warning(
        res.error_summary && !baseMsg.includes(res.error_summary)
          ? `${baseMsg}（${res.error_summary}）`
          : baseMsg,
        5000,
      )
    } else {
      toast.success(
        res.message ||
          `扩展导入完成：新增 ${res.imported_count ?? 0} 个，更新 ${res.updated_count ?? 0} 个`,
      )
    }
  } catch (err: unknown) {
    const msg = err instanceof Error ? err.message : '从扩展一键导入失败'
    toast.error(msg)
  } finally {
    triggeringImport.value = false
  }
}
</script>

<template>
  <div class="bg-white border border-gray-200/80 rounded-2xl p-6 shadow-xs space-y-5">
    <!-- Header -->
    <div class="flex flex-col lg:flex-row lg:items-center justify-between gap-3 border-b border-gray-100 pb-4">
      <div class="flex items-center gap-2.5">
        <div class="p-2 rounded-xl bg-teal-50 text-teal-600 border border-teal-100">
          <ShieldCheck class="w-5 h-5" />
        </div>
        <div>
          <h3 class="font-semibold text-gray-900 text-sm flex flex-wrap items-center gap-2">
            <span>Cookie 自动保活与浏览器扩展</span>
            <Badge
              :variant="isExtensionOnline ? 'green' : 'gray'"
              size="sm"
            >
              {{
                isExtensionOnline
                  ? `扩展在线 (${connectedInstances.length})`
                  : '扩展未连接'
              }}
            </Badge>
            <Badge
              v-if="keepaliveData?.last_run_text"
              variant="blue"
              size="sm"
            >
              上次巡检 {{ keepaliveData.last_run_text }} (成功 {{ keepaliveData.ok }} / 失败 {{ keepaliveData.failed }})
            </Badge>
          </h3>
          <p class="text-xs text-gray-400 mt-0.5">
            生成请求拥有最高优先级；定时保活严格等待账号组连续空闲满 2 秒，增量回写不打断长流
          </p>
        </div>
      </div>

      <div class="flex flex-wrap items-center gap-2">
        <Button
          variant="secondary"
          size="sm"
          :loading="refreshingCookies"
          @click="handleRefreshCookiesNow"
        >
          <RefreshCw class="w-3.5 h-3.5" />
          <span>立即续期 Cookie</span>
        </Button>

        <Button
          variant="secondary"
          size="sm"
          :loading="triggeringRefresh"
          :disabled="!isExtensionOnline"
          @click="handleTriggerExtensionRefresh"
        >
          <Sparkles class="w-3.5 h-3.5" />
          <span>通知扩展刷新</span>
        </Button>

        <Button
          variant="secondary"
          size="sm"
          :loading="triggeringImport"
          :disabled="!isExtensionOnline"
          @click="handleTriggerExtensionImportAll"
        >
          <Download class="w-3.5 h-3.5" />
          <span>从扩展一键导入</span>
        </Button>

        <Button
          variant="primary"
          size="sm"
          :loading="saving"
          @click="handleSave"
        >
          <Save class="w-3.5 h-3.5" />
          <span>保存保活配置</span>
        </Button>
      </div>
    </div>

    <!-- Connected Browser Extension Instances -->
    <div class="p-4 bg-gray-50/70 border border-gray-200/70 rounded-2xl space-y-3">
      <div class="flex flex-col sm:flex-row sm:items-center justify-between gap-2">
        <div class="flex items-center gap-2 text-xs font-semibold text-gray-800">
          <Puzzle class="w-4 h-4 text-teal-600" />
          <span>桌面浏览器扩展实例 (v2.2.0 协议兼容)</span>
        </div>
        <div class="text-[11px] text-gray-500 flex items-center gap-1.5">
          <Clock class="w-3.5 h-3.5 text-gray-400 shrink-0" />
          <span class="truncate">{{ lastSyncSummary }}</span>
        </div>
      </div>

      <div
        v-if="connectedInstances.length > 0"
        class="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 gap-2.5"
      >
        <div
          v-for="inst in connectedInstances"
          :key="inst.instance_id"
          class="px-3.5 py-2.5 bg-white border border-gray-200/80 rounded-xl flex items-center justify-between gap-2"
        >
          <div class="min-w-0">
            <div class="text-xs font-semibold text-gray-900 truncate">
              {{ inst.browser_label || inst.browser_hint || 'Chromium 浏览器' }}
            </div>
            <div class="text-[11px] text-gray-400 font-mono mt-0.5">
              #{{ shortInstanceId(inst.instance_id) }}
              <span v-if="inst.extension_version"> · v{{ inst.extension_version }}</span>
            </div>
          </div>
          <Badge
            variant="green"
            size="sm"
          >
            {{ inst.last_seen_age_seconds ?? 0 }}s 前活跃
          </Badge>
        </div>
      </div>

      <div
        v-else
        class="text-xs text-gray-500 leading-relaxed"
      >
        当前暂无在线的桌面 Chrome / Edge 扩展实例。开启「AI Studio PG · Cookie 同步」扩展并填入当前网关地址与管理密码后，将自动通过长轮询保持实时同步。
      </div>
    </div>

    <!-- Keepalive Configuration Controls -->
    <div class="grid grid-cols-1 md:grid-cols-2 gap-4">
      <ConfigSwitch
        :model-value="enabled"
        label="启用后台自动保活"
        description="定时轮换 __Secure-1PSIDTS / SIDCC 滚动凭据并自动通知在线扩展"
        @update:model-value="onEnabledChange"
      />

      <ConfigSwitch
        :model-value="refreshOnExpired"
        label="失效会话自动尝试恢复"
        description="账号登录态失效且扩展在线时，自动请求浏览器无感知刷新恢复"
        @update:model-value="onRefreshOnExpiredChange"
      />

      <div class="p-4 bg-gray-50/60 border border-gray-200/70 rounded-2xl">
        <ConfigInput
          :model-value="intervalMinutes"
          type="number"
          label="服务端轮换间隔 (分钟)"
          description="1 ~ 240 分钟"
          placeholder="7"
          @update:model-value="onIntervalChange"
        />
      </div>

      <div class="p-4 bg-gray-50/60 border border-gray-200/70 rounded-2xl">
        <ConfigInput
          :model-value="extensionIntervalMinutes"
          type="number"
          label="扩展同步间隔 (分钟)"
          description="1 ~ 240 分钟"
          placeholder="5"
          @update:model-value="onExtIntervalChange"
        />
      </div>
    </div>
  </div>
</template>
