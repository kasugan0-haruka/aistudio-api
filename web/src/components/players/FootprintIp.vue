<script setup lang="ts">
import { usePrivacyStore } from '@/stores/privacy.ts'

defineProps<{
  ip: string | null
  country: string
  source?: string
}>()

const privacy = usePrivacyStore()
const sources: Record<string, string> = {
  pre_auth: '登录前',
  oauth_callback: 'OAuth',
  lottery_join: '报名',
  redeem: '兑码',
  claim_status: '门户',
  api_call: 'API调用',
}
</script>

<template>
  <span class="inline-flex max-w-full flex-wrap items-center gap-1.5 align-middle">
    <span class="font-mono break-all text-gray-800">{{ privacy.maskIp(ip) }}</span>
    <span
      v-if="country"
      class="rounded px-1.5 py-0.5 text-[10px] font-bold tracking-wide"
      :class="country === 'CN' ? 'bg-rose-100 text-rose-800' : 'bg-sky-100 text-sky-800'"
    >{{ country }}</span>
    <span
      v-if="source"
      class="text-[11px] text-gray-500"
    >{{ sources[source] || '其他' }}</span>
  </span>
</template>
