<script setup lang="ts">
import { rewardModels } from '@/utils/distributionModels.ts'
import { computed, onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { distributionApi } from '@/api/distribution.ts'
import type {
  AvailableModelsCatalog,
  CreateGroupPayload,
  CreateTokenPayload,
  IdentityGroup,
  PlayerListFilter,
  PlayerListItem,
  TokenGrant,
  UnifiedToken,
  UpdateTokenPayload,
} from '@/types/distribution.ts'
import {
  beijingDatetimeLocalToIso,
  formatBeijingTime,
  unixToBeijingDatetimeLocal,
} from '@/utils/beijingTime.ts'
import { shortModelTag } from '@/utils/modelNames.ts'
import { usePrivacyStore } from '@/stores/privacy.ts'
import { useToastStore } from '@/stores/toast.ts'
import { useConfirm } from '@/composables/useConfirm.ts'
import { useClipboard } from '@/composables/useClipboard.ts'
import { usePolling } from '@/composables/usePolling.ts'
import Button from '@/components/ui/Button.vue'
import Badge from '@/components/ui/Badge.vue'
import FootprintIp from '@/components/players/FootprintIp.vue'
import Modal from '@/components/ui/Modal.vue'
import ModelSelectorField from '@/components/distribution/ModelSelectorField.vue'
import ModelQuotaBucketsField from '@/components/distribution/ModelQuotaBucketsField.vue'
import RelationBadges from '@/components/players/RelationBadges.vue'
import PlayerDrawer from '@/components/players/PlayerDrawer.vue'
import {
  Check,
  ChevronLeft,
  ChevronRight,
  Copy,
  Edit3,
  Eye,
  EyeOff,
  Gift,
  Plus,
  RefreshCw,
  Search,
  Shield,
  Sparkles,
  Trash2,
  Users,
  Zap,
} from 'lucide-vue-next'

type SubView = 'players' | 'groups'

const route = useRoute()
const router = useRouter()
const privacyStore = usePrivacyStore()
const toast = useToastStore()
const { confirm } = useConfirm()
const { copy, copied } = useClipboard()

const activeSubView = ref<SubView>('players')

// ─── 主视图：统一账号账本 ───
const players = ref<PlayerListItem[]>([])
const selected = ref<string[]>([])
const playersTotal = ref(0)
const playersLoading = ref(false)
const playerQuery = ref(privacyStore.screenshotMode ? '' : String(route.query.q || ''))
const playerFilter = ref<PlayerListFilter>('all')
const pageSize = 100
const currentPage = ref(1)

const drawerOpen = ref(false)
const drawerPlayerId = ref<string | null>(null)
const drawerAutoGrant = ref(false)

const filterOptions: Array<{ key: PlayerListFilter; label: string }> = [
  { key: 'all', label: '全部账号' },
  { key: 'external', label: '长期 / 手动' },
  { key: 'discord', label: 'Discord 玩家' },
  { key: 'has_quota', label: '有可用额度' },
  { key: 'exhausted', label: '额度已耗尽' },
  { key: 'recent_error', label: '近期报错' },
  { key: 'strong', label: '🔴 强关联' },
  { key: 'suspected', label: '🟠 疑似关联' },
  { key: 'pending_review', label: '待复核' },
  { key: 'shared_ip', label: '历史足迹重叠' },
  { key: 'disabled', label: '已停用' },
]

let searchTimer: ReturnType<typeof setTimeout> | undefined

function compareSelected() {
  const pair = { left: selected.value[0], right: selected.value[1] }
  void router.push({ name: 'player-compare', ...(privacyStore.screenshotMode ? { state: pair } : { query: pair }) })
}

let seq = 0
let listAbort: AbortController | null = null

async function fetchPlayers() {
  listAbort?.abort()
  const controller = new AbortController()
  listAbort = controller
  const current = ++seq
  playersLoading.value = true
  try {
    const res = await distributionApi.listPlayers(
      {
        q: playerQuery.value.trim(),
        filter: playerFilter.value,
        limit: pageSize,
        offset: (currentPage.value - 1) * pageSize,
      },
      controller.signal
    )
    if (current !== seq) return
    players.value = res.items || []
    playersTotal.value = res.total || 0
  } catch (err: unknown) {
    if (controller.signal.aborted || current !== seq) return
    toast.error(err instanceof Error ? err.message : '加载玩家账本失败')
  } finally {
    if (current === seq) {
      playersLoading.value = false
      if (listAbort === controller) listAbort = null
    }
  }
}

watch(playerQuery, () => {
  listAbort?.abort()
  seq++
  clearTimeout(searchTimer)
  searchTimer = setTimeout(() => {
    currentPage.value = 1
    void fetchPlayers()
  }, privacyStore.screenshotMode ? 0 : 250)
}, { flush: 'sync' })

function selectFilter(f: PlayerListFilter) {
  playerFilter.value = f
  currentPage.value = 1
  void fetchPlayers()
}

const totalPages = computed(() => Math.max(1, Math.ceil(playersTotal.value / pageSize)))

function openPlayerDrawer(p: PlayerListItem, openGrant = false) {
  drawerPlayerId.value = p.player_id
  drawerAutoGrant.value = openGrant
  drawerOpen.value = true
}

// ─── 身份组与账号规则 ───
const groups = ref<IdentityGroup[]>([])
const catalog = ref<AvailableModelsCatalog | null>(null)
const catalogLoading = ref(false)
const syncingGe = ref(false)
const revealedKeys = ref<Set<string>>(new Set())
const busyKey = ref<string | null>(null)
const busyGrantId = ref<string | null>(null)

watch(() => privacyStore.screenshotMode, (masked) => {
  if (masked) {
    playerQuery.value = ''
    if (route.query.q || route.query.inspect) void router.replace({ name: 'players' })
    revealedKeys.value.clear()
    tokenModalOpen.value = false
  }
})

async function fetchGroups() {
  try {
    groups.value = await distributionApi.listGroups()
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '加载身份组失败')
  }
}

