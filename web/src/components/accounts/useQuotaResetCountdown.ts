import { computed, onMounted, onUnmounted, ref } from 'vue'
import { useSystemStore } from '@/stores/system.ts'

export function useQuotaResetCountdown() {
  const system = useSystemStore()
  const now = ref(Date.now())
  let timer: ReturnType<typeof setInterval>

  onMounted(() => {
    timer = setInterval(() => {
      now.value = Date.now()
      const target = system.rotation?.next_reset_at
      if (target && now.value >= target * 1000) void system.fetchRotation()
    }, 15_000)
  })
  onUnmounted(() => clearInterval(timer))

  const quotaCountdown = computed(() => {
    const target = system.rotation?.next_reset_at
    const reset = system.rotation?.quota_reset
    if (!target || !reset) return '等待调度数据'
    const minutes = Math.max(0, Math.ceil((target * 1000 - now.value) / 60_000))
    const clock = [reset.hour, reset.minute].map(n => String(n).padStart(2, '0')).join(':')
    return `${reset.timezone} ${clock} · 还剩 ${Math.floor(minutes / 60)} 小时 ${minutes % 60} 分`
  })
  return { quotaCountdown }
}
