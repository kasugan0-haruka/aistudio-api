<script setup lang="ts">
import { computed, ref, watch } from 'vue'
import { RouterLink } from 'vue-router'
import { distributionApi as api } from '@/api/distribution.ts'
import type {
  PublicClaimEventItem,
  PublicClaimFullRound,
  PublicClaimsResponse,
  PublicClaimUserGroup,
  PublicClaimWindow,
} from '@/types/distribution.ts'
import { usePolling } from '@/composables/usePolling.ts'
import { usePrivacyStore } from '@/stores/privacy.ts'
import { useToastStore } from '@/stores/toast.ts'
import { formatBeijingTime } from '@/utils/beijingTime.ts'
import { shortModelTag } from '@/utils/modelNames.ts'
import {
  AlertTriangle,
  ChevronRight,
  Clock,
  ExternalLink,
  Flame,
  RefreshCw,
  Users,
  Zap,
} from 'lucide-vue-next'

const props = defineProps<{
  models: string[]
}>()

type SortMode = 'amount' | 'recent' | 'red_first'

interface TimelineSegment {
  key: string
  round: PublicClaimFullRound | null
  isRedRound: boolean
  items: PublicClaimEventItem[]
  tailClaim: PublicClaimEventItem
}

const privacyStore = usePrivacyStore()
const toast = useToastStore()

const selectedWindow = ref<PublicClaimWindow>('quota_day')
const sortMode = ref<SortMode>('amount')
const modelFilter = ref('')
const searchQuery = ref('')
const onlyRedFlagged = ref(false)

const data = ref<PublicClaimsResponse | null>(null)
const loading = ref(false)
const expandedUsers = ref<Set<string>>(new Set())

const windowOptions: Array<{ value: PublicClaimWindow; label: string }> = [
  { value: 'quota_day', label: '本额度日' },
  { value: '24h', label: '近 24h' },
  { value: '7d', label: '近 7 天' },
  { value: 'all', label: '全部' },
]

let reqSeq = 0

async function fetchClaims(silent = false) {
  const seq = ++reqSeq
  if (!silent) loading.value = true
  try {
    const res = await api.getPublicClaims(selectedWindow.value)
    if (seq === reqSeq) {
      data.value = res
    }
  } catch {
    if (seq === reqSeq && !silent) {
      toast.error('公共池抢额度记录加载失败')
    }
  } finally {
    if (seq === reqSeq) {
      loading.value = false
    }
  }
}

usePolling(() => fetchClaims(true), 12000)

watch(selectedWindow, () => {
  void fetchClaims(false)
})

const availableFilterModels = computed(() => {
  const seen = new Set<string>()
  for (const u of data.value?.users ?? []) {
    for (const m of u.models) {
      seen.add(m.model)
    }
  }
  for (const name of props.models) {
    if (name) seen.add(name)
  }
  return [...seen]
})

const filteredUsers = computed<PublicClaimUserGroup[]>(() => {
  const list = data.value?.users ?? []
  const q = searchQuery.value.trim().toLowerCase()
  const mf = modelFilter.value

  const matched = list.filter((u) => {
    if (onlyRedFlagged.value && !u.is_red_flagged) return false
    if (mf && !u.models.some((m) => m.model === mf)) return false
    if (!q) return true
    const maskedName = privacyStore.maskPlayerName(u.display_name, u.discord_id).toLowerCase()
    return (
      u.display_name.toLowerCase().includes(q) ||
      u.discord_username.toLowerCase().includes(q) ||
      u.discord_id.toLowerCase().includes(q) ||
      maskedName.includes(q)
    )
  })

  return [...matched].sort((a, b) => {
    if (sortMode.value === 'red_first') {
      if (a.is_red_flagged !== b.is_red_flagged) return a.is_red_flagged ? -1 : 1
      const scoreA = a.fast_full_count + a.consecutive_full_count * 2
      const scoreB = b.fast_full_count + b.consecutive_full_count * 2
      if (scoreA !== scoreB) return scoreB - scoreA
      return b.total_amount - a.total_amount
    }
    if (sortMode.value === 'recent') {
      return b.last_claimed_at - a.last_claimed_at
    }
    if (b.total_amount !== a.total_amount) return b.total_amount - a.total_amount
    return b.last_claimed_at - a.last_claimed_at
  })
})

