<script setup lang="ts">
import type { EvidenceSummary } from '@/types/distribution.ts'
import { usePrivacyStore } from '@/stores/privacy.ts'
defineProps<{ summary: EvidenceSummary }>()
const privacy = usePrivacyStore()
</script>

<template>
  <div
    v-if="summary && (summary.strong_peer_count || summary.suspected_peer_count || summary.pending_review_count || summary.shared_gateway_peer_count)"
    class="flex flex-wrap gap-1 text-[11px] font-medium"
    :title="privacy.screenshotMode ? undefined : summary.top_reasons.join(' · ')"
  >
    <span
      v-if="summary.strong_peer_count"
      class="bg-rose-50 text-rose-800"
    >🔴 强关联 {{ summary.strong_peer_count }}</span>
    <span
      v-if="summary.suspected_peer_count"
      class="bg-orange-50 text-orange-800"
    >🟠 疑似 {{ summary.suspected_peer_count }}</span>
    <span
      v-if="summary.pending_review_count"
      class="bg-amber-100 text-amber-900"
    >待复核 {{ summary.pending_review_count }}</span>
    <span
      v-if="summary.shared_gateway_peer_count"
      class="bg-gray-100 text-gray-600"
    >网关出口同 IP · {{ summary.shared_gateway_peer_count }} 人</span>
  </div>
</template>

<style scoped>
span { padding: 3px 6px; border-radius: 6px; }
</style>