async function editAccount(p: PlayerListItem) {
  if (p.source === 'user' || privacyStore.screenshotMode) return
  busyKey.value = p.player_id
  try {
    const tok = await distributionApi.getAccount(p.player_id)
    if (!privacyStore.screenshotMode) openEditTokenModal(tok)
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '加载账号失败')
  } finally {
    busyKey.value = null
  }
}

async function ensureCatalogLoaded() {
  if (catalog.value || catalogLoading.value) return
  catalogLoading.value = true
  try {
    catalog.value = await distributionApi.getAvailableModels()
  } catch {
    // ignore
  } finally {
    catalogLoading.value = false
  }
}

usePolling(
  async () => {
    if (activeSubView.value === 'players') {
      if (playersLoading.value) return
      await fetchPlayers()
    } else {
      await fetchGroups()
    }
  },
  12000,
  { key: 'players_view_poll' }
)

onUnmounted(() => {
  clearTimeout(searchTimer)
  listAbort?.abort()
})

function onGlobalRefresh() {
  void fetchPlayers()
  void fetchGroups()
}

onMounted(() => {
  void fetchGroups()
  if (route.query.inspect && typeof route.query.inspect === 'string') {
    drawerPlayerId.value = route.query.inspect
    drawerAutoGrant.value = false
    drawerOpen.value = true
  }
  if (privacyStore.screenshotMode && (route.query.q || route.query.inspect)) {
    void router.replace({ name: 'players' })
  }
  window.addEventListener('asp:global-refresh', onGlobalRefresh)
})

onUnmounted(() => {
  clearTimeout(searchTimer)
  window.removeEventListener('asp:global-refresh', onGlobalRefresh)
})

// ─── 身份组 Modal CRUD ───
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
      const payload: CreateGroupPayload = {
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
      await distributionApi.createGroup(payload)
      toast.success(`已创建身份组「${cleanName}」`)
    }
    groupModalOpen.value = false
    await fetchGroups()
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
    message: `确定删除身份组「${grp.name}」(${grp.id}) 吗？原归属成员将回退至 default 分组。`,
    confirmText: '确认删除',
    variant: 'danger',
  })
  if (!ok) return
  busyGroupId.value = grp.id
  try {
    await distributionApi.deleteGroup(grp.id)
    toast.success(`已删除身份组「${grp.name}」`)
    await fetchGroups()
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '删除身份组失败')
  } finally {
    busyGroupId.value = null
  }
}

// ─── 账号配置 ───
const tokenModalOpen = ref(false)
const editingToken = ref<UnifiedToken | null>(null)
const savingToken = ref(false)
const tokenForm = reactive({
  name: '',
  customKey: '',
  groupId: 'default',
  overrideModels: false,
  allowedModels: ['*'] as string[],
  unlimitedQuota: true,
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
  tokenForm.ttlHours = 24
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
  tokenForm.persistToConfig = tok.storage === 'config_yaml'
  tokenForm.resetUsage = false
  tokenModalOpen.value = true
  void ensureCatalogLoaded()
}

async function handleSaveToken() {
  const cleanName = tokenForm.name.trim() || 'API Key'
  if (tokenForm.overrideModels && !rewardModels(tokenForm.allowedModels, tokenForm.modelQuotas).length) {
    toast.error('自定义模型白名单至少需要勾选 1 项')
    return
  }
  if (!tokenForm.unlimitedQuota && tokenForm.quotaRequests <= 0 && !Object.values(tokenForm.modelQuotas).some(n => n > 0)) {
    toast.error('有限额度需要设置总次数或至少一个分模型配额桶')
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
      if (tokenForm.expiryMode === 'never') {
        payload.expires_at = null
      } else if (tokenForm.expiryMode === 'datetime') {
        payload.expires_at = beijingDatetimeLocalToIso(tokenForm.expiresAtLocal)
      } else {
        payload.expires_at = Date.now() / 1000 + Math.max(0.1, Number(tokenForm.ttlHours) || 24) * 3600
      }
      await distributionApi.updateAccount(editingToken.value.player_id, payload)
      toast.success(`已更新账号「${cleanName}」`)
    } else {
      const payload: CreateTokenPayload = {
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
      if (tokenForm.expiryMode === 'ttl') {
        payload.ttl_hours = Math.max(0.1, Number(tokenForm.ttlHours) || 24)
      } else if (tokenForm.expiryMode === 'datetime') {
        payload.expires_at = beijingDatetimeLocalToIso(tokenForm.expiresAtLocal)
      }
      await distributionApi.createToken(payload)
      toast.success(`已新建账号「${cleanName}」`)
    }
    tokenModalOpen.value = false
    await Promise.all([fetchGroups(), fetchPlayers()])
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '保存账号失败')
  } finally {
    savingToken.value = false
  }
}