const allVisibleExpanded = computed(() => {
  if (!filteredUsers.value.length) return false
  return filteredUsers.value.every((u) => expandedUsers.value.has(u.discord_id))
})

function handleDetailsToggle(uid: string, ev: Event) {
  const el = ev.target as HTMLDetailsElement | null
  if (!el) return
  const next = new Set(expandedUsers.value)
  if (el.open) next.add(uid)
  else next.delete(uid)
  expandedUsers.value = next
}

function toggleAllVisible() {
  const next = new Set(expandedUsers.value)
  if (allVisibleExpanded.value) {
    for (const u of filteredUsers.value) next.delete(u.discord_id)
  } else {
    for (const u of filteredUsers.value) next.add(u.discord_id)
  }
  expandedUsers.value = next
}

function formatReadableDuration(seconds?: number | null): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds) || seconds < 0) {
    return '-'
  }
  if (seconds < 10) {
    const fixed = seconds.toFixed(1)
    return `${fixed.endsWith('.0') ? fixed.slice(0, -2) : fixed} 秒`
  }
  const totalSec = Math.round(seconds)
  if (totalSec < 60) {
    return `${totalSec} 秒`
  }
  if (totalSec < 3600) {
    const mins = Math.floor(totalSec / 60)
    const secs = totalSec % 60
    return secs > 0 ? `${mins} 分 ${String(secs).padStart(2, '0')} 秒` : `${mins} 分钟`
  }
  if (totalSec < 86400) {
    const hours = Math.floor(totalSec / 3600)
    const mins = Math.floor((totalSec % 3600) / 60)
    return mins > 0 ? `${hours} 小时 ${mins} 分` : `${hours} 小时`
  }
  const days = Math.floor(totalSec / 86400)
  const hours = Math.floor((totalSec % 86400) / 3600)
  return hours > 0 ? `${days} 天 ${hours} 小时` : `${days} 天`
}

function splitBeijingDateAndTime(unixSec: number): { date: string; time: string } {
  const full = formatBeijingTime(unixSec, { withSeconds: true })
  const [date = '', time = ''] = full.split(' ')
  return { date, time }
}

function buildSegments(user: PublicClaimUserGroup): TimelineSegment[] {
  const roundMap = new Map<number, PublicClaimFullRound>()
  for (const r of user.full_rounds) {
    roundMap.set(r.round_index, r)
  }

  const segments: TimelineSegment[] = []
  const claims = user.claims
  let i = 0
  while (i < claims.length) {
    const cur = claims[i]
    const rIdx = cur.full_round_index
    const round = rIdx !== null ? (roundMap.get(rIdx) ?? null) : null
    const isRedRound = Boolean(round && (round.fast_full || round.in_consecutive_full))

    if (round && isRedRound) {
      const groupItems: PublicClaimEventItem[] = [cur]
      let j = i + 1
      while (j < claims.length && claims[j].full_round_index === rIdx) {
        groupItems.push(claims[j])
        j++
      }
      segments.push({
        key: `round-${rIdx}`,
        round,
        isRedRound: true,
        items: groupItems,
        tailClaim: groupItems[groupItems.length - 1],
      })
      i = j
    } else {
      segments.push({
        key: `claim-${cur.id}`,
        round,
        isRedRound: false,
        items: [cur],
        tailClaim: cur,
      })
      i++
    }
  }
  return segments
}

defineExpose({ refresh: () => fetchClaims(false) })
</script>

