<script setup lang="ts">
import { rewardModels } from '@/utils/distributionModels.ts'
import { computed, onMounted, onUnmounted, reactive, ref } from 'vue'
import { distributionApi } from '@/api/distribution.ts'
import type {
  AvailableModelsCatalog,
  CreateGroupPayload,
  CreateTokenPayload,
  IdentityGroup,
  TokenGrant,
  TokenSource,
  UnifiedToken,
  UpdateTokenPayload,
} from '@/types/distribution.ts'
import {
  beijingDatetimeLocalToIso,
  formatBeijingTime,
  unixToBeijingDatetimeLocal,
} from '@/utils/beijingTime.ts'
import { useToastStore } from '@/stores/toast.ts'
import { useConfirm } from '@/composables/useConfirm.ts'
import { useClipboard } from '@/composables/useClipboard.ts'
import { usePolling } from '@/composables/usePolling.ts'
import Button from '@/components/ui/Button.vue'
import Badge from '@/components/ui/Badge.vue'
import Modal from '@/components/ui/Modal.vue'
import ModelSelectorField from '@/components/distribution/ModelSelectorField.vue'
import ModelQuotaBucketsField from '@/components/distribution/ModelQuotaBucketsField.vue'
import DistributionAnalyticsTab from '@/components/distribution/DistributionAnalyticsTab.vue'
import {
  Activity,
  Check,
  Copy,
  Edit3,
  Eye,
  EyeOff,
  Gift,
  KeyRound,
  Plus,
  RefreshCw,
  RotateCcw,
  Search,
  Shield,
  Sparkles,
  Trash2,
} from 'lucide-vue-next'

type ActiveTab = 'tokens' | 'groups' | 'analytics'

const toast = useToastStore()
const { confirm } = useConfirm()
const { copy, copied } = useClipboard()

const activeTab = ref<ActiveTab>('tokens')
const tokens = ref<UnifiedToken[]>([])
const groups = ref<IdentityGroup[]>([])
const catalog = ref<AvailableModelsCatalog | null>(null)
const loading = ref(false)
const catalogLoading = ref(false)
const syncingGe = ref(false)

const analyticsTabRef = ref<InstanceType<typeof DistributionAnalyticsTab> | null>(null)

// Token filters & visibility
const searchQuery = ref('')
const sourceFilter = ref<'all' | TokenSource>('all')
const revealedKeys = ref<Set<string>>(new Set())
const busyKey = ref<string | null>(null)

// Token Create / Edit Modal
const tokenModalOpen = ref(false)
const editingToken = ref<UnifiedToken | null>(null)
const savingToken = ref(false)
const busyGrantId = ref<string | null>(null)
const tokenForm = reactive({
  name: '',
  customKey: '',
  groupId: 'default',
  overrideModels: false,
  allowedModels: ['*'] as string[],
  unlimitedQuota: false,
  quotaRequests: 0,
  modelQuotas: {} as Record<string, number>,
  rpmLimit: 0,
  maxConcurrency: 0,
  enabled: true,
  expiryMode: 'never' as 'never' | 'ttl' | 'datetime',
  ttlHours: 24,
  expiresAtLocal: '',
  persistToConfig: false,
  resetUsage: false,
})

// Group Create / Edit Modal
const groupModalOpen = ref(false)
const editingGroup = ref<IdentityGroup | null>(null)
const savingGroup = ref(false)
const busyGroupId = ref<string | null>(null)
const groupForm = reactive({
  id: '',
  name: '',
  description: '',
  discordRoleIdsText: '',
  allowedModels: ['*'] as string[],
  rpmLimit: 0,
  maxConcurrency: 0,
  dailyRequestLimit: 0,
  enabled: true,
})

async function fetchCoreData() {
  loading.value = true
  try {
    const [tokenList, groupList] = await Promise.all([
      distributionApi.listTokens(),
      distributionApi.listGroups(),
    ])
    tokens.value = tokenList
    groups.value = groupList
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '加载分发与权限数据失败')
  } finally {
    loading.value = false
  }
}

async function ensureCatalogLoaded() {
  if (catalog.value || catalogLoading.value) return
  catalogLoading.value = true
  try {
    catalog.value = await distributionApi.getAvailableModels()
  } catch {
    // 忽略目录拉取异常
  } finally {
    catalogLoading.value = false
  }
}

usePolling(() => {
  if (activeTab.value !== 'analytics') {
    return fetchCoreData()
  }
}, 12000)

function onGlobalRefresh() {
  if (activeTab.value === 'analytics') {
    void analyticsTabRef.value?.reload()
  } else {
    void fetchCoreData()
  }
}

onMounted(() => {
  window.addEventListener('asp:global-refresh', onGlobalRefresh)
})

onUnmounted(() => {
  window.removeEventListener('asp:global-refresh', onGlobalRefresh)
})

const groupMap = computed(() => {
  const map = new Map<string, IdentityGroup>()
  for (const g of groups.value) {
    map.set(g.id, g)
  }
  return map
})

const sourceFilterOptions = computed(() => {
  const base: Array<{ key: 'all' | TokenSource; label: string }> = [
    { key: 'all', label: '全部' },
    { key: 'user', label: '玩家专属' },
    { key: 'config', label: '常驻配置' },
    { key: 'admin', label: '管理签发' },
  ]
  if (tokens.value.some((t) => t.source === 'lottery')) {
    base.push({ key: 'lottery', label: '历史抽奖' })
  }
  return base
})

const filteredTokens = computed(() => {
  const q = searchQuery.value.trim().toLowerCase()
  return tokens.value.filter((t) => {
    if (sourceFilter.value !== 'all' && t.source !== sourceFilter.value) {
      return false
    }
    if (!q) return true
    const groupName = groupMap.value.get(t.group_id)?.name || ''
    return (
      t.name.toLowerCase().includes(q) ||
      t.masked_key.toLowerCase().includes(q) ||
      t.group_id.toLowerCase().includes(q) ||
      groupName.toLowerCase().includes(q) ||
      (t.pool_title && t.pool_title.toLowerCase().includes(q)) ||
      (t.discord_id && t.discord_id.toLowerCase().includes(q)) ||
      (t.discord_username && t.discord_username.toLowerCase().includes(q)) ||
      (t.discord_display_name && t.discord_display_name.toLowerCase().includes(q)) ||
      (t.active_grants && t.active_grants.some((g) => g.title.toLowerCase().includes(q)))
    )
  })
})

function sourceBadgeMeta(source: TokenSource): {
  label: string
  variant: 'blue' | 'green' | 'amber' | 'purple' | 'gray'
} {
  switch (source) {
    case 'user':
      return { label: '玩家专属', variant: 'purple' }
    case 'config':
      return { label: '常驻配置', variant: 'blue' }
    case 'admin':
      return { label: '管理签发', variant: 'green' }
    case 'lottery':
      return { label: '抽奖发放', variant: 'amber' }
    default:
      return { label: source, variant: 'gray' }
  }
}

function formatGrantQuotaSummary(g: TokenGrant): string {
  const parts: string[] = []
  if (g.quota_requests > 0) {
    parts.push(`${g.used_requests}/${g.quota_requests}次`)
  }
  const buckets = Object.entries(g.model_quotas || {})
  for (const [pat, lim] of buckets) {
    const used = g.used_model_quotas?.[pat] || 0
    parts.push(`${pat} ${used}/${lim}`)
  }
  return parts.length > 0 ? parts.join(' · ') : `限时畅玩 (已用${g.used_requests}次)`
}

function toggleKeyReveal(key: string) {
  const next = new Set(revealedKeys.value)
  if (next.has(key)) next.delete(key)
  else next.add(key)
  revealedKeys.value = next
}

