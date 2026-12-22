import { createRouter, createWebHistory, type RouteRecordRaw } from 'vue-router'
import { useAuthStore } from '@/stores/auth.ts'

const LoginView = () => import('@/views/LoginView.vue')
const DashboardView = () => import('@/views/DashboardView.vue')
const IssuanceHubView = () => import('@/views/IssuanceHubView.vue')
const PlayersView = () => import('@/views/PlayersView.vue')
const ChannelsView = () => import('@/views/ChannelsView.vue')
const CallsView = () => import('@/views/CallsView.vue')
const SettingsView = () => import('@/views/SettingsView.vue')

const routes: RouteRecordRaw[] = [
  {
    path: '/login',
    name: 'login',
    component: LoginView,
    meta: { public: true, title: '登录' },
  },
  {
    path: '/',
    name: 'dashboard',
    component: DashboardView,
    meta: { title: '运营总览' },
  },
  {
    path: '/issuance',
    name: 'issuance',
    component: IssuanceHubView,
    meta: { title: '额度发放中心' },
  },
  {
    path: '/players/compare',
    name: 'player-compare',
    component: () => import('@/views/PlayerCompareView.vue'),
    meta: { title: '双号证据并排比对' },
  },
  {
    path: '/players',
    name: 'players',
    component: PlayersView,
    meta: { title: '玩家管理' },
  },
  {
    path: '/channels',
    name: 'channels',
    component: ChannelsView,
    meta: { title: '上游渠道与号池' },
  },
  {
    path: '/calls',
    name: 'calls',
    component: CallsView,
    meta: { title: '调用记录与排障' },
  },
  {
    path: '/settings',
    name: 'settings',
    component: SettingsView,
    meta: { title: '系统设置' },
  },
  // 历史旧路由平滑兼容重定向
  {
    path: '/lottery',
    redirect: (to) => ({ path: '/issuance', query: to.query }),
  },
  {
    path: '/distribution',
    redirect: (to) => ({ path: '/players', query: to.query }),
  },
  {
    path: '/accounts',
    redirect: (to) => ({ path: '/channels', query: to.query }),
  },
  {
    path: '/logs',
    redirect: (to) => ({ path: '/calls', query: to.query }),
  },
  {
    path: '/:pathMatch(.*)*',
    redirect: '/',
  },
]

export const router = createRouter({
  history: createWebHistory(),
  routes,
})

router.beforeEach(async (to, _from, next) => {
  if (to.meta.title && typeof to.meta.title === 'string') {
    document.title = `${to.meta.title} - AI Studio Proxy`
  }

  const authStore = useAuthStore()

  if (!authStore.initialized) {
    await authStore.checkAuth()
  }

  if (authStore.authEnabled && !authStore.token) {
    if (!to.meta.public) {
      return next({ name: 'login', query: { redirect: to.fullPath } })
    }
  } else if (to.name === 'login' && !authStore.loggingOut) {
    return next({ name: 'dashboard' })
  }

  next()
})