<template>
  <section
    class="bg-white border border-gray-200/90 rounded-2xl p-5 shadow-xs space-y-4"
    aria-labelledby="public-claims-heading"
  >
    <!-- Header -->
    <div class="flex items-start justify-between gap-2 pb-3 border-b border-gray-100">
      <div class="space-y-1 min-w-0">
        <div class="flex items-center gap-2 flex-wrap">
          <Users
            class="w-4 h-4 text-brand-600 shrink-0"
            aria-hidden="true"
          />
          <h3
            id="public-claims-heading"
            class="text-sm font-bold text-gray-900"
          >
            公共池抢额度记录
          </h3>
          <span
            v-if="data && data.red_flagged_user_count > 0"
            class="inline-flex items-center gap-1 px-2 py-0.5 rounded-full text-[11px] font-bold bg-rose-100 text-rose-800 border border-rose-200"
          >
            <Flame
              class="w-3 h-3 text-rose-600 shrink-0"
              aria-hidden="true"
            />
            <span>红标 {{ data.red_flagged_user_count }} 人</span>
          </span>
        </div>

        <p class="text-[11px] text-gray-500 leading-relaxed">
          <template v-if="data">
            共 <strong class="text-gray-800 font-mono">{{ data.user_count }}</strong> 人领取
            <strong class="text-gray-800 font-mono">{{ data.total_amount }}</strong> 次（{{ data.total_claims }} 笔）
            <template v-if="data.fast_full_user_count > 0 || data.consecutive_full_user_count > 0">
              · <span class="text-rose-700 font-medium">1分钟抢满 {{ data.fast_full_user_count }} 人 / 连续抢满 {{ data.consecutive_full_user_count }} 人</span>
            </template>
          </template>
          <template v-else>
            按用户折叠汇总每一次公共池拿取时间与相邻间隔
          </template>
        </p>
      </div>

      <button
        type="button"
        class="inline-flex items-center gap-1 px-2.5 py-1.5 rounded-xl border border-gray-200 text-xs font-medium text-gray-600 hover:text-gray-900 hover:bg-gray-50 shrink-0 cursor-pointer disabled:opacity-50"
        :disabled="loading"
        aria-label="刷新抢额度记录"
        @click="fetchClaims(false)"
      >
        <RefreshCw
          class="w-3.5 h-3.5"
          :class="loading ? 'animate-spin text-brand-600' : ''"
          aria-hidden="true"
        />
        <span>刷新</span>
      </button>
    </div>

    <!-- Filter & Search Controls -->
    <search class="space-y-2.5">
      <div class="flex flex-wrap items-center justify-between gap-2">
        <!-- Time Window Pills -->
        <div
          class="inline-flex p-0.5 rounded-xl bg-gray-100/90 border border-gray-200/70"
          role="group"
          aria-label="统计时间范围"
        >
          <button
            v-for="opt in windowOptions"
            :key="opt.value"
            type="button"
            class="px-2.5 py-1 rounded-lg text-[11px] font-semibold transition-colors cursor-pointer"
            :class="
              selectedWindow === opt.value
                ? 'bg-white text-gray-900 shadow-2xs'
                : 'text-gray-500 hover:text-gray-800'
            "
            @click="selectedWindow = opt.value"
          >
            {{ opt.label }}
          </button>
        </div>

        <!-- Red Flag Quick Toggle -->
        <button
          type="button"
          class="inline-flex items-center gap-1 px-2.5 py-1 rounded-xl text-[11px] font-semibold border transition-colors cursor-pointer"
          :class="
            onlyRedFlagged
              ? 'bg-rose-600 text-white border-rose-600 shadow-2xs'
              : 'bg-rose-50/70 text-rose-700 border-rose-200 hover:bg-rose-100/70'
          "
          :aria-pressed="onlyRedFlagged"
          @click="onlyRedFlagged = !onlyRedFlagged"
        >
          <AlertTriangle
            class="w-3 h-3 shrink-0"
            aria-hidden="true"
          />
          <span>仅看红标 ({{ data?.red_flagged_user_count ?? 0 }})</span>
        </button>
      </div>

      <div class="grid grid-cols-1 sm:grid-cols-12 gap-2">
        <input
          v-model="searchQuery"
          type="search"
          aria-label="搜索玩家昵称或 ID"
          placeholder="搜玩家昵称 / @用户名 / ID…"
          class="sm:col-span-5 px-2.5 py-1.5 text-xs bg-gray-50/70 border border-gray-200 rounded-xl focus:bg-white focus:outline-none focus:border-brand-500"
        >

        <select
          v-model="modelFilter"
          aria-label="按模型筛选"
          class="sm:col-span-4 px-2 py-1.5 text-xs bg-gray-50/70 border border-gray-200 rounded-xl focus:bg-white focus:outline-none focus:border-brand-500"
        >
          <option value="">
            全部模型
          </option>
          <option
            v-for="m in availableFilterModels"
            :key="m"
            :value="m"
          >
            {{ shortModelTag(m) }} ({{ m }})
          </option>
        </select>

        <select
          v-model="sortMode"
          aria-label="用户排序方式"
          class="sm:col-span-3 px-2 py-1.5 text-xs bg-gray-50/70 border border-gray-200 rounded-xl focus:bg-white focus:outline-none focus:border-brand-500"
        >
          <option value="amount">
            抢得最多
          </option>
          <option value="red_first">
            红标优先
          </option>
          <option value="recent">
            最近拿取
          </option>
        </select>
      </div>

      <div
        v-if="filteredUsers.length > 0"
        class="flex items-center justify-between text-[11px] text-gray-400 px-0.5"
      >
        <span>当前显示 {{ filteredUsers.length }} 位玩家（点击任意行展开拿取时间轴）</span>
        <button
          type="button"
          class="text-brand-600 hover:text-brand-700 font-medium cursor-pointer"
          :aria-expanded="allVisibleExpanded"
          @click="toggleAllVisible"
        >
          {{ allVisibleExpanded ? '全部收起' : '全部展开' }}
        </button>
      </div>
    </search>

    <!-- Empty State -->
    <div
      v-if="!loading && filteredUsers.length === 0"
      class="py-10 px-4 rounded-xl bg-gray-50/80 border border-dashed border-gray-200 text-center text-xs text-gray-400"
    >
      {{ data && data.user_count > 0 ? '没有匹配筛选条件的玩家记录' : '所选时间范围内暂无公共池抢额度记录' }}
    </div>

    <!-- Per-User Disclosure List -->
    <div
      v-else
      class="space-y-2.5 max-h-[44rem] overflow-y-auto pr-1"
    >
      <details
        v-for="u in filteredUsers"
        :key="u.discord_id"
        :open="expandedUsers.has(u.discord_id)"
        class="group rounded-xl border transition-colors"
        :class="
          u.is_red_flagged
            ? 'border-rose-300/90 bg-rose-50/25 open:bg-white open:ring-1 open:ring-rose-200/80'
            : 'border-gray-200/85 bg-gray-50/35 open:bg-white'
        "
        @toggle="handleDetailsToggle(u.discord_id, $event)"
      >
        <summary class="list-none px-3.5 py-2.5 cursor-pointer select-none space-y-1.5">
          <!-- Row 1: Chevron + Player Name + Red Badges + Total Quota -->
          <div class="flex items-center justify-between gap-2">
            <div class="flex items-center gap-1.5 min-w-0 flex-wrap">
              <ChevronRight
                class="w-3.5 h-3.5 shrink-0 transition-transform duration-150 group-open:rotate-90"
                :class="u.is_red_flagged ? 'text-rose-600' : 'text-gray-400'"
                aria-hidden="true"
              />
              <span class="font-bold text-xs text-gray-900 truncate max-w-[10.5rem]">
                {{ privacyStore.maskPlayerName(u.display_name, u.discord_id) }}
              </span>
              <span
                v-if="u.discord_username"
                class="text-[11px] font-mono text-gray-400 truncate max-w-[7rem]"
              >
                {{ privacyStore.maskDiscordUsername(u.discord_username) }}
              </span>

              <!-- Red Flag 1: 1分钟内抢满10次 -->
              <span
                v-if="u.has_fast_full"
                class="inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded-md text-[10px] font-bold bg-rose-600 text-white shadow-2xs"
              >
                <Zap
                  class="w-2.5 h-2.5 shrink-0"
                  aria-hidden="true"
                />
                <span>
                  {{ u.fast_full_count > 1 ? `1分钟抢满 ×${u.fast_full_count}` : '1分钟内抢满10次' }}
                </span>
              </span>

              <!-- Red Flag 2: 连续两次抢满 -->
              <span
                v-if="u.has_consecutive_full"
                class="inline-flex items-center gap-0.5 px-1.5 py-0.5 rounded-md text-[10px] font-bold bg-rose-100 text-rose-800 border border-rose-300"
              >
                <Flame
                  class="w-2.5 h-2.5 text-rose-600 shrink-0"
                  aria-hidden="true"
                />
                <span>连续{{ u.max_consecutive_full }}次抢满</span>
              </span>
            </div>

            <div class="shrink-0 text-right font-mono tabular-nums">
              <span
                class="text-xs font-extrabold"
                :class="u.is_red_flagged ? 'text-rose-700' : 'text-gray-900'"
              >
                {{ u.total_amount }} 次
              </span>
              <span class="text-[11px] text-gray-400 ml-1">
                ({{ u.claim_count }}笔)
              </span>
            </div>
          </div>

          <!-- Row 2: Model Breakdown Pills + Min Interval + Latest Time -->
          <div class="flex flex-wrap items-center justify-between gap-x-2 gap-y-1 pl-5">
            <div class="flex flex-wrap items-center gap-1">
              <span
                v-for="m in u.models"
                :key="m.model"
                class="px-1.5 py-0.2 rounded bg-white border border-gray-200/80 text-[10px] font-mono text-gray-700"
              >
                {{ shortModelTag(m.model) }} <strong class="text-gray-900">×{{ m.amount }}</strong>
              </span>
            </div>

            <div class="text-[10px] font-mono text-gray-400 tabular-nums shrink-0">
              <span v-if="u.min_interval_sec !== null">
                最快间隔 {{ formatReadableDuration(u.min_interval_sec) }} ·
              </span>
              <span>最近 {{ formatBeijingTime(u.last_claimed_at, { withSeconds: true }) }}</span>
            </div>
          </div>
        </summary>

        <!-- Expanded Timeline Body -->
        <div class="px-3.5 pb-3.5 pt-2 border-t border-gray-100 space-y-2">
          <div class="flex items-center justify-between text-[11px] text-gray-400">
            <span>时间轴由新到旧排列 · 相邻两笔之间标注间隔时长</span>
            <RouterLink
              :to="{ path: '/players', query: { q: u.discord_id } }"
              class="inline-flex items-center gap-1 text-brand-600 hover:text-brand-700 font-medium"
            >
              <span>去玩家页查看</span>
              <ExternalLink
                class="w-3 h-3"
                aria-hidden="true"
              />
            </RouterLink>
          </div>

          <ol class="space-y-0">
            <li
              v-for="seg in buildSegments(u)"
              :key="seg.key"
            >
              <!-- Red-Flagged Full-10 Round Block -->
              <div
                v-if="seg.isRedRound && seg.round"
                class="rounded-xl border border-rose-200 bg-rose-50/45 p-2.5 space-y-1"
              >
                <div class="flex flex-wrap items-center justify-between gap-1.5 pb-1.5 mb-1 border-b border-rose-200/70">
                  <div class="flex flex-wrap items-center gap-1.5">
                    <span
                      v-if="seg.round.fast_full"
                      class="inline-flex items-center gap-1 px-2 py-0.5 rounded-md bg-rose-600 text-white text-[10px] font-bold"
                    >
                      <Zap
                        class="w-2.5 h-2.5 shrink-0"
                        aria-hidden="true"
                      />
                      <span>{{ formatReadableDuration(seg.round.duration_sec) }}内抢满 {{ seg.round.amount }} 次</span>
                    </span>
                    <span
                      v-if="seg.round.in_consecutive_full"
                      class="inline-flex items-center gap-1 px-2 py-0.5 rounded-md bg-rose-100 text-rose-800 border border-rose-300 text-[10px] font-bold"
                    >
                      <Flame
                        class="w-2.5 h-2.5 text-rose-600 shrink-0"
                        aria-hidden="true"
                      />
                      <span>
                        {{
                          seg.round.streak >= 2
                            ? `连续第 ${seg.round.streak} 次抢满`
                            : '连续抢满 · 首轮'
                        }}
                      </span>
                    </span>
                  </div>

                  <span class="text-[10px] font-mono text-rose-700 tabular-nums">
                    本轮 {{ seg.round.claim_count }} 笔 · 共 {{ seg.round.amount }} 次
                    <template v-if="!seg.round.fast_full">
                      · 耗时 {{ formatReadableDuration(seg.round.duration_sec) }}
                    </template>
                  </span>
                </div>

                <!-- Claims inside the Red Round -->
                <div
                  v-for="(item, itemIdx) in seg.items"
                  :key="item.id"
                >
                  <div class="flex items-center justify-between gap-2 py-1 px-1.5 rounded-lg bg-white/85 border border-rose-100">
                    <div class="flex items-center gap-2 min-w-0">
                      <span
                        class="w-2 h-2 rounded-full bg-rose-500 shrink-0"
                        aria-hidden="true"
                      />
                      <span class="font-mono text-[11px] tabular-nums text-gray-500">
                        {{ splitBeijingDateAndTime(item.claimed_at).date }}
                        <strong class="text-gray-900">{{ splitBeijingDateAndTime(item.claimed_at).time }}</strong>
                      </span>
                      <span
                        class="px-1.5 py-0.2 rounded font-mono text-[11px] font-medium truncate"
                        :class="
                          modelFilter && item.model === modelFilter
                            ? 'bg-brand-100 text-brand-800 ring-1 ring-brand-300'
                            : 'bg-gray-100 text-gray-800'
                        "
                      >
                        {{ shortModelTag(item.model) }}
                      </span>
                    </div>

                    <span
                      class="px-2 py-0.5 rounded-md font-mono text-[11px] font-bold tabular-nums shrink-0"
                      :class="
                        item.amount >= 3
                          ? 'bg-rose-100 text-rose-800'
                          : 'bg-gray-100 text-gray-700'
                      "
                    >
                      +{{ item.amount }} 次
                    </span>
                  </div>

                  <!-- Intra-round Interval Connector -->
                  <div
                    v-if="itemIdx < seg.items.length - 1 && item.interval_prev_sec !== null"
                    class="flex items-center gap-1.5 pl-3.5 py-0.5 text-[10px] font-mono text-rose-700"
                  >
                    <span
                      class="w-px h-3 bg-rose-300"
                      aria-hidden="true"
                    />
                    <span>间隔 {{ formatReadableDuration(item.interval_prev_sec) }}</span>
                  </div>
                </div>
              </div>

              <!-- Normal Single Claim Row -->
              <div
                v-else
                class="flex items-center justify-between gap-2 py-1.5 px-2.5 rounded-lg bg-gray-50/80 border border-gray-100"
              >
                <div class="flex items-center gap-2 min-w-0">
                  <span
                    class="w-2 h-2 rounded-full bg-emerald-500 shrink-0"
                    aria-hidden="true"
                  />
                  <span class="font-mono text-[11px] tabular-nums text-gray-500">
                    {{ splitBeijingDateAndTime(seg.items[0].claimed_at).date }}
                    <strong class="text-gray-900">{{ splitBeijingDateAndTime(seg.items[0].claimed_at).time }}</strong>
                  </span>
                  <span
                    class="px-1.5 py-0.2 rounded border font-mono text-[11px] truncate"
                    :class="
                      modelFilter && seg.items[0].model === modelFilter
                        ? 'bg-brand-50 border-brand-300 text-brand-800 font-semibold'
                        : 'bg-white border-gray-200/80 text-gray-700'
                    "
                  >
                    {{ shortModelTag(seg.items[0].model) }}
                  </span>
                </div>

                <span
                  class="px-2 py-0.5 rounded-md font-mono text-[11px] font-bold tabular-nums shrink-0"
                  :class="
                    seg.items[0].amount >= 3
                      ? 'bg-emerald-50 text-emerald-800 border border-emerald-200/70'
                      : 'bg-white text-gray-700 border border-gray-200/70'
                  "
                >
                  +{{ seg.items[0].amount }} 次
                </span>
              </div>

              <!-- Connector Between This Segment and the Next (Older) Segment -->
              <template v-if="seg.tailClaim.interval_prev_sec !== null">
                <!-- Case 1: Red Consecutive Full-Round Boundary -->
                <div
                  v-if="seg.tailClaim.continues_prev_full"
                  class="my-1.5 px-2.5 py-1 rounded-lg bg-rose-100/85 border border-rose-300 flex items-center justify-between text-[11px] font-mono text-rose-900"
                >
                  <span class="inline-flex items-center gap-1 font-bold">
                    <Flame
                      class="w-3 h-3 text-rose-600 shrink-0"
                      aria-hidden="true"
                    />
                    <span>间隔 {{ formatReadableDuration(seg.tailClaim.interval_prev_sec) }}</span>
                  </span>
                  <span class="text-[10px] font-bold text-rose-700">
                    连续两次抢满衔接
                  </span>
                </div>

                <!-- Case 2: Long Session Break (>= 30 mins) -->
                <div
                  v-else-if="seg.tailClaim.interval_prev_sec >= 1800"
                  class="my-2 flex items-center gap-2 text-[10px] font-mono text-gray-400"
                >
                  <span
                    class="flex-1 border-t border-dashed border-gray-200"
                    aria-hidden="true"
                  />
                  <span class="inline-flex items-center gap-1 px-2 py-0.5 rounded-full bg-gray-50 border border-gray-200/80 text-gray-500">
                    <Clock
                      class="w-2.5 h-2.5 shrink-0"
                      aria-hidden="true"
                    />
                    <span>相隔 {{ formatReadableDuration(seg.tailClaim.interval_prev_sec) }}</span>
                  </span>
                  <span
                    class="flex-1 border-t border-dashed border-gray-200"
                    aria-hidden="true"
                  />
                </div>

                <!-- Case 3: Rapid Click Interval (<= 10s) -->
                <div
                  v-else-if="seg.tailClaim.interval_prev_sec <= 10"
                  class="flex items-center gap-1.5 pl-4 py-0.5 text-[10px] font-mono text-amber-700"
                >
                  <span
                    class="w-px h-3.5 bg-amber-300"
                    aria-hidden="true"
                  />
                  <span class="px-1.5 py-0.2 rounded bg-amber-50 border border-amber-200/80">
                    ⚡ 间隔 {{ formatReadableDuration(seg.tailClaim.interval_prev_sec) }}
                  </span>
                </div>

                <!-- Case 4: Normal Short/Medium Interval (10s ~ 30m) -->
                <div
                  v-else
                  class="flex items-center gap-1.5 pl-4 py-0.5 text-[10px] font-mono text-gray-500"
                >
                  <span
                    class="w-px h-3.5 bg-gray-200"
                    aria-hidden="true"
                  />
                  <span>间隔 {{ formatReadableDuration(seg.tailClaim.interval_prev_sec) }}</span>
                </div>
              </template>
            </li>
          </ol>
        </div>
      </details>
    </div>
  </section>
</template>

<style scoped>
summary::-webkit-details-marker {
  display: none;
}
</style>
