<script setup lang="ts">
import { ref, computed } from 'vue'
import type { AccountWithStats } from '@/types/accounts.ts'
import { Edit2, Tag, Check, Globe } from 'lucide-vue-next'
import { tierBadgeClass } from '@/utils/tier.ts'
import { usePrivacyStore } from '@/stores/privacy.ts'

const props = defineProps<{
  account: AccountWithStats
  active: boolean
  isEnabled: boolean
  togglingEnabled: boolean
  detectingTier: boolean
}>()

const emit = defineEmits<{
  toggleEnabled: []
  detectTier: []
  saveGroup: [group: string]
  editName: []
}>()

const privacyStore = usePrivacyStore()
const editingGroup = ref(false)
const groupInput = ref('')

const accountTier = computed(() => props.account.tier || 'Free')

const displayPrimaryTitle = computed(() => {
  if (privacyStore.screenshotMode) {
    return privacyStore.maskAccountName(
      props.account.name || props.account.email,
      undefined,
      props.account.id
    )
  }
  return props.account.email || props.account.name || 'Google Account'
})

const proxyBadge = computed(() => {
  const explicit = (props.account.outbound_proxy || '').trim()
  if (explicit) {
    const isDirect = explicit.toLowerCase() === 'direct'
    const maskedLabel = privacyStore.screenshotMode
      ? isDirect
        ? 'direct'
        : privacyStore.maskProxy(explicit)
      : isDirect
        ? 'direct'
        : explicit
    return {
      label: maskedLabel,
      isDirect,
      isRule: false,
      title: privacyStore.screenshotMode
        ? '截图隐私模式下已隐藏代理详情'
        : isDirect
          ? '独立出站代理: direct (显式直连，点击编辑)'
          : `独立出站代理: ${explicit} (点击编辑)`,
    }
  }
  if (props.account.proxy_source === 'rule') {
    const ruleEff = (props.account.effective_proxy || '').trim()
    const isDirect = !ruleEff
    const maskedLabel = privacyStore.screenshotMode
      ? isDirect
        ? 'direct'
        : privacyStore.maskProxy(ruleEff)
      : isDirect
        ? 'direct'
        : ruleEff
    return {
      label: maskedLabel,
      isDirect,
      isRule: true,
      title: privacyStore.screenshotMode
        ? '截图隐私模式下已隐藏代理详情'
        : isDirect
          ? '邮箱规则绑定代理: direct (显式直连，点击编辑覆盖)'
          : `邮箱规则绑定代理: ${ruleEff} (点击编辑覆盖)`,
    }
  }
  return null
})

function startEditGroup() {
  groupInput.value = props.account.group || 'default'
  editingGroup.value = true
}

function submitGroup() {
  if (!editingGroup.value) return
  const target = groupInput.value.trim() || 'default'
  editingGroup.value = false
  if (target !== (props.account.group || 'default')) {
    emit('saveGroup', target)
  }
}
</script>