function summarizeAllowedModels(models: string[] | null, groupId: string): {
  isAll: boolean
  inherited: boolean
  pgCount: number
  geCount: number
  list: string[]
} {
  const effective =
    models && models.length > 0
      ? models
      : groupMap.value.get(groupId)?.allowed_models || ['*']
  const inherited = !models || models.length === 0
  const isAll = effective.includes('*')
  const geCount = isAll ? 0 : effective.filter((m) => m.toLowerCase().startsWith('ge/')).length
  const pgCount = isAll ? 0 : effective.length - geCount
  return { isAll, inherited, pgCount, geCount, list: effective }
}

async function handleSyncGe() {
  syncingGe.value = true
  try {
    const res = await distributionApi.syncGeKeys()
    if (!res.ok) {
      toast.error(`GE 密钥同步失败：${res.reason || '配置文件读写异常'}`)
    } else if (res.skipped) {
      toast.warning(`未执行 GE 密钥同步：${res.reason || '同机 GE 未启用或未找到配置文件'}`)
    } else {
      toast.success(`已成功同步 ${res.synced} 把授权密钥至同机 GE (:8800)`)
    }
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '同步密钥至 GE 失败')
  } finally {
    syncingGe.value = false
  }
}

// ─── Token Modal Handlers ───

function openCreateTokenModal() {
  editingToken.value = null
  tokenForm.name = ''
  tokenForm.customKey = ''
  tokenForm.groupId = 'default'
  tokenForm.overrideModels = false
  tokenForm.allowedModels = ['*']
  tokenForm.unlimitedQuota = true
  tokenForm.quotaRequests = 0
  tokenForm.modelQuotas = {}
  tokenForm.rpmLimit = 0
  tokenForm.maxConcurrency = 0
  tokenForm.enabled = true
  tokenForm.expiryMode = 'never'
  tokenForm.ttlHours = 24
  tokenForm.expiresAtLocal = ''
  tokenForm.persistToConfig = false
  tokenForm.resetUsage = false
  tokenModalOpen.value = true
  void ensureCatalogLoaded()
}

function openEditTokenModal(tok: UnifiedToken) {
  editingToken.value = tok
  tokenForm.name = tok.name
  tokenForm.customKey = ''
  tokenForm.groupId = tok.group_id || 'default'
  if (tok.allowed_models && tok.allowed_models.length > 0) {
    tokenForm.overrideModels = true
    tokenForm.allowedModels = [...tok.allowed_models]
  } else {
    tokenForm.overrideModels = false
    tokenForm.allowedModels = ['*']
  }
  tokenForm.unlimitedQuota = Boolean(tok.unlimited_quota)
  tokenForm.quotaRequests = tok.quota_requests || 0
  tokenForm.modelQuotas = { ...(tok.model_quotas || {}) }
  tokenForm.rpmLimit = tok.rpm_limit || 0
  tokenForm.maxConcurrency = tok.max_concurrency || 0
  tokenForm.enabled = tok.enabled
  if (tok.expires_at) {
    tokenForm.expiryMode = 'datetime'
    tokenForm.expiresAtLocal = unixToBeijingDatetimeLocal(tok.expires_at)
  } else {
    tokenForm.expiryMode = 'never'
    tokenForm.expiresAtLocal = ''
  }
  tokenForm.ttlHours = 24
  tokenForm.persistToConfig = tok.storage === 'config_yaml'
  tokenForm.resetUsage = false
  tokenModalOpen.value = true
  void ensureCatalogLoaded()
}

function onUnlimitedQuotaChange() {
  if (tokenForm.unlimitedQuota) {
    tokenForm.quotaRequests = 0
  }
}

function onQuotaRequestsInput() {
  if (Number(tokenForm.quotaRequests) > 0 && tokenForm.unlimitedQuota) {
    tokenForm.unlimitedQuota = false
  }
}

async function handleSaveToken() {
  const cleanName = tokenForm.name.trim() || 'API Key'
  if (tokenForm.overrideModels && !rewardModels(tokenForm.allowedModels, tokenForm.modelQuotas).length) {
    toast.error('自定义模型权限至少需要勾选或添加 1 项规则')
    return
  }

  const allowedModelsValue = tokenForm.overrideModels ? rewardModels(tokenForm.allowedModels, tokenForm.modelQuotas) : null

  savingToken.value = true
  try {
    if (editingToken.value) {
      const payload: UpdateTokenPayload = {
        name: cleanName,
        group_id: tokenForm.groupId,
        allowed_models: allowedModelsValue,
        unlimited_quota: tokenForm.unlimitedQuota,
        quota_requests: tokenForm.unlimitedQuota
          ? 0
          : Math.max(0, Math.floor(Number(tokenForm.quotaRequests) || 0)),
        model_quotas: tokenForm.modelQuotas,
        rpm_limit: Math.max(0, Math.floor(Number(tokenForm.rpmLimit) || 0)),
        max_concurrency: Math.max(0, Math.floor(Number(tokenForm.maxConcurrency) || 0)),
        enabled: tokenForm.enabled,
        reset_usage: tokenForm.resetUsage,
      }
      if (editingToken.value.storage === 'sqlite') {
        if (tokenForm.expiryMode === 'never') {
          payload.expires_at = null
        } else if (tokenForm.expiryMode === 'datetime') {
          const iso = beijingDatetimeLocalToIso(tokenForm.expiresAtLocal)
          if (!iso) {
            toast.error('请选择有效的过期时间')
            savingToken.value = false
            return
          }
          payload.expires_at = iso
        } else if (tokenForm.expiryMode === 'ttl') {
          if (!Number.isFinite(tokenForm.ttlHours) || tokenForm.ttlHours <= 0) {
            toast.error('有效时长必须大于 0 小时')
            savingToken.value = false
            return
          }
          payload.expires_at = Date.now() / 1000 + Number(tokenForm.ttlHours) * 3600
        }
      }
      await distributionApi.updateToken(editingToken.value.key, payload)
      toast.success(`已更新密钥「${cleanName}」的权限与额度`)
    } else {
      const createPayload: CreateTokenPayload = {
        name: cleanName,
        key: tokenForm.customKey.trim() || null,
        group_id: tokenForm.groupId,
        allowed_models: allowedModelsValue,
        unlimited_quota: tokenForm.unlimitedQuota,
        quota_requests: tokenForm.unlimitedQuota
          ? 0
          : Math.max(0, Math.floor(Number(tokenForm.quotaRequests) || 0)),
        model_quotas: tokenForm.modelQuotas,
        rpm_limit: Math.max(0, Math.floor(Number(tokenForm.rpmLimit) || 0)),
        max_concurrency: Math.max(0, Math.floor(Number(tokenForm.maxConcurrency) || 0)),
        enabled: tokenForm.enabled,
        persist_to_config: tokenForm.persistToConfig,
      }
      if (!tokenForm.persistToConfig) {
        if (tokenForm.expiryMode === 'ttl') {
          if (!Number.isFinite(tokenForm.ttlHours) || tokenForm.ttlHours <= 0) {
            toast.error('有效时长必须大于 0 小时')
            savingToken.value = false
            return
          }
          createPayload.ttl_hours = Number(tokenForm.ttlHours)
        } else if (tokenForm.expiryMode === 'datetime') {
          const iso = beijingDatetimeLocalToIso(tokenForm.expiresAtLocal)
          if (!iso) {
            toast.error('请选择有效的过期时间')
            savingToken.value = false
            return
          }
          createPayload.expires_at = iso
        }
      }
      const created = await distributionApi.createToken(createPayload)
      toast.success(`已签发密钥「${created.name}」`)
    }
    tokenModalOpen.value = false
    await fetchCoreData()
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '保存密钥失败')
  } finally {
    savingToken.value = false
  }
}

