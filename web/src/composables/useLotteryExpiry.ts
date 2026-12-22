import { ref, watch } from 'vue'
import { getHoursUntilBeijing16, lotteryEffectiveTime } from '@/utils/beijingTime.ts'

export function useLotteryExpiry(form: {
  mode: string
  drawAtLocal: string
  signupStartLocal: string
  rewardKeyTtlHours: number
}) {
  const automatic = ref(true)
  function align(kind: 'next16' | 'tomorrow16' = 'next16') {
    automatic.value = kind === 'next16'
    const effective = lotteryEffectiveTime(form.mode, form.drawAtLocal, form.signupStartLocal)
    form.rewardKeyTtlHours = getHoursUntilBeijing16(kind, effective)
  }
  function fixed(hours: number) {
    automatic.value = false
    form.rewardKeyTtlHours = hours
  }
  watch(() => [form.mode, form.drawAtLocal, form.signupStartLocal], () => {
    if (automatic.value) align()
  }, { immediate: true })
  return { automatic, align, fixed }
}