<template>
  <div class="flex items-center gap-2.5 min-w-0">
    <!-- Enable/Disable Switch -->
    <button
      type="button"
      role="switch"
      :aria-checked="isEnabled"
      :disabled="togglingEnabled || account.needs_verification"
      class="relative inline-flex h-5 w-9 shrink-0 cursor-pointer rounded-full border-2 border-transparent transition-colors duration-200 ease-in-out focus:outline-none"
      :class="[isEnabled ? 'bg-emerald-500' : 'bg-gray-300', { 'opacity-50 cursor-wait': togglingEnabled }]"
      :title="account.needs_verification ? '请先完成人工验证' : '启用或禁用此账号参与调度'"
      @click="emit('toggleEnabled')"
    >
      <span
        class="pointer-events-none inline-block h-4 w-4 transform rounded-full bg-white shadow-sm ring-0 transition duration-200 ease-in-out"
        :class="isEnabled ? 'translate-x-4' : 'translate-x-0'"
      />
    </button>

    <!-- User Index Badge: u/0, u/1... -->
    <span
      class="px-2 py-0.5 rounded-full text-xs font-mono font-bold shrink-0"
      :class="[
        !isEnabled
          ? 'bg-gray-200 text-gray-500'
          : account.session_expired
            ? 'bg-rose-100 text-rose-800 border border-rose-200'
            : active
              ? 'bg-brand-500 text-white'
              : 'bg-blue-50 text-blue-700 border border-blue-200/60',
      ]"
    >
      u/{{ account.auth_user }}
    </span>

    <!-- Benefit Tier Badge: Free / Plus / Pro / Ultra -->
    <button
      type="button"
      class="px-2 py-0.5 rounded-full text-[11px] font-mono font-semibold shrink-0 transition-opacity hover:opacity-80 cursor-pointer"
      :class="[tierBadgeClass(accountTier, true), { 'opacity-50 cursor-wait': detectingTier }]"
      :disabled="detectingTier"
      title="点击重新探测此子账号的订阅类型 (Free / Plus / Pro / Ultra)"
      @click="emit('detectTier')"
    >
      {{ detectingTier ? '...' : accountTier }}
    </button>

    <!-- Group Tag / Inline Editor -->
    <div class="flex items-center">
      <div
        v-if="editingGroup"
        class="flex items-center gap-1"
      >
        <input
          v-model="groupInput"
          type="text"
          class="px-1.5 py-0.5 text-[11px] font-mono border rounded focus:outline-none focus:ring-1 focus:ring-brand-500 w-20"
          placeholder="group"
          @keydown.enter="submitGroup"
          @blur="submitGroup"
        >
        <button
          type="button"
          class="text-emerald-600 hover:text-emerald-700"
          @click="submitGroup"
        >
          <Check class="w-3 h-3" />
        </button>
      </div>
      <button
        v-else
        type="button"
        class="inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded text-[10px] font-mono font-medium text-gray-500 bg-gray-100 hover:bg-gray-200/80 transition-colors cursor-pointer border border-gray-200"
        title="点击修改所属分组"
        @click="startEditGroup"
      >
        <Tag class="w-2.5 h-2.5 text-gray-400" />
        <span>{{ account.group || 'default' }}</span>
      </button>
    </div>

    <!-- Dedicated / Rule-bound Outbound Proxy Badge -->
    <button
      v-if="proxyBadge"
      type="button"
      class="inline-flex items-center gap-1 px-1.5 py-0.5 rounded text-[10px] font-mono font-medium shrink-0 max-w-[170px] transition-colors cursor-pointer border"
      :class="
        proxyBadge.isDirect
          ? 'text-teal-700 bg-teal-50 hover:bg-teal-100/80 border-teal-200/80'
          : 'text-indigo-700 bg-indigo-50 hover:bg-indigo-100/80 border-indigo-200/80'
      "
      :title="proxyBadge.title"
      @click="emit('editName')"
    >
      <Globe class="w-2.5 h-2.5 shrink-0 opacity-80" />
      <span class="truncate">{{ proxyBadge.label }}</span>
    </button>

    <!-- Account Name & Memo -->
    <div class="truncate">
      <div class="flex items-center gap-1.5">
        <span class="font-semibold text-gray-900 text-xs truncate">
          {{ displayPrimaryTitle }}
        </span>
        <button
          v-if="!privacyStore.screenshotMode"
          type="button"
          class="text-gray-300 hover:text-gray-600 transition-colors cursor-pointer"
          title="重命名账号"
          @click="emit('editName')"
        >
          <Edit2 class="w-3 h-3" />
        </button>
      </div>
      <div
        v-if="!privacyStore.screenshotMode"
        class="text-[11px] text-gray-400 font-mono truncate flex items-center gap-1.5"
      >
        <span
          v-if="account.email && account.name && account.name !== account.email"
          class="text-gray-500"
        >{{ account.name }} ·</span>
        <span
          v-else-if="!account.email"
          class="text-amber-600/90 bg-amber-50 px-1 py-0.5 rounded text-[10px] border border-amber-200/50"
        >未记录邮箱</span>
        <span>ID: {{ account.id }}</span>
      </div>
      <div
        v-else
        class="text-[11px] text-gray-400 font-mono truncate"
      >
        截图打码保护中
      </div>
    </div>
  </div>
</template>