async function handleToggleTokenEnabled(tok: UnifiedToken) {
  busyKey.value = tok.key
  try {
    await distributionApi.updateToken(tok.key, { enabled: !tok.enabled })
    toast.success(`已${!tok.enabled ? '启用' : '停用'}密钥「${tok.name}」`)
    await fetchCoreData()
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '切换启用状态失败')
  } finally {
    busyKey.value = null
  }
}

async function handleRotateToken(tok: UnifiedToken) {
  if (tok.storage !== 'sqlite') return
  const ok = await confirm({
    title: '重置专属密钥串',
    message: `确定为「${tok.name}」(${tok.masked_key}) 重新生成新 sk-kasu-* 密钥吗？旧密钥将立即失效，原 Discord 绑定、常驻额度与名下所有活动奖励包均完整保留。`,
    confirmText: '确认重置密钥',
    variant: 'primary',
  })
  if (!ok) return

  busyKey.value = tok.key
  try {
    const rotated = await distributionApi.rotateToken(tok.key)
    toast.success(`已为「${rotated.name}」生成新密钥：${rotated.masked_key}`)
    await fetchCoreData()
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '重置密钥失败')
  } finally {
    busyKey.value = null
  }
}

async function handleDeleteGrant(grant: TokenGrant) {
  const ok = await confirm({
    title: '移除活动奖励包',
    message: `确定移除活动奖励「${grant.title || grant.id}」吗？移除后该笔奖励剩余额度与临时模型权限将立即回收（玩家专属固定密钥本身不受影响）。`,
    confirmText: '确认移除',
    variant: 'danger',
  })
  if (!ok) return

  busyGrantId.value = grant.id
  try {
    await distributionApi.deleteGrant(grant.id)
    toast.success(`已移除活动奖励「${grant.title || grant.id}」`)
    await fetchCoreData()
    if (editingToken.value) {
      editingToken.value =
        tokens.value.find((t) => t.key === editingToken.value?.key) || editingToken.value
    }
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '移除活动奖励失败')
  } finally {
    busyGrantId.value = null
  }
}

async function handleDeleteToken(tok: UnifiedToken) {
  const ok = await confirm({
    title: tok.storage === 'config_yaml' ? '删除常驻配置密钥' : '吊销并删除密钥',
    message:
      tok.storage === 'config_yaml'
        ? `确定从 config.yaml 中移除常驻密钥「${tok.name}」(${tok.masked_key}) 吗？`
        : `确定立即吊销并删除密钥「${tok.name}」(${tok.masked_key}) 吗？`,
    confirmText: '确认删除',
    variant: 'danger',
  })
  if (!ok) return

  busyKey.value = tok.key
  try {
    await distributionApi.deleteToken(tok.key)
    toast.success(`已删除密钥「${tok.name}」`)
    await fetchCoreData()
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '删除密钥失败')
  } finally {
    busyKey.value = null
  }
}

// ─── Identity Group Modal Handlers ───

function openCreateGroupModal() {
  editingGroup.value = null
  groupForm.id = ''
  groupForm.name = ''
  groupForm.description = ''
  groupForm.discordRoleIdsText = ''
  groupForm.allowedModels = ['*']
  groupForm.rpmLimit = 0
  groupForm.maxConcurrency = 0
  groupForm.dailyRequestLimit = 0
  groupForm.enabled = true
  groupModalOpen.value = true
  void ensureCatalogLoaded()
}

function openEditGroupModal(grp: IdentityGroup) {
  editingGroup.value = grp
  groupForm.id = grp.id
  groupForm.name = grp.name
  groupForm.description = grp.description || ''
  groupForm.discordRoleIdsText = (grp.discord_role_ids || []).join(', ')
  groupForm.allowedModels = grp.allowed_models?.length ? [...grp.allowed_models] : ['*']
  groupForm.rpmLimit = grp.rpm_limit || 0
  groupForm.maxConcurrency = grp.max_concurrency || 0
  groupForm.dailyRequestLimit = grp.daily_request_limit || 0
  groupForm.enabled = grp.enabled
  groupModalOpen.value = true
  void ensureCatalogLoaded()
}

async function handleSaveGroup() {
  const cleanName = groupForm.name.trim()
  if (!cleanName) {
    toast.error('请填写身份组名称')
    return
  }
  if (!groupForm.allowedModels.length) {
    toast.error('请至少配置 1 项允许模型规则')
    return
  }

  const roles = groupForm.discordRoleIdsText
    .split(',')
    .map((r) => r.trim())
    .filter(Boolean)

  savingGroup.value = true
  try {
    if (editingGroup.value) {
      await distributionApi.updateGroup(editingGroup.value.id, {
        name: cleanName,
        description: groupForm.description.trim(),
        discord_role_ids: roles,
        allowed_models: groupForm.allowedModels,
        rpm_limit: Math.max(0, Math.floor(Number(groupForm.rpmLimit) || 0)),
        max_concurrency: Math.max(0, Math.floor(Number(groupForm.maxConcurrency) || 0)),
        daily_request_limit: Math.max(0, Math.floor(Number(groupForm.dailyRequestLimit) || 0)),
        enabled: editingGroup.value.id === 'default' ? true : groupForm.enabled,
      })
      toast.success(`身份组「${cleanName}」已更新`)
    } else {
      const createPayload: CreateGroupPayload = {
        id: groupForm.id.trim() || null,
        name: cleanName,
        description: groupForm.description.trim(),
        discord_role_ids: roles,
        allowed_models: groupForm.allowedModels,
        rpm_limit: Math.max(0, Math.floor(Number(groupForm.rpmLimit) || 0)),
        max_concurrency: Math.max(0, Math.floor(Number(groupForm.maxConcurrency) || 0)),
        daily_request_limit: Math.max(0, Math.floor(Number(groupForm.dailyRequestLimit) || 0)),
        enabled: groupForm.enabled,
      }
      await distributionApi.createGroup(createPayload)
      toast.success(`已创建身份组「${cleanName}」`)
    }
    groupModalOpen.value = false
    await fetchCoreData()
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '保存身份组失败')
  } finally {
    savingGroup.value = false
  }
}

async function handleDeleteGroup(grp: IdentityGroup) {
  if (grp.id === 'default') return
  const ok = await confirm({
    title: '删除身份组',
    message: `确定删除身份组「${grp.name}」(${grp.id}) 吗？原归属该组的托管密钥将自动回退至 default 默认分组。`,
    confirmText: '确认删除',
    variant: 'danger',
  })
  if (!ok) return

  busyGroupId.value = grp.id
  try {
    await distributionApi.deleteGroup(grp.id)
    toast.success(`已删除身份组「${grp.name}」`)
    await fetchCoreData()
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '删除身份组失败')
  } finally {
    busyGroupId.value = null
  }
}
</script>

