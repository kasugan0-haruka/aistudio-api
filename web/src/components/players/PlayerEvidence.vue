<script setup lang="ts">
import CompareLink from './CompareLink.vue'
import { computed } from 'vue'
import { usePrivacyStore } from '@/stores/privacy.ts'
import { formatBeijingTime as time } from '@/utils/beijingTime.ts'
import type { EvidencePeer, PlayerDetailResponse } from '@/types/distribution.ts'
import { extraFonts, fieldNames, frequency, rawValue, slotLabel, sourceName, verdicts } from './evidence.ts'
import RelationBadges from './RelationBadges.vue'
import SlotPins from './SlotPins.vue'

const props = defineProps<{ detail: PlayerDetailResponse }>()
defineEmits<{ released: [] }>()
const privacy = usePrivacyStore()
const groups = [
  ['strong', '🔴 强关联'], ['suspected', '🟠 疑似关联'], ['public_overlap', '⚪ 仅共用公网 / 机场出口'],
  ['dismissed', '⚪ 已排除误报'],
] as const
function reviewLabel(peer: EvidencePeer) {
  const verdict = peer.review?.verdict
  if (peer.pending_review) return verdict === 'false_positive' ? '排除误报后新触发 · 待复核' : '待复核'
  if (peer.dismissed) return '已排除误报'
  return verdict ? verdicts[verdict] || '已复核' : '无复核记录'
}
const peers = computed(() => new Map(
  [...props.detail.shared_ip_accounts, ...props.detail.shared_device_accounts].map(p => [p.discord_id, p])
))
const networks = {
  fixed: '固网', cgnat: 'CGNAT', cellular: '移动网络', education: '教育网', cloud: '云服务', unknown: '类型未知',
}
const checks = ['webdriver', 'headless', 'cdp', 'native_functions', 'iframe_consistent', 'worker_consistent', 'canvas_noise', 'audio_noise']
function device(fields: Record<string, unknown>) {
  const get = (key: string) => fields[key] ?? '—'
  return [
    ['显卡渲染器', get('gpu_renderer')],
    ['屏幕 · 缩放 · 刷新率', `${get('width')} × ${get('height')} · ${get('dpr')}× · ${get('refresh_rate')} Hz`],
    ['CPU · 内存', `${get('hardware_concurrency')} 线程 · ${get('device_memory')} GB`],
    ['第三方字体（排除常用）', Array.isArray(fields.fonts) ? extraFonts(fields.fonts).join('、') || '无' : '未采集'],
    ['浏览器扩展', get('extensions')], ['钱包注入', get('wallets')],
    ['防伪检测', checks.filter(k => k in fields).map(k => fieldNames[k] + ' ' + rawValue(fields[k])).join(' · ') || '未采集'],
  ] as const
}
</script>

