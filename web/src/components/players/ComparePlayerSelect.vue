<script setup lang="ts">
import { ref, watch, computed } from 'vue'
import { distributionApi } from '@/api/distribution.ts'
import { usePrivacyStore } from '@/stores/privacy.ts'
import type { PlayerListItem } from '@/types/distribution.ts'
const props = defineProps<{ id: string; other: string; label: string }>()
defineEmits<{ select: [value: string] }>()
const privacy = usePrivacyStore()
const query = ref('')
watch(() => privacy.screenshotMode, masked => {
  if (masked) query.value = ''
}, { flush: 'sync' })
type Option = Pick<PlayerListItem, 'player_id' | 'discord_id' | 'display_name' | 'discord_username'>
const items = ref<Option[]>([])
const chosen = ref<Option>()
const status = ref('')
const options = computed(() => {
  if (!props.id || items.value.some(p => p.player_id === props.id)) return items.value
  const current = chosen.value?.player_id === props.id ? chosen.value
    : { player_id: props.id, discord_id: null, display_name: props.id, discord_username: null }
  return [current, ...items.value]
})

watch([query, () => props.id], ([q, id], _, cleanup) => {
  let active = true
  const selected = items.value.find(p => p.player_id === id)
  if (selected) chosen.value = selected
  const timer = setTimeout(async () => {
    try {
      const result = await distributionApi.listPlayers({ q: q.trim(), limit: 100 })
      if (!active) return
      items.value = result.items.map(({ player_id, discord_id, display_name, discord_username }) =>
        ({ player_id, discord_id, display_name, discord_username }))
      const match = items.value.find(p => p.player_id === id)
      if (match) chosen.value = match
      status.value = result.total > items.value.length ? '显示前 100 项，请输入关键词缩小范围' : result.total ? '' : '没有匹配账号'
    } catch {
      if (active) status.value = '搜索失败，请重新输入'
    }
  }, q ? 250 : 0)
  cleanup(() => { active = false; clearTimeout(timer) })
}, { immediate: true })
</script>

<template>
  <div class="min-w-0 flex flex-col gap-2">
    <div class="flex gap-2 items-center">
      <b class="whitespace-nowrap text-brand-800">账号 {{ label }}</b>
      <input
        v-model="query"
        type="search"
        :disabled="privacy.screenshotMode"
        autocomplete="off"
        class="min-w-0 w-full rounded-lg bg-gray-50 border border-gray-200 px-3 py-2"
        placeholder="搜索昵称、UID、Key、IP 或终端特征"
      >
    </div>
    <select
      :value="id"
      :aria-label="'选择账号 ' + label"
      class="w-full rounded-lg border border-gray-200 p-2 font-semibold"
      @change="$emit('select', ($event.target as HTMLSelectElement).value)"
    >
      <option
        value=""
        disabled
      >
        选择账号 {{ label }}
      </option>
      <option
        v-for="p in options"
        :key="p.player_id"
        :value="p.player_id"
        :disabled="p.player_id === other"
      >
        {{ privacy.maskPlayerName(p.display_name, p.discord_id || p.player_id) }} {{ privacy.maskDiscordUsername(p.discord_username) }}
        {{ !privacy.screenshotMode && p.display_name !== p.player_id ? ' · ' + privacy.maskDiscordId(p.player_id) : '' }}
      </option>
    </select>
    <span
      v-if="status"
      class="text-gray-500"
    >{{ status }}</span>
  </div>
</template>