<template>
  <div class="space-y-6">
    <!-- Top Header & Tabs -->
    <div class="flex flex-col md:flex-row md:items-center justify-between gap-4">
      <div>
        <h2 class="text-xl font-bold text-gray-900 tracking-tight">
          分发与权限控制
        </h2>
        <p class="text-xs text-gray-500 mt-1">
          统一管控常驻密钥、抽奖/管理签发令牌、模型白名单、无故障计费分桶与双通道排障。
        </p>
      </div>

      <!-- 3 Clean Tabs -->
      <div
        role="tablist"
        aria-label="分发与权限视图切换"
        class="inline-flex p-1 bg-white border border-gray-200/80 rounded-2xl shadow-2xs self-start"
      >
        <button
          type="button"
          role="tab"
          :aria-selected="activeTab === 'tokens'"
          class="inline-flex items-center gap-1.5 px-4 py-2 rounded-xl text-xs font-semibold transition-all cursor-pointer"
          :class="
            activeTab === 'tokens'
              ? 'bg-brand-50 text-brand-700 ring-1 ring-brand-200/80'
              : 'text-gray-600 hover:text-gray-900 hover:bg-gray-50'
          "
          @click="activeTab = 'tokens'"
        >
          <KeyRound class="w-3.5 h-3.5" />
          <span>密钥与模型额度</span>
          <span class="px-1.5 py-0.2 rounded-full bg-gray-100 text-gray-600 text-[10px] font-mono">
            {{ tokens.length }}
          </span>
        </button>

        <button
          type="button"
          role="tab"
          :aria-selected="activeTab === 'groups'"
          class="inline-flex items-center gap-1.5 px-4 py-2 rounded-xl text-xs font-semibold transition-all cursor-pointer"
          :class="
            activeTab === 'groups'
              ? 'bg-brand-50 text-brand-700 ring-1 ring-brand-200/80'
              : 'text-gray-600 hover:text-gray-900 hover:bg-gray-50'
          "
          @click="activeTab = 'groups'"
        >
          <Shield class="w-3.5 h-3.5" />
          <span>身份组策略</span>
          <span class="px-1.5 py-0.2 rounded-full bg-gray-100 text-gray-600 text-[10px] font-mono">
            {{ groups.length }}
          </span>
        </button>

        <button
          type="button"
          role="tab"
          :aria-selected="activeTab === 'analytics'"
          class="inline-flex items-center gap-1.5 px-4 py-2 rounded-xl text-xs font-semibold transition-all cursor-pointer"
          :class="
            activeTab === 'analytics'
              ? 'bg-brand-50 text-brand-700 ring-1 ring-brand-200/80'
              : 'text-gray-600 hover:text-gray-900 hover:bg-gray-50'
          "
          @click="activeTab = 'analytics'"
        >
          <Activity class="w-3.5 h-3.5" />
          <span>统计与排障</span>
        </button>
      </div>
    </div>

    <!-- ================= TAB 1: TOKENS ================= -->
    <div
      v-if="activeTab === 'tokens'"
      class="space-y-4"
    >
      <!-- Toolbar -->
      <div class="bg-white border border-gray-200/80 rounded-2xl p-4 shadow-xs flex flex-col lg:flex-row lg:items-center justify-between gap-3">
        <div class="flex flex-wrap items-center gap-2.5 flex-1">
          <search class="relative flex-1 min-w-[200px] max-w-sm">
            <Search class="w-4 h-4 text-gray-400 absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none" />
            <input
              v-model="searchQuery"
              type="search"
              autocorrect="off"
              autocapitalize="none"
              spellcheck="false"
              placeholder="搜索玩家昵称、Discord 用户名/UID、掩码、分组或奖励包…"
              class="w-full pl-9 pr-3 py-1.5 text-xs bg-gray-50 border border-gray-200 rounded-xl focus:bg-white focus:outline-none focus:ring-2 focus:ring-brand-500/30 focus:border-brand-500"
            >
          </search>

          <div class="inline-flex p-0.5 bg-gray-100 rounded-xl border border-gray-200/60 text-xs">
            <button
              v-for="opt in sourceFilterOptions"
              :key="opt.key"
              type="button"
              class="px-2.5 py-1 rounded-lg font-medium transition-colors cursor-pointer"
              :class="
                sourceFilter === opt.key
                  ? 'bg-white text-gray-900 shadow-2xs font-semibold'
                  : 'text-gray-500 hover:text-gray-800'
              "
              @click="sourceFilter = opt.key as 'all' | TokenSource"
            >
              {{ opt.label }}
            </button>
          </div>
        </div>

        <div class="flex items-center gap-2 flex-wrap">
          <Button
            variant="outline"
            size="sm"
            :loading="syncingGe"
            title="将当前拥有 GE 模型权限的有效密钥热同步至同机 GE (:8800)"
            @click="handleSyncGe"
          >
            <RefreshCw class="w-3.5 h-3.5 text-blue-600" />
            <span>同步密钥至 GE (:8800)</span>
          </Button>

          <Button
            variant="primary"
            size="sm"
            @click="openCreateTokenModal"
          >
            <Plus class="w-3.5 h-3.5" />
            <span>签发新密钥</span>
          </Button>
        </div>
      </div>

      <!-- Unified Tokens Table -->
      <div class="bg-white border border-gray-200/80 rounded-2xl shadow-xs overflow-hidden">
        <div
          v-if="!loading && filteredTokens.length === 0"
          class="py-12 text-center text-xs text-gray-400"
        >
          没有匹配的 API 密钥记录
        </div>

        <div
          v-else
          class="overflow-x-auto"
        >
          <table class="w-full text-left border-collapse text-xs">
            <thead>
              <tr class="bg-gray-50/90 text-gray-500 font-semibold border-b border-gray-100">
                <th class="py-3 px-4">
                  名称 / 来源
                </th>
                <th class="py-3 px-4">
                  密钥 (Token)
                </th>
                <th class="py-3 px-4">
                  分组 & 模型范围
                </th>
                <th class="py-3 px-4">
                  额度用量 (无故障计费)
                </th>
                <th class="py-3 px-4">
                  限流 / 过期时间
                </th>
                <th class="py-3 px-4 text-center">
                  状态
                </th>
                <th class="py-3 px-4 text-right">
                  操作
                </th>
              </tr>
            </thead>
            <tbody class="divide-y divide-gray-100">
              <tr
                v-for="tok in filteredTokens"
                :key="`${tok.storage}:${tok.key}`"
                class="hover:bg-gray-50/60 transition-colors"
                :class="{ 'opacity-60': !tok.enabled || tok.is_expired }"
              >
                <!-- Name & Source -->
                <td class="py-3.5 px-4 align-top">
                  <div class="flex items-center gap-2 flex-wrap">
                    <span class="font-bold text-gray-900">{{ tok.name }}</span>
                    <Badge
                      size="sm"
                      :variant="sourceBadgeMeta(tok.source).variant"
                    >
                      {{ sourceBadgeMeta(tok.source).label }}
                    </Badge>
                  </div>
                  <div
                    v-if="tok.discord_username || tok.discord_id || tok.pool_title"
                    class="text-[11px] text-gray-400 mt-0.5 flex flex-wrap items-center gap-x-1.5"
                  >
                    <span v-if="tok.discord_username">@{{ tok.discord_username }}</span>
                    <span
                      v-if="tok.discord_id"
                      class="font-mono"
                    >UID: {{ tok.discord_id }}</span>
                    <span v-if="tok.pool_title">奖池: {{ tok.pool_title }}</span>
                  </div>
                </td>

                <!-- Masked Key + Eye + Copy -->
                <td class="py-3.5 px-4 align-top font-mono">
                  <div class="inline-flex items-center gap-1.5">
                    <span class="px-2 py-0.5 rounded bg-gray-50 border border-gray-200/70 text-gray-800">
                      {{ revealedKeys.has(tok.key) ? tok.key : tok.masked_key }}
                    </span>
                    <button
                      type="button"
                      class="p-1 text-gray-400 hover:text-gray-700 rounded hover:bg-gray-100 cursor-pointer"
                      :title="revealedKeys.has(tok.key) ? '隐藏密钥' : '查看明文'"
                      @click="toggleKeyReveal(tok.key)"
                    >
                      <EyeOff
                        v-if="revealedKeys.has(tok.key)"
                        class="w-3.5 h-3.5"
                      />
                      <Eye
                        v-else
                        class="w-3.5 h-3.5"
                      />
                    </button>
                    <button
                      type="button"
                      class="p-1 text-gray-400 hover:text-brand-600 rounded hover:bg-brand-50 cursor-pointer"
                      title="一键复制密钥"
                      @click="copy(tok.key, tok.key, `已复制密钥「${tok.name}」`)"
                    >
                      <Check
                        v-if="copied === tok.key"
                        class="w-3.5 h-3.5 text-emerald-500"
                      />
                      <Copy
                        v-else
                        class="w-3.5 h-3.5"
                      />
                    </button>
                  </div>
                </td>

                <!-- Group & Allowed Models -->
                <td class="py-3.5 px-4 align-top space-y-1.5">
                  <div class="flex items-center gap-1.5 flex-wrap">
                    <span class="px-2 py-0.5 rounded-md bg-gray-100 text-gray-700 font-medium text-[11px]">
                      分组: {{ groupMap.get(tok.group_id)?.name || tok.group_id }}
                    </span>
                  </div>
                  <div class="flex flex-wrap gap-1">
                    <template v-if="summarizeAllowedModels(tok.allowed_models, tok.group_id).isAll">
                      <span class="inline-flex items-center gap-1 px-2 py-0.5 rounded text-[11px] bg-emerald-50 text-emerald-700 border border-emerald-200/70">
                        <Sparkles class="w-3 h-3" />
                        全部模型 (*)
                        <span
                          v-if="summarizeAllowedModels(tok.allowed_models, tok.group_id).inherited"
                          class="text-emerald-500"
                        >(随组)</span>
                      </span>
                    </template>
                    <template v-else>
                      <span
                        v-if="summarizeAllowedModels(tok.allowed_models, tok.group_id).pgCount > 0"
                        class="px-2 py-0.5 rounded text-[11px] font-mono bg-emerald-50 text-emerald-700 border border-emerald-200/70"
                        :title="summarizeAllowedModels(tok.allowed_models, tok.group_id).list.join(', ')"
                      >
                        PG ×{{ summarizeAllowedModels(tok.allowed_models, tok.group_id).pgCount }}
                      </span>
                      <span
                        v-if="summarizeAllowedModels(tok.allowed_models, tok.group_id).geCount > 0"
                        class="px-2 py-0.5 rounded text-[11px] font-mono bg-blue-50 text-blue-700 border border-blue-200/70"
                        :title="summarizeAllowedModels(tok.allowed_models, tok.group_id).list.join(', ')"
                      >
                        GE ×{{ summarizeAllowedModels(tok.allowed_models, tok.group_id).geCount }}
                      </span>
                    </template>
                  </div>
                  <div
                    v-if="tok.active_grants && tok.active_grants.some((g) => !g.is_exhausted)"
                    class="flex flex-wrap gap-1 pt-0.5"
                  >
                    <span
                      v-for="g in tok.active_grants.filter((x) => !x.is_exhausted)"
                      :key="`m:${g.id}`"
                      class="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-mono bg-purple-50 text-purple-700 border border-purple-200/70"
                      :title="`活动奖励「${g.title}」开放模型: ${g.allowed_models.join(', ')}`"
                    >
                      <Gift class="w-2.5 h-2.5 shrink-0" />
                      <span>{{ g.allowed_models.includes('*') ? '全模型(*)' : g.allowed_models.slice(0, 2).join(', ') }}</span>
                    </span>
                  </div>
                </td>

                <!-- Quota Usage -->
                <td class="py-3.5 px-4 align-top min-w-[210px] space-y-1.5">
                  <div
                    v-if="tok.unlimited_quota"
                    class="text-[11px] font-mono flex items-center gap-1.5 flex-wrap"
                  >
                    <span class="px-1.5 py-0.5 rounded bg-emerald-50 text-emerald-700 border border-emerald-200/70 font-semibold">
                      常驻不限额度
                    </span>
                    <span class="text-gray-500">
                      已用 <strong class="text-gray-800">{{ tok.used_requests }}</strong> 次
                    </span>
                  </div>
                  <div v-else-if="tok.quota_requests > 0">
                    <div class="flex items-center justify-between text-[11px] font-mono mb-1">
                      <span class="text-gray-600">{{ tok.source === 'user' ? '常驻额度' : '总额度' }}</span>
                      <span
                        class="font-semibold tabular-nums"
                        :class="tok.used_requests >= tok.quota_requests ? 'text-rose-600' : 'text-gray-900'"
                      >
                        {{ tok.used_requests }} / {{ tok.quota_requests }}
                      </span>
                    </div>
                    <div class="h-1.5 bg-gray-100 rounded-full overflow-hidden">
                      <div
                        class="h-full rounded-full transition-all"
                        :class="
                          tok.used_requests >= tok.quota_requests
                            ? 'bg-rose-500'
                            : 'bg-brand-500'
                        "
                        :style="{
                          width: `${Math.min(100, (tok.used_requests / tok.quota_requests) * 100)}%`,
                        }"
                      />
                    </div>
                  </div>
                  <div
                    v-else-if="Object.keys(tok.model_quotas || {}).length > 0"
                    class="text-[11px] text-gray-600 font-mono"
                  >
                    常驻分桶配额 (已用 <strong class="text-gray-800">{{ tok.used_requests }}</strong> 次)
                  </div>
                  <div
                    v-else
                    class="text-[11px] text-gray-500 font-mono"
                  >
                    <span class="px-1.5 py-0.5 rounded bg-gray-100 text-gray-600 border border-gray-200/70">
                      常驻额度: 0 次
                    </span>
                    <span
                      v-if="tok.used_requests > 0"
                      class="ml-1 text-gray-400"
                    >(历史已用 {{ tok.used_requests }})</span>
                  </div>

                  <div
                    v-if="Object.keys(tok.model_quotas || {}).length > 0"
                    class="flex flex-wrap gap-1"
                  >
                    <span
                      v-for="(lim, pat) in tok.model_quotas"
                      :key="pat"
                      class="px-1.5 py-0.5 rounded text-[10px] font-mono border tabular-nums"
                      :class="
                        (tok.used_model_quotas?.[pat] || 0) >= lim
                          ? 'bg-rose-50 text-rose-700 border-rose-200'
                          : 'bg-amber-50 text-amber-800 border-amber-200/70'
                      "
                    >
                      {{ pat }}: {{ tok.used_model_quotas?.[pat] || 0 }}/{{ lim }}
                    </span>
                  </div>

                  <!-- Active Reward Grants -->
                  <div
                    v-if="tok.active_grants && tok.active_grants.length > 0"
                    class="space-y-1 pt-0.5"
                  >
                    <div
                      v-for="g in tok.active_grants"
                      :key="g.id"
                      class="px-2 py-1 rounded-lg border text-[10px] font-mono flex flex-wrap items-center justify-between gap-1"
                      :class="
                        g.is_exhausted
                          ? 'bg-gray-50 text-gray-400 border-gray-200/80'
                          : 'bg-amber-50/70 text-amber-900 border-amber-200/80'
                      "
                    >
                      <span class="font-semibold truncate max-w-[160px]">
                        🎁 {{ g.title || '活动奖励' }}: {{ formatGrantQuotaSummary(g) }}
                      </span>
                      <span class="shrink-0">
                        <template v-if="g.is_exhausted">已用尽</template>
                        <template v-else-if="g.expires_at">{{ formatBeijingTime(g.expires_at) }}到期</template>
                        <template v-else>永久</template>
                      </span>
                    </div>
                  </div>
                </td>

                <!-- Rate Limits & Expiry -->
                <td class="py-3.5 px-4 align-top font-mono text-[11px] text-gray-600 space-y-1">
                  <div>
                    RPM: {{ tok.rpm_limit || '不限' }} · 并发: {{ tok.max_concurrency || '不限' }}
                  </div>
                  <div>
                    <template v-if="tok.expires_at">
                      <span :class="tok.is_expired ? 'text-rose-600 font-semibold' : 'text-gray-500'">
                        {{ tok.is_expired ? '已过期: ' : '过期: ' }}{{ formatBeijingTime(tok.expires_at, { withYear: true }) }}
                      </span>
                    </template>
                    <span
                      v-else
                      class="text-gray-400"
                    >永久有效</span>
                  </div>
                </td>

                <!-- Enabled Switch -->
                <td class="py-3.5 px-4 align-top text-center">
                  <button
                    type="button"
                    role="switch"
                    :aria-checked="tok.enabled"
                    :disabled="busyKey === tok.key"
                    class="relative inline-flex h-5 w-9 shrink-0 cursor-pointer rounded-full border-2 border-transparent transition-colors duration-200 focus:outline-none disabled:opacity-50"
                    :class="tok.enabled ? 'bg-brand-500' : 'bg-gray-200'"
                    :title="tok.enabled ? '点击停用密钥' : '点击启用密钥'"
                    @click="handleToggleTokenEnabled(tok)"
                  >
                    <span
                      class="pointer-events-none inline-block h-4 w-4 transform rounded-full bg-white shadow-xs transition duration-200"
                      :class="tok.enabled ? 'translate-x-4' : 'translate-x-0'"
                    />
                  </button>
                </td>

                <!-- Actions -->
                <td class="py-3.5 px-4 align-top text-right">
                  <div class="inline-flex items-center gap-1">
                    <button
                      type="button"
                      class="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-lg text-xs font-medium text-gray-700 hover:bg-gray-100 transition-colors cursor-pointer"
                      title="编辑权限与额度"
                      @click="openEditTokenModal(tok)"
                    >
                      <Edit3 class="w-3.5 h-3.5 text-brand-600" />
                      <span>权限/额度</span>
                    </button>

                    <button
                      v-if="tok.storage === 'sqlite'"
                      type="button"
                      class="inline-flex items-center gap-1 px-2 py-1.5 rounded-lg text-xs font-medium text-gray-600 hover:text-amber-700 hover:bg-amber-50 transition-colors cursor-pointer disabled:opacity-40"
                      :disabled="busyKey === tok.key"
                      title="重置泄露密钥串（换新 sk-kasu-* 并保留常驻额度与活动奖励包）"
                      @click="handleRotateToken(tok)"
                    >
                      <RotateCcw class="w-3.5 h-3.5" />
                      <span>重置密钥</span>
                    </button>

                    <button
                      type="button"
                      class="p-1.5 rounded-lg text-gray-400 hover:text-rose-600 hover:bg-rose-50 transition-colors cursor-pointer disabled:opacity-40"
                      :disabled="busyKey === tok.key"
                      title="删除 / 吊销密钥"
                      @click="handleDeleteToken(tok)"
                    >
                      <Trash2 class="w-4 h-4" />
                    </button>
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
      </div>
    </div>

    <!-- ================= TAB 2: IDENTITY GROUPS ================= -->
    <div
      v-else-if="activeTab === 'groups'"
      class="space-y-4"
    >
      <div class="flex items-center justify-between">
        <p class="text-xs text-gray-500">
          定义分组级的模型准入白名单、每分钟限流、最大并发与全组每日请求总上限。
        </p>
        <Button
          variant="primary"
          size="sm"
          @click="openCreateGroupModal"
        >
          <Plus class="w-3.5 h-3.5" />
          <span>新建身份组</span>
        </Button>
      </div>

      <div class="grid grid-cols-1 md:grid-cols-2 gap-4">
        <div
          v-for="grp in groups"
          :key="grp.id"
          class="bg-white border border-gray-200/80 rounded-2xl p-5 shadow-xs space-y-3.5 flex flex-col justify-between"
        >
          <div class="space-y-2.5">
            <div class="flex items-start justify-between gap-3">
              <div>
                <div class="flex items-center gap-2">
                  <h3 class="text-base font-bold text-gray-900">
                    {{ grp.name }}
                  </h3>
                  <span class="px-2 py-0.5 rounded bg-gray-100 text-gray-600 font-mono text-[11px]">
                    {{ grp.id }}
                  </span>
                  <Badge
                    size="sm"
                    :variant="grp.enabled ? 'green' : 'red'"
                  >
                    {{ grp.enabled ? '启用中' : '已停用' }}
                  </Badge>
                </div>
                <p
                  v-if="grp.description"
                  class="text-xs text-gray-500 mt-1"
                >
                  {{ grp.description }}
                </p>
              </div>

              <div class="flex items-center gap-1 shrink-0">
                <Button
                  variant="secondary"
                  size="sm"
                  @click="openEditGroupModal(grp)"
                >
                  <Edit3 class="w-3.5 h-3.5" />
                  <span>编辑</span>
                </Button>
                <Button
                  v-if="grp.id !== 'default'"
                  variant="danger"
                  size="sm"
                  :disabled="busyGroupId === grp.id"
                  @click="handleDeleteGroup(grp)"
                >
                  <Trash2 class="w-3.5 h-3.5" />
                </Button>
              </div>
            </div>

            <!-- Allowed Models -->
            <div class="flex flex-wrap gap-1.5">
              <span
                v-if="grp.allowed_models.includes('*')"
                class="inline-flex items-center gap-1 px-2 py-0.5 rounded-md text-[11px] bg-emerald-50 text-emerald-700 border border-emerald-200/70"
              >
                <Sparkles class="w-3 h-3" />
                允许全部模型 (*)
              </span>
              <template v-else>
                <span
                  v-for="m in grp.allowed_models"
                  :key="m"
                  class="px-2 py-0.5 rounded-md text-[11px] font-mono border"
                  :class="
                    m.startsWith('ge/')
                      ? 'bg-blue-50 text-blue-700 border-blue-200/70'
                      : 'bg-emerald-50 text-emerald-700 border-emerald-200/70'
                  "
                >
                  {{ m }}
                </span>
              </template>
            </div>

            <!-- Limits & Discord Roles -->
            <div class="flex flex-wrap gap-2 text-[11px] font-mono text-gray-600 pt-1">
              <span class="px-2 py-0.5 rounded bg-gray-100">
                RPM: {{ grp.rpm_limit || '不限' }}
              </span>
              <span class="px-2 py-0.5 rounded bg-gray-100">
                最大并发: {{ grp.max_concurrency || '不限' }}
              </span>
              <span class="px-2 py-0.5 rounded bg-gray-100">
                组日限额: {{ grp.daily_request_limit > 0 ? `${grp.daily_request_limit}次/日` : '不限' }}
              </span>
              <span
                v-if="grp.discord_role_ids.length"
                class="px-2 py-0.5 rounded bg-purple-50 text-purple-700 border border-purple-200/70"
              >
                Discord Roles: {{ grp.discord_role_ids.join(', ') }}
              </span>
            </div>
          </div>
        </div>
      </div>
    </div>

    <!-- ================= TAB 3: ANALYTICS & FAILURE SLOTS ================= -->
    <DistributionAnalyticsTab
      v-else
      ref="analyticsTabRef"
    />

    <!-- ================= CREATE / EDIT TOKEN MODAL ================= -->
    <Modal
      v-model="tokenModalOpen"
      :title="
        editingToken
          ? `编辑权限与额度 · ${editingToken.name} (${editingToken.storage === 'config_yaml' ? 'config.yaml 常驻' : 'SQLite 托管'})`
          : '签发新 API 密钥'
      "
      max-width="2xl"
    >
      <form
        id="dist-token-form"
        class="space-y-4"
        @submit.prevent="handleSaveToken"
      >
        <div class="grid grid-cols-1 sm:grid-cols-2 gap-3.5">
          <div>
            <label
              for="tok-name"
              class="block text-xs font-semibold text-gray-700 mb-1"
            >
              备注名称 (作为统计与排障中的调用方 Caller) <span class="text-rose-500">*</span>
            </label>
            <input
              id="tok-name"
              v-model="tokenForm.name"
              type="text"
              required
              placeholder="例如：酒馆主力号 / 公益站测试卡"
              class="w-full px-3.5 py-2 text-sm bg-white border border-gray-200 rounded-xl focus:outline-none focus:ring-2 focus:ring-brand-500/30 focus:border-brand-500"
            >
          </div>

          <div>
            <label
              for="tok-group"
              class="block text-xs font-semibold text-gray-700 mb-1"
            >
              所属身份组
            </label>
            <select
              id="tok-group"
              v-model="tokenForm.groupId"
              class="w-full px-3.5 py-2 text-sm bg-white border border-gray-200 rounded-xl focus:outline-none focus:ring-2 focus:ring-brand-500/30 focus:border-brand-500"
            >
              <option
                v-for="g in groups"
                :key="g.id"
                :value="g.id"
              >
                {{ g.name }} ({{ g.id }})
              </option>
            </select>
          </div>
        </div>

        <!-- Create-only: Custom Key & Storage Option -->
        <div
          v-if="!editingToken"
          class="grid grid-cols-1 sm:grid-cols-2 gap-3.5 p-3.5 rounded-xl bg-gray-50 border border-gray-200/80"
        >
          <div>
            <label
              for="tok-custom-key"
              class="block text-xs font-semibold text-gray-700 mb-1"
            >
              自定义密钥值 (留空自动生成 sk-kasu-*)
            </label>
            <input
              id="tok-custom-key"
              v-model="tokenForm.customKey"
              type="text"
              autocorrect="off"
              autocapitalize="none"
              spellcheck="false"
              placeholder="留空自动随机生成高熵密钥"
              class="w-full px-3 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl focus:outline-none focus:ring-2 focus:ring-brand-500/30 focus:border-brand-500"
            >
          </div>

          <div class="flex items-center pt-4">
            <label class="inline-flex items-center gap-2 text-xs text-gray-700 cursor-pointer select-none">
              <input
                v-model="tokenForm.persistToConfig"
                type="checkbox"
                class="rounded accent-emerald-600"
              >
              <span class="font-medium">写入 <code>config.yaml</code> 作为永久常驻密钥</span>
            </label>
          </div>
        </div>

        <!-- Model Whitelist Policy -->
        <div class="space-y-2 p-3.5 rounded-xl bg-gray-50/70 border border-gray-200/80">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <span class="text-xs font-bold text-gray-800">模型访问权限白名单</span>
            <label class="inline-flex items-center gap-2 text-xs text-gray-700 cursor-pointer select-none">
              <input
                v-model="tokenForm.overrideModels"
                type="checkbox"
                class="rounded accent-emerald-600"
              >
              <span class="font-medium">为该密钥单独指定开放模型（不勾选则继承身份组）</span>
            </label>
          </div>

          <div
            v-if="!tokenForm.overrideModels"
            class="text-xs text-gray-500"
          >
            当前继承身份组「{{ groupMap.get(tokenForm.groupId)?.name || tokenForm.groupId }}」的模型范围：
            <code class="text-gray-800">{{
              (groupMap.get(tokenForm.groupId)?.allowed_models || ['*']).join(', ')
            }}</code>
          </div>

          <ModelSelectorField
            v-else
            v-model="tokenForm.allowedModels"
            :catalog="catalog"
            :loading="catalogLoading"
          />
        </div>

        <!-- Quota & Rate Limits -->
        <div class="p-4 rounded-xl bg-gray-50/70 border border-gray-200/80 space-y-4">
          <div class="flex flex-wrap items-center justify-between gap-2">
            <span class="text-xs font-bold text-gray-800">常驻基础配额与限流策略（无故障计费：仅成功响应扣减）</span>
            <div class="flex flex-wrap items-center gap-3">
              <label class="inline-flex items-center gap-1.5 text-xs text-emerald-700 font-semibold cursor-pointer select-none">
                <input
                  v-model="tokenForm.unlimitedQuota"
                  type="checkbox"
                  class="rounded accent-emerald-600"
                  @change="onUnlimitedQuotaChange"
                >
                <span>设为常驻不限额度</span>
              </label>

              <label
                v-if="editingToken"
                class="inline-flex items-center gap-1.5 text-xs text-amber-700 font-medium cursor-pointer select-none"
              >
                <input
                  v-model="tokenForm.resetUsage"
                  type="checkbox"
                  class="rounded accent-amber-600"
                >
                <span>保存时清零常驻已用 ({{ editingToken.used_requests }} 次)</span>
              </label>
            </div>
          </div>

          <div class="grid grid-cols-1 sm:grid-cols-3 gap-3">
            <div>
              <label
                for="tok-quota"
                class="block text-[11px] font-semibold text-gray-600 mb-1"
              >
                {{
                  tokenForm.unlimitedQuota
                    ? '常驻总请求上限 (已开启不限额度)'
                    : '常驻总请求次数上限 (0=0次基础额度)'
                }}
              </label>
              <input
                id="tok-quota"
                v-model.number="tokenForm.quotaRequests"
                type="number"
                min="0"
                step="1"
                :disabled="tokenForm.unlimitedQuota"
                class="w-full px-3 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl focus:outline-none focus:ring-2 focus:ring-brand-500/30 focus:border-brand-500 disabled:bg-gray-100 disabled:text-gray-400"
                @input="onQuotaRequestsInput"
              >
            </div>

            <div>
              <label
                for="tok-rpm"
                class="block text-[11px] font-semibold text-gray-600 mb-1"
              >
                每分钟限流 (RPM, 0=不限)
              </label>
              <input
                id="tok-rpm"
                v-model.number="tokenForm.rpmLimit"
                type="number"
                min="0"
                step="1"
                class="w-full px-3 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl focus:outline-none focus:ring-2 focus:ring-brand-500/30 focus:border-brand-500"
              >
            </div>

            <div>
              <label
                for="tok-conc"
                class="block text-[11px] font-semibold text-gray-600 mb-1"
              >
                最大并发数 (0=不限)
              </label>
              <input
                id="tok-conc"
                v-model.number="tokenForm.maxConcurrency"
                type="number"
                min="0"
                step="1"
                class="w-full px-3 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl focus:outline-none focus:ring-2 focus:ring-brand-500/30 focus:border-brand-500"
              >
            </div>
          </div>

          <div class="space-y-1.5">
            <div class="text-[11px] font-semibold text-gray-600">
              常驻按模型分桶额度 (model_quotas)
            </div>
            <ModelQuotaBucketsField v-model="tokenForm.modelQuotas" />
          </div>
        </div>

        <!-- Active Reward Grants Management (Edit Mode) -->
        <div
          v-if="editingToken && editingToken.active_grants && editingToken.active_grants.length > 0"
          class="p-4 rounded-xl bg-amber-50/50 border border-amber-200/80 space-y-2.5"
        >
          <div class="flex items-center justify-between">
            <span class="text-xs font-bold text-amber-900">
              名下生效中的活动奖励包 ({{ editingToken.active_grants.length }})
            </span>
            <span class="text-[11px] text-amber-700">
              优先消耗最快到期的活动奖励包，不侵占常驻基础额度
            </span>
          </div>

          <div class="space-y-2">
            <div
              v-for="g in editingToken.active_grants"
              :key="g.id"
              class="flex flex-col sm:flex-row sm:items-center justify-between gap-2 p-2.5 rounded-xl bg-white border border-amber-200/70 text-xs"
            >
              <div class="space-y-0.5 min-w-0">
                <div class="flex items-center gap-2 flex-wrap">
                  <span class="font-bold text-gray-900">🎁 {{ g.title || '活动奖励' }}</span>
                  <Badge
                    size="sm"
                    :variant="g.is_exhausted ? 'gray' : 'amber'"
                  >
                    {{ g.is_exhausted ? '额度已用尽' : '生效中' }}
                  </Badge>
                  <span class="text-[11px] font-mono text-gray-500">
                    {{ g.expires_at ? `${formatBeijingTime(g.expires_at, { withYear: true })} 到期` : '永久奖励' }}
                  </span>
                </div>
                <div class="text-[11px] font-mono text-gray-600">
                  模型: {{ g.allowed_models.join(', ') }} · 配额: {{ formatGrantQuotaSummary(g) }}
                </div>
              </div>

              <Button
                variant="danger"
                size="sm"
                type="button"
                :loading="busyGrantId === g.id"
                @click="handleDeleteGrant(g)"
              >
                <Trash2 class="w-3.5 h-3.5" />
                <span>移除奖励</span>
              </Button>
            </div>
          </div>
        </div>

        <!-- Expiry (for SQLite managed tokens) -->
        <div
          v-if="(!editingToken && !tokenForm.persistToConfig) || editingToken?.storage === 'sqlite'"
          class="p-3.5 rounded-xl bg-gray-50/70 border border-gray-200/80 space-y-2.5"
        >
          <div class="text-xs font-bold text-gray-800">
            有效期设置 (UTC+8)
          </div>
          <div class="flex flex-wrap items-center gap-4 text-xs">
            <label class="inline-flex items-center gap-1.5 cursor-pointer">
              <input
                v-model="tokenForm.expiryMode"
                type="radio"
                value="never"
                class="accent-emerald-600"
              >
              <span>永不过期</span>
            </label>
            <label class="inline-flex items-center gap-1.5 cursor-pointer">
              <input
                v-model="tokenForm.expiryMode"
                type="radio"
                value="ttl"
                class="accent-emerald-600"
              >
              <span>按有效小时数续算</span>
            </label>
            <label class="inline-flex items-center gap-1.5 cursor-pointer">
              <input
                v-model="tokenForm.expiryMode"
                type="radio"
                value="datetime"
                class="accent-emerald-600"
              >
              <span>指定截止时间 (UTC+8)</span>
            </label>
          </div>

          <div
            v-if="tokenForm.expiryMode === 'ttl'"
            class="flex items-center gap-2 max-w-xs"
          >
            <input
              v-model.number="tokenForm.ttlHours"
              type="number"
              min="0.1"
              step="any"
              class="w-32 px-3 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl"
            >
            <span class="text-xs text-gray-600">小时后过期</span>
          </div>

          <div
            v-else-if="tokenForm.expiryMode === 'datetime'"
            class="max-w-xs"
          >
            <input
              v-model="tokenForm.expiresAtLocal"
              type="datetime-local"
              class="w-full px-3 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl"
            >
          </div>
        </div>
      </form>

      <template #footer>
        <Button
          variant="secondary"
          @click="tokenModalOpen = false"
        >
          取消
        </Button>
        <Button
          variant="primary"
          type="submit"
          form="dist-token-form"
          :loading="savingToken"
        >
          {{ editingToken ? '保存权限与额度' : '立即签发' }}
        </Button>
      </template>
    </Modal>

    <!-- ================= CREATE / EDIT GROUP MODAL ================= -->
    <Modal
      v-model="groupModalOpen"
      :title="editingGroup ? `编辑身份组 · ${editingGroup.name}` : '新建身份组策略'"
      max-width="2xl"
    >
      <form
        id="dist-group-form"
        class="space-y-4"
        @submit.prevent="handleSaveGroup"
      >
        <div class="grid grid-cols-1 sm:grid-cols-2 gap-3.5">
          <div>
            <label
              for="grp-id"
              class="block text-xs font-semibold text-gray-700 mb-1"
            >
              分组标识 ID {{ editingGroup ? '' : '(可选，如 verified / vip)' }}
            </label>
            <input
              id="grp-id"
              v-model="groupForm.id"
              type="text"
              :disabled="Boolean(editingGroup)"
              autocorrect="off"
              autocapitalize="none"
              spellcheck="false"
              placeholder="留空自动生成 grp_*"
              class="w-full px-3.5 py-2 text-xs font-mono bg-white border border-gray-200 rounded-xl disabled:bg-gray-100 disabled:text-gray-500"
            >
          </div>

          <div>
            <label
              for="grp-name"
              class="block text-xs font-semibold text-gray-700 mb-1"
            >
              分组名称 <span class="text-rose-500">*</span>
            </label>
            <input
              id="grp-name"
              v-model="groupForm.name"
              type="text"
              required
              placeholder="例如：社区已验证组 / 核心赞助组"
              class="w-full px-3.5 py-2 text-sm bg-white border border-gray-200 rounded-xl"
            >
          </div>
        </div>

        <div class="grid grid-cols-1 sm:grid-cols-2 gap-3.5">
          <div>
            <label
              for="grp-desc"
              class="block text-xs font-semibold text-gray-700 mb-1"
            >
              分组说明
            </label>
            <input
              id="grp-desc"
              v-model="groupForm.description"
              type="text"
              placeholder="可选备注"
              class="w-full px-3.5 py-2 text-xs bg-white border border-gray-200 rounded-xl"
            >
          </div>

          <div>
            <label
              for="grp-roles"
              class="block text-xs font-semibold text-gray-700 mb-1"
            >
              关联 Discord Role IDs (逗号分隔)
            </label>
            <input
              id="grp-roles"
              v-model="groupForm.discordRoleIdsText"
              type="text"
              autocorrect="off"
              autocapitalize="none"
              spellcheck="false"
              placeholder="可选：绑定 Discord 身份组 ID"
              class="w-full px-3.5 py-2 text-xs font-mono bg-white border border-gray-200 rounded-xl"
            >
          </div>
        </div>

        <div class="space-y-1.5">
          <div class="text-xs font-semibold text-gray-700">
            分组允许访问模型范围
          </div>
          <ModelSelectorField
            v-model="groupForm.allowedModels"
            :catalog="catalog"
            :loading="catalogLoading"
          />
        </div>

        <div class="grid grid-cols-1 sm:grid-cols-3 gap-3 p-3.5 rounded-xl bg-gray-50 border border-gray-200/80">
          <div>
            <label
              for="grp-rpm"
              class="block text-[11px] font-semibold text-gray-600 mb-1"
            >
              单钥每分钟限流 (RPM, 0=不限)
            </label>
            <input
              id="grp-rpm"
              v-model.number="groupForm.rpmLimit"
              type="number"
              min="0"
              step="1"
              class="w-full px-3 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl"
            >
          </div>

          <div>
            <label
              for="grp-conc"
              class="block text-[11px] font-semibold text-gray-600 mb-1"
            >
              单钥最大并发 (0=不限)
            </label>
            <input
              id="grp-conc"
              v-model.number="groupForm.maxConcurrency"
              type="number"
              min="0"
              step="1"
              class="w-full px-3 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl"
            >
          </div>

          <div>
            <label
              for="grp-daily"
              class="block text-[11px] font-semibold text-gray-600 mb-1"
            >
              全组每日总请求上限 (0=不限)
            </label>
            <input
              id="grp-daily"
              v-model.number="groupForm.dailyRequestLimit"
              type="number"
              min="0"
              step="1"
              class="w-full px-3 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl"
            >
          </div>
        </div>

        <div v-if="!editingGroup || editingGroup.id !== 'default'">
          <label class="inline-flex items-center gap-2 text-xs font-medium text-gray-700 cursor-pointer">
            <input
              v-model="groupForm.enabled"
              type="checkbox"
              class="rounded accent-emerald-600"
            >
            <span>启用该身份组（停用后归属该组的所有密钥均暂停放行）</span>
          </label>
        </div>
      </form>

      <template #footer>
        <Button
          variant="secondary"
          @click="groupModalOpen = false"
        >
          取消
        </Button>
        <Button
          variant="primary"
          type="submit"
          form="dist-group-form"
          :loading="savingGroup"
        >
          {{ editingGroup ? '保存策略' : '创建身份组' }}
        </Button>
      </template>
    </Modal>
  </div>
</template>
