<script setup lang="ts">
import CompareLink from './CompareLink.vue'
import { usePrivacyStore } from '@/stores/privacy.ts'
import type { LotteryEntry } from '@/types/distribution.ts'

const props = defineProps<{ entry: LotteryEntry; entries: LotteryEntry[] }>()
const privacy = usePrivacyStore()

function name(peer: NonNullable<LotteryEntry['pool_evidence_peers']>[number]) {
  const fallback = props.entries.find(item => item.discord_id === peer.player_id)
  const display = peer.display_name || fallback?.display_name
  if (privacy.screenshotMode) return privacy.maskPlayerName(display, peer.player_id)
  return [display, privacy.maskDiscordUsername(peer.discord_username || fallback?.username)].filter(Boolean).join(' ') || peer.player_id
}
</script>

<template>
  <div
    v-if="entry.pool_evidence_peers?.length"
    class="mt-1.5 flex flex-wrap gap-1"
  >
    <CompareLink
      v-for="peer in entry.pool_evidence_peers"
      :key="peer.player_id"
      :pair="{ left: entry.discord_id, right: peer.player_id }"
      class="rounded-lg px-2 py-1 text-[11px] font-semibold hover:underline"
      :class="peer.dismissed ? 'bg-gray-100 text-gray-600' : peer.level === 'strong' ? 'bg-rose-100 text-rose-900' : 'bg-orange-100 text-orange-900'"
    >
      {{ peer.dismissed ? '已排除误报' : peer.level === 'strong' ? '🔴 同池强关联' : '🟠 同池疑似' }}
      <span v-if="peer.pending_review && peer.review?.verdict === 'false_positive'">排除误报后新触发 · 待复核</span>
      {{ name(peer) }} [{{ peer.rule_codes.join(' / ') }}] ↗
    </CompareLink>
  </div>
</template>