async function handleDeleteToken(tok: UnifiedToken) {
  if (tok.source === 'user') return
  const ok = await confirm({
    title: '删除凭据',
    message: `确定吊销并删除凭据「${privacyStore.maskPlayerName(tok.name, tok.discord_id || tok.player_id)}」吗？`,
    confirmText: '确认删除',
    variant: 'danger',
  })
  if (!ok) return
  busyKey.value = tok.player_id
  try {
    await distributionApi.deleteAccount(tok.player_id)
    selected.value = selected.value.filter(id => id !== tok.player_id)
    tokenModalOpen.value = false
    toast.success('已删除账号')
    await fetchPlayers()
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '删除凭据失败')
  } finally {
    busyKey.value = null
  }
}

async function handleRevokeGrantInModal(g: TokenGrant) {
  busyGrantId.value = g.id
  try {
    await distributionApi.revokeGrant(g.id)
    toast.success('已撤回活动奖励包')
    if (editingToken.value) {
      editingToken.value = await distributionApi.getAccount(editingToken.value.player_id)
    }
    await fetchPlayers()
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '撤回失败')
  } finally {
    busyGrantId.value = null
  }
}

async function handleSyncGe() {
  syncingGe.value = true
  try {
    const res = await distributionApi.syncGeKeys()
    if (!res.ok) {
      toast.error(`GE 密钥同步失败：${res.reason || '未知错误'}`)
    } else if (res.skipped) {
      toast.warning(`跳过 GE 同步：${res.reason || '未启用'}`)
    } else {
      toast.success(`已同步 ${res.synced} 把密钥至同机 GE (:8800)`)
    }
  } catch (err: unknown) {
    toast.error(err instanceof Error ? err.message : '同步失败')
  } finally {
    syncingGe.value = false
  }
}

function toggleKeyReveal(key: string) {
  if (privacyStore.screenshotMode) return
  const next = new Set(revealedKeys.value)
  if (next.has(key)) next.delete(key)
  else next.add(key)
  revealedKeys.value = next
}
</script>

