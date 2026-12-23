import { defineStore } from 'pinia'
import { ref } from 'vue'

export interface ToastItem {
  id: number
  message: string
  type: 'info' | 'success' | 'warning' | 'error'
  duration?: number
}

const MAX_VISIBLE_TOASTS = 5

export const useToastStore = defineStore('toast', () => {
  const toasts = ref<ToastItem[]>([])
  const timers = new Map<number, ReturnType<typeof setTimeout>>()
  let counter = 0

  function scheduleRemoval(id: number, duration: number) {
    const prev = timers.get(id)
    if (prev) clearTimeout(prev)
    if (duration > 0) {
      timers.set(
        id,
        setTimeout(() => {
          remove(id)
        }, duration)
      )
    }
  }

  function show(message: string, type: ToastItem['type'] = 'info', duration = 3000) {
    // 合并屏幕上已有的同类型同文案提示，避免连点时刷出整屏重复红框
    const existing = toasts.value.find((t) => t.type === type && t.message === message)
    if (existing) {
      scheduleRemoval(existing.id, duration)
      return
    }

    while (toasts.value.length >= MAX_VISIBLE_TOASTS) {
      const oldest = toasts.value[0]
      if (!oldest) break
      remove(oldest.id)
    }

    const id = ++counter
    toasts.value.push({ id, message, type, duration })
    scheduleRemoval(id, duration)
  }

  function success(message: string, duration = 3000) {
    show(message, 'success', duration)
  }

  function error(message: string, duration = 4500) {
    show(message, 'error', duration)
  }

  function warning(message: string, duration = 3500) {
    show(message, 'warning', duration)
  }

  function info(message: string, duration = 3000) {
    show(message, 'info', duration)
  }

  function remove(id: number) {
    const timer = timers.get(id)
    if (timer) {
      clearTimeout(timer)
      timers.delete(id)
    }
    const idx = toasts.value.findIndex((t) => t.id === id)
    if (idx !== -1) {
      toasts.value.splice(idx, 1)
    }
  }

  return {
    toasts,
    show,
    success,
    error,
    warning,
    info,
    remove,
  }
})
