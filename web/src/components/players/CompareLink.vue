<script setup lang="ts">
import { usePrivacyStore } from '@/stores/privacy.ts'
import { useRouter } from 'vue-router'

defineProps<{ pair: { left: string; right?: string } }>()
const privacy = usePrivacyStore()
const router = useRouter()
</script>

<template>
  <button
    v-if="privacy.screenshotMode"
    type="button"
    @click="router.push({ name: 'player-compare', state: { ...pair } })"
  >
    <slot />
  </button>
  <RouterLink
    v-else
    :to="{ name: 'player-compare', query: pair }"
  >
    <slot />
  </RouterLink>
</template>
