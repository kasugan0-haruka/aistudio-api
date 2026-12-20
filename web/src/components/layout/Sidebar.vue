<script setup lang="ts">
import { computed, type Component } from 'vue'
import {
  LayoutDashboard,
  Gift,
  Users,
  Cable,
  ScrollText,
  Sliders,
  Key,
  LogOut,
  Sparkles,
} from 'lucide-vue-next'
import { useAuthStore } from '@/stores/auth.ts'
import { useCapacityStore } from '@/stores/capacity.ts'
import { usePrivacyStore } from '@/stores/privacy.ts'
import { useRouter, useRoute } from 'vue-router'
import { useSystemHealth } from '@/composables/useSystemHealth.ts'

defineProps<{
  open: boolean
}>()

const emit = defineEmits<{
  'update:open': [val: boolean]
  openTokenModal: []
}>()

const authStore = useAuthStore()
const capacityStore = useCapacityStore()
const privacyStore = usePrivacyStore()
const router = useRouter()
const route = useRoute()
const { state: healthState } = useSystemHealth(15000)

interface PrimaryNavItem {
  name: string
  path: string
  icon: Component
  coreHighlight?: boolean
  badgeCount?: number
}

const primaryNavItems = computed<PrimaryNavItem[]>(() => [
  {
    name: '运营总览',
    path: '/',
    icon: LayoutDashboard,
  },
  {
    name: '额度发放中心',
    path: '/issuance',
    icon: Gift,
    coreHighlight: true,
  },
  {
    name: '玩家管理',
    path: '/players',
    icon: Users,
  },
  {
    name: '上游渠道与号池',
    path: '/channels',
    icon: Cable,
    badgeCount: capacityStore.attentionCount,
  },
  {
    name: '调用记录与排障',
    path: '/calls',
    icon: ScrollText,
  },
])

function isActive(path: string): boolean {
  if (path === '/') return route.path === '/'
  return route.path.startsWith(path)
}

function handleNav(path: string) {
  router.push(path)
  emit('update:open', false)
}

function handleLogout() {
  authStore.logout()
  router.push('/login')
}
</script>