<template>
  <section class="rounded-2xl border border-gray-200 p-4 text-xs text-gray-700 space-y-3">
    <h3 class="font-bold text-sm text-gray-900">
      身份关联与终端透视
    </h3>
    <RelationBadges :summary="detail.evidence_summary" />
    <details
      v-for="[level, title] in groups"
      :key="level"
      :open="(level === 'strong' || level === 'suspected') && !!detail.evidence_peers[level].length"
    >
      <summary>{{ title }} · {{ detail.evidence_peers[level].length }} 人</summary>
      <div class="max-h-64 overflow-auto divide-y divide-gray-100">
        <div
          v-for="peer in detail.evidence_peers[level]"
          :key="peer.player_id"
          class="py-2 space-y-1.5"
          :class="{ 'bg-gray-50 rounded-lg px-2 text-gray-600': peer.dismissed }"
        >
          <div class="flex items-center gap-2 flex-wrap">
            <strong>{{ privacy.maskPlayerName(peer.display_name || peers.get(peer.player_id)?.display_name || peer.player_id, peer.player_id) }}</strong>
            <span v-if="peer.discord_username">{{ privacy.maskDiscordUsername(peer.discord_username) }}</span>
            <span v-if="peer.display_name || peers.get(peer.player_id)?.display_name">{{ privacy.maskDiscordId(peer.player_id) }}</span>
            <span :class="peer.pending_review ? 'rounded-md bg-amber-100 px-2 py-1 font-semibold text-amber-900' : 'text-gray-500'">
              {{ reviewLabel(peer) }}
            </span>
            <CompareLink
              class="ml-auto text-brand-700 font-semibold hover:underline"
              :pair="{ left: detail.player.player_id, right: peer.player_id }"
            >
              1v1 并排比对 ↗
            </CompareLink>
          </div>
          <div class="flex flex-wrap gap-1">
            <span
              v-if="peer.dismissed"
              class="rounded-md bg-gray-200 px-2 py-1"
            >{{ peer.level === 'strong' ? '原强关联' : '原疑似关联' }}</span>
            <span
              v-for="rule in peer.rules"
              :key="rule.rule_code"
              class="px-2 py-1 rounded-md"
              :class="peer.dismissed ? 'bg-gray-100' : level === 'strong' ? 'bg-rose-50 text-rose-900' : 'bg-orange-50 text-orange-900'"
            >
              [{{ rule.rule_code }}] {{ rule.label }} · {{ frequency(rule) }}
            </span>
            <span
              v-for="ip in peer.shared_gateways"
              :key="ip"
              class="bg-gray-100 rounded-md px-2 py-1"
            >共用网关 {{ privacy.maskIp(ip) }}</span>
          </div>
          <p
            v-if="peer.dismissed && peer.review?.note && !privacy.screenshotMode"
            class="whitespace-pre-wrap break-words"
          >
            复核备注 · {{ peer.review.note }}
          </p>
        </div>
      </div>
    </details>
    <details open>
      <summary>分源网络轨迹 · {{ detail.network_profiles.length }} 条</summary>
      <div class="max-h-64 overflow-auto">
        <table
          v-if="detail.network_profiles.length"
          class="w-full text-left"
        >
          <thead class="sticky top-0 bg-white text-gray-500">
            <tr><th>来源与地址</th><th>归属与线路</th><th>站内频次 / 首末时间</th></tr>
          </thead>
          <tbody class="divide-y divide-gray-100">
            <tr
              v-for="(item, i) in detail.network_profiles"
              :key="i"
            >
              <td class="break-all">
                <strong>{{ sourceName(item.source) }}</strong>
                <div class="font-mono">
                  {{ privacy.maskIp(item.ip) }}
                </div>
                <span
                  v-if="!privacy.screenshotMode && item.ptr"
                  class="text-gray-500"
                >PTR {{ item.ptr }}</span>
              </td>
              <td>
                <div v-if="!privacy.screenshotMode">
                  {{ [item.country, item.province, item.city, item.isp].filter(Boolean).join(' ') }}
                </div>
                <span class="bg-slate-100 rounded px-1">{{ networks[item.network_type || 'unknown'] }}</span>
                <span
                  v-if="item.known_proxy"
                  class="text-indigo-700"
                > 已知代理</span>
              </td>
              <td class="whitespace-nowrap tabular-nums">
                {{ frequency(item) }}
                <div class="text-[11px] text-gray-500">
                  {{ time(item.first_at) }}<br>至 {{ time(item.last_at) }}
                </div>
              </td>
            </tr>
          </tbody>
        </table>
        <p v-else>
          尚无网络观测
        </p>
      </div>
    </details>
    <details open>
      <summary>终端与运行环境 · {{ detail.environment_snapshots.length }} 个快照</summary>
      <div class="max-h-80 overflow-auto">
        <details
          v-for="(snap,i) in detail.environment_snapshots"
          :key="snap.snapshot_id"
          :open="i === 0"
        >
          <summary>#{{ snap.snapshot_id }} · {{ sourceName(snap.source) }} · {{ time(snap.first_at) }} 至 {{ time(snap.last_at) }} · {{ snap.hits }} 次</summary>
          <p v-if="privacy.screenshotMode">
            截图模式已隐藏快照原值
          </p>
          <dl
            v-else
            class="grid grid-cols-[9rem_1fr] gap-1.5 p-2 leading-relaxed"
          >
            <template
              v-for="[key,value] in device(snap.fields)"
              :key="key"
            >
              <dt class="text-gray-500">
                {{ key }}
              </dt>
              <dd class="break-all">
                {{ rawValue(value) }}
              </dd>
            </template>
          </dl>
        </details>
        <p v-if="!detail.environment_snapshots.length">
          尚无终端快照
        </p>
      </div>
    </details>
    <details open>
      <summary>RP 留存样本 · {{ detail.rp_slots.length }} 条（含仅留存输出的请求）</summary>
      <p
        v-if="detail.pin_overflows"
        class="text-amber-800"
      >
        固定槽溢出 {{ detail.pin_overflows }} 次
      </p>
      <ol class="max-h-64 overflow-auto divide-y divide-gray-100">
        <li
          v-for="(slot,i) in detail.rp_slots"
          :key="slot.request_id"
          class="py-2 leading-relaxed break-words"
        >
          <b>#{{ i+1 }}</b> · {{ slotLabel(slot, privacy.screenshotMode) }}
          <div class="text-gray-500">
            {{ slot.message_count ?? '—' }} 条消息 · {{ slot.char_count ?? '—' }} 字 · 命中 {{ slot.hit_count }} 次 {{ slot.branch_of ? '· 分支' : '' }}
          </div>
          <SlotPins
            :pins="slot.pins"
            @released="$emit('released')"
          />
        </li>
      </ol>
      <p v-if="!detail.rp_slots.length">
        暂无留存样本
      </p>
    </details>
  </section>
</template>

<style scoped>
summary { cursor: pointer; padding: 8px; background: var(--color-gray-50); border-radius: 8px; font-weight: 600; }
th, td { padding: 8px 5px; vertical-align: top; }
p { padding: 8px; color: var(--color-gray-500); }
</style>