<template>
  <div class="space-y-5">
    <!-- 账号与身份组 -->
    <div class="flex flex-col lg:flex-row lg:items-center justify-between gap-4">
      <div>
        <h2 class="text-xl font-bold text-gray-900 tracking-tight">
          账号与访问权限管理
        </h2>
        <p class="text-xs text-gray-500 mt-0.5">
          点击账号查看调用记录、足迹与额度，或模拟模型准入。
        </p>
      </div>

      <div
        role="tablist"
        aria-label="玩家与凭据视图切换"
        class="inline-flex flex-wrap p-1 bg-white border border-gray-200/85 rounded-2xl shadow-2xs gap-1 self-start"
      >
        <button
          type="button"
          role="tab"
          :aria-selected="activeSubView === 'players'"
          class="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-xl text-xs font-semibold transition-all cursor-pointer"
          :class="
            activeSubView === 'players'
              ? 'bg-brand-50 text-brand-700 ring-1 ring-brand-200/80'
              : 'text-gray-600 hover:text-gray-900 hover:bg-gray-50'
          "
          @click="activeSubView = 'players'"
        >
          <Users class="w-3.5 h-3.5" />
          <span>👤 统一账号账本</span>
          <span class="px-1.5 py-0.2 rounded-full bg-gray-100 text-gray-600 text-[10px] font-mono">
            {{ playersTotal }}
          </span>
        </button>

        <button
          type="button"
          role="tab"
          :aria-selected="activeSubView === 'groups'"
          class="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-xl text-xs font-semibold transition-all cursor-pointer"
          :class="
            activeSubView === 'groups'
              ? 'bg-brand-50 text-brand-700 ring-1 ring-brand-200/80'
              : 'text-gray-600 hover:text-gray-900 hover:bg-gray-50'
          "
          @click="activeSubView = 'groups'"
        >
          <Shield class="w-3.5 h-3.5" />
          <span>🛡️ 身份组规则</span>
          <span class="px-1.5 py-0.2 rounded-full bg-gray-100 text-gray-600 text-[10px] font-mono">
            {{ groups.length }}
          </span>
        </button>
      </div>
    </div>

    <!-- ═════════════════════════════════════════════════════════════════════ -->
    <!-- 子视图 1：👤 统一账号账本（主视图）                                 -->
    <!-- ═════════════════════════════════════════════════════════════════════ -->
    <template v-if="activeSubView === 'players'">
      <!-- Search & Filter Capsules Toolbar -->
      <div class="bg-white border border-gray-200/85 rounded-2xl p-4 shadow-xs flex flex-col lg:flex-row lg:items-center justify-between gap-3">
        <div class="flex flex-wrap items-center gap-2.5 flex-1">
          <div class="relative flex-1 min-w-[240px] max-w-md">
            <Search class="w-4 h-4 text-gray-400 absolute left-3 top-1/2 -translate-y-1/2 pointer-events-none" />
            <input
              v-model="playerQuery"
              type="search"
              :disabled="privacyStore.screenshotMode"
              autocomplete="off"
              autocorrect="off"
              autocapitalize="none"
              spellcheck="false"
              placeholder="搜昵称、UID、Key、国内直连 IP、省市运营商、显卡或扩展名…"
              class="w-full pl-9 pr-3 py-1.5 text-xs bg-gray-50 border border-gray-200 rounded-xl focus:bg-white focus:outline-none focus:ring-2 focus:ring-brand-500/30 focus:border-brand-500"
            >
          </div>

          <div class="inline-flex flex-wrap p-0.5 bg-gray-100 rounded-xl border border-gray-200/70 text-xs">
            <button
              v-for="f in filterOptions"
              :key="f.key"
              type="button"
              class="px-2.5 py-1 rounded-lg font-medium transition-colors cursor-pointer"
              :class="
                playerFilter === f.key
                  ? 'bg-white text-gray-900 shadow-2xs font-semibold'
                  : 'text-gray-500 hover:text-gray-800'
              "
              @click="selectFilter(f.key)"
            >
              {{ f.label }}
            </button>
          </div>
        </div>

        <div class="flex flex-wrap items-center gap-2">
          <Button
            variant="secondary"
            size="sm"
            :disabled="selected.length !== 2"
            @click="compareSelected"
          >
            1v1 并排比对 · {{ selected.length }}/2
          </Button>
          <button
            v-if="selected.length"
            class="text-xs text-gray-500 underline"
            @click="selected = []"
          >
            清空选择
          </button>
          <Button
            variant="primary"
            size="sm"
            :disabled="privacyStore.screenshotMode"
            @click="openCreateTokenModal"
          >
            <Plus class="w-3.5 h-3.5" /> 新建账号
          </Button>
          <Button
            variant="secondary"
            size="sm"
            :loading="syncingGe"
            @click="handleSyncGe"
          >
            <RefreshCw class="w-3.5 h-3.5" /> 同步 GE 密钥
          </Button>
          <Button
            variant="secondary"
            size="sm"
            @click="router.push({ path: '/issuance', query: { tab: 'direct' } })"
          >
            <Zap class="w-3.5 h-3.5" />
            <span>批量直充 / 故障补偿</span>
          </Button>
        </div>
      </div>

      <!-- Players Table -->
      <div class="bg-white border border-gray-200/85 rounded-2xl shadow-xs overflow-hidden">
        <div
          v-if="!playersLoading && players.length === 0"
          class="py-14 text-center text-xs text-gray-400"
        >
          没有匹配的账号
        </div>

        <div
          v-else
          class="overflow-x-auto"
        >
          <table class="w-full text-left border-collapse text-xs">
            <thead>
              <tr class="bg-gray-50/85 border-b border-gray-100 text-[11px] font-semibold text-gray-500 whitespace-nowrap">
                <th class="py-3 px-4">
                  账号 / 密钥
                </th>
                <th class="py-3 px-3">
                  身份组
                </th>
                <th class="py-3 px-3">
                  模型可用额度
                </th>
                <th class="py-3 px-3 text-center">
                  在途 / 并发
                </th>
                <th class="py-3 px-3 text-right">
                  今日实扣
                </th>
                <th class="py-3 px-3 text-center">
                  24h 报错
                </th>
                <th class="py-3 px-3">
                  最后活跃
                </th>
                <th class="py-3 px-4 text-right">
                  快捷操作
                </th>
              </tr>
            </thead>
            <tbody class="divide-y divide-gray-100">
              <tr
                v-for="p in players"
                :key="p.player_id"
                class="hover:bg-brand-50/25 transition-colors cursor-pointer"
                :class="{ 'opacity-60 bg-gray-50/60': !p.enabled }"
                @click="openPlayerDrawer(p, false)"
              >
                <!-- 1. 玩家昵称 -->
                <td class="py-3 px-4">
                  <div class="flex items-center gap-2 flex-wrap">
                    <input
                      v-model="selected"
                      type="checkbox"
                      :value="p.player_id"
                      :disabled="selected.length >= 2 && !selected.includes(p.player_id)"
                      :aria-label="'选择比对 ' + privacyStore.maskPlayerName(p.display_name, p.discord_id || p.player_id)"
                      class="accent-brand-600 w-4 h-4 cursor-pointer"
                      @click.stop
                    >
                    <span class="font-bold text-gray-900">
                      {{ privacyStore.maskPlayerName(p.display_name, p.discord_id || p.player_id) }}
                    </span>
                    <Badge
                      size="sm"
                      :variant="p.source === 'config' ? 'blue' : p.source === 'admin' ? 'green' : 'purple'"
                    >
                      {{ p.source === 'config' ? '常驻' : p.source === 'admin' ? '手动' : 'Discord' }}
                    </Badge>
                    <Badge
                      v-if="!p.enabled"
                      size="sm"
                      variant="red"
                    >
                      已停用
                    </Badge>
                  </div>
                  <div class="text-[11px] font-mono text-gray-400 mt-0.5 flex flex-wrap items-center gap-x-2">
                    <span v-if="p.discord_username">
                      {{ privacyStore.maskDiscordUsername(p.discord_username) }}
                    </span>
                    <span v-if="p.discord_id && !privacyStore.screenshotMode">
                      {{ p.discord_id }}
                    </span>
                    <span
                      v-if="!privacyStore.screenshotMode"
                      class="inline-flex items-center gap-1.5"
                      @click.stop
                    >
                      <code class="text-gray-600 break-all select-all">{{ revealedKeys.has(p.token_key) ? p.token_key : '••••' + p.key_suffix }}</code>
                      <button
                        type="button"
                        :title="revealedKeys.has(p.token_key) ? '隐藏 Key' : '显示完整 Key'"
                        class="p-1 hover:text-brand-600"
                        @click="toggleKeyReveal(p.token_key)"
                      >
                        <EyeOff
                          v-if="revealedKeys.has(p.token_key)"
                          class="w-3.5 h-3.5"
                        />
                        <Eye
                          v-else
                          class="w-3.5 h-3.5"
                        />
                      </button>
                      <button
                        type="button"
                        title="复制完整 Key"
                        class="p-1 hover:text-brand-600"
                        @click="copy(p.token_key, p.player_id, '已复制完整 Key')"
                      >
                        <Check
                          v-if="copied === p.player_id"
                          class="w-3.5 h-3.5 text-emerald-600"
                        />
                        <Copy
                          v-else
                          class="w-3.5 h-3.5"
                        />
                      </button>
                    </span>
                  </div>
                  <div class="mt-1 flex flex-wrap items-center gap-1.5 text-[11px] text-gray-500">
                    <span :title="formatBeijingTime(p.last_ip_at, { withYear: true })">
                      最近 IP <FootprintIp
                        :ip="p.last_ip"
                        :country="p.last_ip_country"
                        :source="p.last_ip_source"
                      />
                    </span>
                  </div>
                  <div class="mt-1 flex flex-wrap gap-x-2 text-[11px] text-gray-500">
                    <span v-if="p.last_ua_summary && !privacyStore.screenshotMode">{{ p.last_ua_summary }}</span>
                  </div>
                  <RelationBadges
                    class="mt-1"
                    :summary="p.evidence_summary"
                  />
                </td>

                <!-- 2. 身份组 -->
                <td class="py-3 px-3 whitespace-nowrap">
                  <span class="px-2 py-0.5 rounded-md bg-gray-100 text-gray-700 font-medium text-[11px]">
                    {{ p.group_name || p.group_id }}
                  </span>
                </td>

                <!-- 3. 模型可用额度 -->
                <td class="py-3 px-3">
                  <div
                    v-if="p.available_summary && p.available_summary.length > 0"
                    class="flex flex-wrap gap-1.5"
                  >
                    <span
                      v-for="(av, index) in p.available_summary"
                      :key="index"
                      class="inline-flex items-center gap-1 px-2 py-0.5 rounded-lg text-[11px] font-mono font-semibold border"
                      :class="
                        av.model.startsWith('ge/') || av.model === 'ge/*'
                          ? 'bg-blue-50 text-blue-700 border-blue-200/80'
                          : 'bg-emerald-50 text-emerald-800 border-emerald-200/80'
                      "
                      :title="av.remaining === -1 ? '不限次数' : `${av.model}: 剩余 ${av.remaining} 次${av.expires_at ? ` (${formatBeijingTime(av.expires_at)} 到期)` : ''}`"
                    >
                      <span>{{ shortModelTag(av.model) }}</span>
                      <span class="opacity-50">·</span>
                      <strong>{{ av.remaining === -1 ? '∞' : av.remaining }}</strong>
                    </span>
                  </div>
                  <span
                    v-else
                    class="text-[11px] text-gray-400"
                  >
                    无可用额度
                  </span>
                </td>

                <!-- 4. 在途 / 并发上限 -->
                <td class="py-3 px-3 text-center font-mono tabular-nums whitespace-nowrap">
                  <span
                    class="px-2 py-0.5 rounded-md text-[11px] font-semibold"
                    :class="
                      p.inflight > 0
                        ? 'bg-emerald-50 text-emerald-700 border border-emerald-200'
                        : 'text-gray-500'
                    "
                  >
                    {{ p.inflight }} / {{ p.max_concurrency || '∞' }}
                  </span>
                </td>

                <!-- 5. 今日实扣 -->
                <td class="py-3 px-3 text-right font-mono tabular-nums whitespace-nowrap">
                  <strong class="text-gray-900">{{ p.used_today }}</strong>
                  <span class="text-[11px] text-gray-400 ml-1">/ 累 {{ p.used_total }}</span>
                </td>

                <!-- 6. 24h 报错数 -->
                <td class="py-3 px-3 text-center font-mono tabular-nums whitespace-nowrap">
                  <span
                    v-if="p.errors_24h > 0"
                    class="px-2 py-0.5 rounded-full bg-rose-50 text-rose-700 border border-rose-200 font-bold text-[11px]"
                  >
                    {{ p.errors_24h }}
                  </span>
                  <span
                    v-else
                    class="text-gray-300"
                  >0</span>
                </td>

                <!-- 7. 最后活跃 -->
                <td class="py-3 px-3 font-mono text-[11px] text-gray-500 whitespace-nowrap">
                  {{ formatBeijingTime(p.last_used_at) }}
                </td>

                <!-- 8. 快捷操作 -->
                <td
                  class="py-3 px-4 text-right whitespace-nowrap"
                  @click.stop
                >
                  <div class="inline-flex items-center gap-1.5">
                    <Button
                      v-if="p.source !== 'user'"
                      variant="ghost"
                      size="sm"
                      title="编辑账号配置"
                      :disabled="privacyStore.screenshotMode"
                      :loading="busyKey === p.player_id"
                      @click="editAccount(p)"
                    >
                      <Edit3 class="w-3.5 h-3.5" /> 编辑
                    </Button>
                    <Button
                      variant="secondary"
                      size="sm"
                      @click="openPlayerDrawer(p, true)"
                    >
                      <Gift class="w-3.5 h-3.5 text-brand-600" />
                      <span>赠额</span>
                    </Button>
                    <Button
                      variant="ghost"
                      size="sm"
                      @click="openPlayerDrawer(p, false)"
                    >
                      <span>透视 →</span>
                    </Button>
                  </div>
                </td>
              </tr>
            </tbody>
          </table>
        </div>

        <!-- Pagination Bar -->
        <div
          v-if="playersTotal > pageSize"
          class="px-5 py-3 border-t border-gray-100 bg-gray-50/50 flex items-center justify-between text-xs text-gray-500"
        >
          <span>
            共 <strong class="text-gray-800">{{ playersTotal }}</strong> 名玩家 · 第 {{ currentPage }} / {{ totalPages }} 页
          </span>
          <div class="flex items-center gap-1.5">
            <Button
              variant="secondary"
              size="sm"
              :disabled="currentPage <= 1"
              @click="currentPage--; fetchPlayers()"
            >
              <ChevronLeft class="w-3.5 h-3.5" />
              <span>上一页</span>
            </Button>
            <Button
              variant="secondary"
              size="sm"
              :disabled="currentPage >= totalPages"
              @click="currentPage++; fetchPlayers()"
            >
              <span>下一页</span>
              <ChevronRight class="w-3.5 h-3.5" />
            </Button>
          </div>
        </div>
      </div>
    </template>

    <!-- ═════════════════════════════════════════════════════════════════════ -->
    <!-- 子视图 2：🛡️ 身份组规则（完整保留原分组 CRUD）                           -->
    <!-- ═════════════════════════════════════════════════════════════════════ -->
    <template v-else-if="activeSubView === 'groups'">
      <div class="flex items-center justify-between">
        <p class="text-xs text-gray-500">
          定义分组级模型白名单、单钥 RPM、最大并发与全组每日总请求上限。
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
          class="bg-white border border-gray-200/85 rounded-2xl p-5 shadow-xs space-y-3"
        >
          <div class="flex items-start justify-between gap-3">
            <div>
              <div class="flex items-center gap-2 flex-wrap">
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
                class="px-2 py-0.5 rounded-md text-[11px] font-mono bg-emerald-50 text-emerald-700 border border-emerald-200/70"
              >
                {{ m }}
              </span>
            </template>
          </div>

          <div class="flex flex-wrap gap-2 text-[11px] font-mono text-gray-600 pt-1">
            <span class="px-2 py-0.5 rounded bg-gray-100">RPM: {{ grp.rpm_limit || '不限' }}</span>
            <span class="px-2 py-0.5 rounded bg-gray-100">最大并发: {{ grp.max_concurrency || '不限' }}</span>
            <span class="px-2 py-0.5 rounded bg-gray-100">
              组日限额: {{ grp.daily_request_limit > 0 ? `${grp.daily_request_limit}次` : '不限' }}
            </span>
          </div>
        </div>
      </div>
    </template>

    <!-- 右侧滑出：玩家透视抽屉 -->
    <PlayerDrawer
      v-model="drawerOpen"
      :player-id="drawerPlayerId"
      :auto-open-grant="drawerAutoGrant"
      @updated="fetchPlayers"
    />

    <!-- 新建/编辑身份组弹窗 -->
    <Modal
      v-model="groupModalOpen"
      :title="editingGroup ? `编辑身份组 · ${editingGroup.name}` : '新建身份组策略'"
      max-width="2xl"
    >
      <form
        id="players-group-form"
        class="space-y-4"
        @submit.prevent="handleSaveGroup"
      >
        <div class="grid grid-cols-1 sm:grid-cols-2 gap-3.5">
          <div>
            <label class="block text-xs font-semibold text-gray-700 mb-1">分组标识 ID</label>
            <input
              v-model="groupForm.id"
              type="text"
              :disabled="Boolean(editingGroup)"
              placeholder="留空自动生成 grp_*"
              class="w-full px-3.5 py-2 text-xs font-mono bg-white border border-gray-200 rounded-xl disabled:bg-gray-100"
            >
          </div>
          <div>
            <label class="block text-xs font-semibold text-gray-700 mb-1">分组名称 *</label>
            <input
              v-model="groupForm.name"
              type="text"
              required
              placeholder="例如：核心赞助组"
              class="w-full px-3.5 py-2 text-xs bg-white border border-gray-200 rounded-xl"
            >
          </div>
        </div>

        <div class="grid grid-cols-1 sm:grid-cols-2 gap-3.5">
          <div>
            <label class="block text-xs font-semibold text-gray-700 mb-1">分组说明</label>
            <input
              v-model="groupForm.description"
              type="text"
              class="w-full px-3.5 py-2 text-xs bg-white border border-gray-200 rounded-xl"
            >
          </div>
          <div>
            <label class="block text-xs font-semibold text-gray-700 mb-1">关联 Discord Role IDs (逗号分隔)</label>
            <input
              v-model="groupForm.discordRoleIdsText"
              type="text"
              class="w-full px-3.5 py-2 text-xs font-mono bg-white border border-gray-200 rounded-xl"
            >
          </div>
        </div>

        <div class="space-y-1.5">
          <div class="text-xs font-semibold text-gray-700">
            允许访问模型范围
          </div>
          <ModelSelectorField
            v-model="groupForm.allowedModels"
            :catalog="catalog"
            :loading="catalogLoading"
          />
        </div>

        <div class="grid grid-cols-1 sm:grid-cols-3 gap-3 p-3.5 rounded-xl bg-gray-50 border border-gray-200/80">
          <div>
            <label class="block text-[11px] font-semibold text-gray-600 mb-1">单钥 RPM (0=不限)</label>
            <input
              v-model.number="groupForm.rpmLimit"
              type="number"
              min="0"
              class="w-full px-3 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl"
            >
          </div>
          <div>
            <label class="block text-[11px] font-semibold text-gray-600 mb-1">单钥最大并发 (0=不限)</label>
            <input
              v-model.number="groupForm.maxConcurrency"
              type="number"
              min="0"
              class="w-full px-3 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl"
            >
          </div>
          <div>
            <label class="block text-[11px] font-semibold text-gray-600 mb-1">全组日限额 (0=不限)</label>
            <input
              v-model.number="groupForm.dailyRequestLimit"
              type="number"
              min="0"
              class="w-full px-3 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl"
            >
          </div>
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
          form="players-group-form"
          :loading="savingGroup"
        >
          保存身份组
        </Button>
      </template>
    </Modal>

    <!-- 签发/编辑外部与管理密钥弹窗 -->
    <Modal
      v-model="tokenModalOpen"
      :title="editingToken ? `编辑账号配置 · ${editingToken.name}` : '新建账号'"
      max-width="2xl"
    >
      <form
        id="players-token-form"
        class="space-y-4"
        @submit.prevent="handleSaveToken"
      >
        <div class="grid grid-cols-1 sm:grid-cols-2 gap-3.5">
          <div>
            <label class="block text-xs font-semibold text-gray-700 mb-1">备注名称 (Caller) *</label>
            <input
              v-model="tokenForm.name"
              type="text"
              required
              placeholder="例如：主理人酒馆自用卡"
              class="w-full px-3.5 py-2 text-xs bg-white border border-gray-200 rounded-xl"
            >
          </div>
          <div>
            <label class="block text-xs font-semibold text-gray-700 mb-1">所属身份组</label>
            <select
              v-model="tokenForm.groupId"
              class="w-full px-3.5 py-2 text-xs bg-white border border-gray-200 rounded-xl"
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

        <div
          v-if="!editingToken"
          class="grid grid-cols-1 sm:grid-cols-2 gap-3.5 p-3.5 rounded-xl bg-gray-50 border border-gray-200/80"
        >
          <div>
            <label class="block text-xs font-semibold text-gray-700 mb-1">自定义密钥值 (留空自动生成)</label>
            <input
              v-model="tokenForm.customKey"
              type="text"
              placeholder="sk-kasu-..."
              class="w-full px-3 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl"
            >
          </div>
          <div class="flex items-center pt-4">
            <label class="inline-flex items-center gap-2 text-xs text-gray-700 cursor-pointer">
              <input
                v-model="tokenForm.persistToConfig"
                type="checkbox"
                class="rounded accent-emerald-600"
              >
              <span>写入 <code>config.yaml</code> 作为常驻账号</span>
            </label>
          </div>
        </div>

        <div class="p-3.5 rounded-xl bg-gray-50/70 border border-gray-200/80 space-y-2.5">
          <div class="flex items-center justify-between">
            <span class="text-xs font-bold text-gray-800">模型白名单</span>
            <label class="inline-flex items-center gap-1.5 text-xs cursor-pointer">
              <input
                v-model="tokenForm.overrideModels"
                type="checkbox"
                class="rounded accent-emerald-600"
              >
              <span>单独指定模型（不勾则继承身份组）</span>
            </label>
          </div>
          <ModelSelectorField
            v-if="tokenForm.overrideModels"
            v-model="tokenForm.allowedModels"
            :catalog="catalog"
            :loading="catalogLoading"
          />
        </div>

        <div class="p-3.5 rounded-xl bg-gray-50/70 border border-gray-200/80 space-y-3">
          <div class="flex items-center justify-between">
            <span class="text-xs font-bold text-gray-800">常驻基础配额与限流</span>
            <label class="inline-flex items-center gap-1.5 text-xs font-semibold text-emerald-700 cursor-pointer">
              <input
                v-model="tokenForm.unlimitedQuota"
                type="checkbox"
                class="rounded accent-emerald-600"
              >
              <span>设为常驻不限额度</span>
            </label>
          </div>

          <div class="grid grid-cols-1 sm:grid-cols-3 gap-3">
            <div>
              <label class="block text-[11px] font-semibold text-gray-600 mb-1">常驻次数上限</label>
              <input
                v-model.number="tokenForm.quotaRequests"
                type="number"
                min="0"
                :disabled="tokenForm.unlimitedQuota"
                class="w-full px-3 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl disabled:bg-gray-100"
              >
            </div>
            <div>
              <label class="block text-[11px] font-semibold text-gray-600 mb-1">RPM (0=不限)</label>
              <input
                v-model.number="tokenForm.rpmLimit"
                type="number"
                min="0"
                class="w-full px-3 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl"
              >
            </div>
            <div>
              <label class="block text-[11px] font-semibold text-gray-600 mb-1">最大并发 (0=不限)</label>
              <input
                v-model.number="tokenForm.maxConcurrency"
                type="number"
                min="0"
                class="w-full px-3 py-1.5 text-xs font-mono bg-white border border-gray-200 rounded-xl"
              >
            </div>
          </div>

          <ModelQuotaBucketsField v-model="tokenForm.modelQuotas" />
        </div>
        <div class="space-y-3 p-3.5 border border-gray-200 rounded-xl text-xs text-gray-700">
          <div class="flex flex-wrap gap-4 items-center">
            <label class="inline-flex items-center gap-2">
              <input
                v-model="tokenForm.enabled"
                type="checkbox"
                class="accent-emerald-600"
              > 启用账号
            </label>
            <label
              v-if="editingToken"
              class="inline-flex items-center gap-2 text-amber-800"
            >
              <input
                v-model="tokenForm.resetUsage"
                type="checkbox"
                class="accent-amber-600"
              > 保存时清零基础配额已用计数
            </label>
          </div>
          <div class="flex flex-wrap items-center gap-2">
            <label for="account-validity">有效期</label>
            <select
              id="account-validity"
              v-model="tokenForm.expiryMode"
              class="border border-gray-200 rounded-lg px-2 py-1.5"
            >
              <option value="never">
                长期有效
              </option>
              <option value="ttl">
                从保存起算（小时）
              </option>
              <option value="datetime">
                指定时间（北京时间）
              </option>
            </select>
            <input
              v-if="tokenForm.expiryMode === 'ttl'"
              v-model.number="tokenForm.ttlHours"
              type="number"
              required
              min="0.1"
              step="any"
              class="w-24 border border-gray-200 rounded-lg px-2 py-1.5"
            >
            <input
              v-if="tokenForm.expiryMode === 'datetime'"
              v-model="tokenForm.expiresAtLocal"
              type="datetime-local"
              required
              class="border border-gray-200 rounded-lg px-2 py-1.5"
            >
          </div>
        </div>

        <div
          v-if="editingToken?.active_grants?.length"
          class="p-3.5 rounded-xl bg-amber-50/50 border border-amber-200/80 space-y-2"
        >
          <div class="text-xs font-bold text-amber-900">
            关联活动奖励包 ({{ editingToken.active_grants.length }})
          </div>
          <div
            v-for="g in editingToken.active_grants"
            :key="g.id"
            class="flex items-center justify-between p-2 rounded-lg bg-white border border-amber-200/70 text-xs"
          >
            <span>🎁 {{ g.title }} ({{ g.used_requests }}/{{ g.quota_requests }})</span>
            <Button
              variant="danger"
              size="sm"
              type="button"
              :loading="busyGrantId === g.id"
              @click="handleRevokeGrantInModal(g)"
            >
              撤回
            </Button>
          </div>
        </div>
      </form>

      <template #footer>
        <Button
          v-if="editingToken && editingToken.source !== 'user'"
          variant="danger"
          class="mr-auto"
          :disabled="savingToken"
          :loading="busyKey === editingToken.player_id"
          @click="handleDeleteToken(editingToken)"
        >
          <Trash2 class="w-3.5 h-3.5" /> 删除账号
        </Button>
        <Button
          variant="secondary"
          @click="tokenModalOpen = false"
        >
          取消
        </Button>
        <Button
          variant="primary"
          type="submit"
          form="players-token-form"
          :loading="savingToken"
        >
          保存账号
        </Button>
      </template>
    </Modal>
  </div>
</template>