<template>
  <!-- Mobile Backdrop -->
  <div
    v-if="open"
    class="fixed inset-0 z-40 bg-gray-900/40 backdrop-blur-xs lg:hidden transition-opacity"
    @click="emit('update:open', false)"
  />

  <!-- Sidebar -->
  <aside
    :class="[
      'fixed top-0 bottom-0 left-0 z-40 w-60 bg-white border-r border-gray-200/80 flex flex-col transition-transform duration-200 ease-in-out lg:translate-x-0',
      open ? 'translate-x-0 shadow-2xl lg:shadow-none' : '-translate-x-full',
    ]"
  >
    <!-- Logo Header -->
    <div class="h-16 px-5 border-b border-gray-100 flex items-center justify-between gap-2">
      <div class="flex items-center gap-3 min-w-0">
        <div class="w-8 h-8 rounded-xl bg-gradient-to-br from-brand-500 to-emerald-600 text-white font-bold text-xs flex items-center justify-center shadow-sm shadow-brand-500/20 shrink-0">
          AI
        </div>
        <div class="flex flex-col min-w-0">
          <span class="font-bold text-sm text-gray-900 leading-tight truncate">AI Studio Proxy</span>
          <span class="text-[11px] text-gray-400 font-medium leading-tight truncate">PG × GE 统一运营台</span>
        </div>
      </div>

      <span
        v-if="privacyStore.screenshotMode"
        class="px-1.5 py-0.5 rounded-md bg-amber-100 text-amber-800 text-[10px] font-bold shrink-0"
        title="全站隐私截图打码已激活"
      >
        🙈打码
      </span>
    </div>

    <!-- Primary 5 Operational Pages -->
    <nav class="flex-1 px-3 py-4 space-y-1.5 overflow-y-auto">
      <button
        v-for="item in primaryNavItems"
        :key="item.path"
        type="button"
        :class="[
          'w-full flex items-center justify-between gap-2 px-3 py-2.5 rounded-xl text-sm transition-all text-left cursor-pointer',
          isActive(item.path)
            ? item.coreHighlight
              ? 'bg-gradient-to-r from-brand-500 to-emerald-600 text-white font-semibold shadow-sm shadow-brand-500/25'
              : 'bg-brand-50/90 text-brand-700 font-semibold ring-1 ring-brand-200/70 shadow-2xs'
            : item.coreHighlight
              ? 'bg-emerald-50/55 text-emerald-900 font-semibold border border-emerald-200/70 hover:bg-emerald-50'
              : 'text-gray-600 font-medium hover:bg-gray-100/80 hover:text-gray-900',
        ]"
        @click="handleNav(item.path)"
      >
        <div class="flex items-center gap-2.5 min-w-0">
          <component
            :is="item.icon"
            class="w-4 h-4 shrink-0"
            :class="
              isActive(item.path)
                ? item.coreHighlight
                  ? 'text-white'
                  : 'text-brand-600'
                : item.coreHighlight
                  ? 'text-emerald-600'
                  : 'text-gray-400'
            "
          />
          <span class="truncate">{{ item.name }}</span>
        </div>

        <!-- Core Highlight Pill or Attention Red Badge -->
        <span
          v-if="item.coreHighlight"
          class="inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded-md text-[10px] font-bold shrink-0"
          :class="
            isActive(item.path)
              ? 'bg-white/20 text-white'
              : 'bg-emerald-100 text-emerald-700'
          "
        >
          <Sparkles class="w-2.5 h-2.5" />
          中枢
        </span>

        <span
          v-else-if="item.badgeCount && item.badgeCount > 0"
          class="inline-flex items-center justify-center px-1.5 py-0.5 min-w-[20px] rounded-full bg-rose-500 text-white text-[11px] font-bold font-mono tabular-nums shadow-2xs shrink-0"
          :title="`${item.badgeCount} 个上游账号需要关注（429 日锁 / 离线 / 待验证）`"
        >
          {{ item.badgeCount }}
        </span>
      </button>
    </nav>

    <!-- Bottom System Settings + Runtime Status -->
    <div class="p-3 border-t border-gray-100 flex flex-col gap-1.5">
      <button
        type="button"
        :class="[
          'w-full flex items-center gap-2.5 px-3 py-2 rounded-xl text-xs font-medium transition-all text-left cursor-pointer',
          isActive('/settings')
            ? 'bg-brand-50/90 text-brand-700 font-semibold ring-1 ring-brand-200/70'
            : 'text-gray-600 hover:bg-gray-100/80 hover:text-gray-900',
        ]"
        @click="handleNav('/settings')"
      >
        <Sliders
          class="w-4 h-4 shrink-0"
          :class="isActive('/settings') ? 'text-brand-600' : 'text-gray-400'"
        />
        <span>系统设置</span>
      </button>

      <button
        v-if="authStore.authEnabled"
        type="button"
        class="w-full flex items-center justify-between px-3 py-1.5 rounded-xl text-xs font-medium text-gray-500 hover:bg-gray-100 transition-colors cursor-pointer"
        @click="emit('openTokenModal')"
      >
        <div class="flex items-center gap-2">
          <Key class="w-3.5 h-3.5 text-gray-400" />
          <span>控制台密码</span>
        </div>
        <span class="text-[10px] text-gray-400 font-mono">配置</span>
      </button>

      <div class="flex items-center justify-between px-3 py-2 bg-gray-50 rounded-xl text-xs text-gray-500 mt-0.5">
        <div class="flex items-center gap-2">
          <span
            class="w-2 h-2 rounded-full transition-colors"
            :class="{
              'bg-emerald-500 animate-pulse': healthState === 'online',
              'bg-rose-500': healthState === 'offline',
              'bg-amber-400 animate-pulse': healthState === 'checking',
            }"
          />
          <span class="font-medium text-gray-700">
            {{ healthState === 'online' ? '网关在线' : healthState === 'offline' ? '服务离线' : '探测中' }}
          </span>
        </div>

        <button
          v-if="authStore.authEnabled"
          type="button"
          class="text-gray-400 hover:text-rose-600 transition-colors p-1 rounded hover:bg-gray-200 cursor-pointer"
          title="退出登录"
          @click="handleLogout"
        >
          <LogOut class="w-3.5 h-3.5" />
        </button>
      </div>
    </div>
  </aside>
</template>
