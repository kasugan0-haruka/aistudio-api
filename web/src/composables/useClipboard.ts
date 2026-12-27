import { ref, onUnmounted } from 'vue'
import { useToastStore } from '@/stores/toast.ts'

function fallbackCopyText(text: string): boolean {
  const ta = document.createElement('textarea')
  ta.value = text
  ta.setAttribute('readonly', '')
  ta.style.position = 'fixed'
  ta.style.top = '-9999px'
  ta.style.left = '-9999px'
  ta.style.opacity = '0'
  const prevFocus = document.activeElement as HTMLElement | null
  const container = prevFocus?.closest('dialog, [role="dialog"]') || document.body
  container.appendChild(ta)
  ta.focus({ preventScroll: true })
  ta.select()
  ta.setSelectionRange(0, ta.value.length)
  try {
    return document.execCommand('copy')
  } finally {
    container.removeChild(ta)
    prevFocus?.focus?.({ preventScroll: true })
  }
}

/**
 * 复制文本到剪贴板（兼容内网 HTTP 非安全上下文与抽屉/弹窗焦点环境），
 * 并在 2 秒内记录“已复制”的键；同一键重复触发时重置计时。
 */
export function useClipboard() {
  const toast = useToastStore()
  const copied = ref<string | number | null>(null)
  let timer: ReturnType<typeof setTimeout> | undefined

  onUnmounted(() => {
    clearTimeout(timer)
  })

  async function copy(text: string, key: string | number, message = '已复制到剪贴板') {
    try {
      if (window.isSecureContext && navigator.clipboard?.writeText) {
        await navigator.clipboard.writeText(text)
      } else if (!fallbackCopyText(text)) {
        throw new Error('fallback copy failed')
      }
    } catch {
      try {
        if (!fallbackCopyText(text)) throw new Error('fallback copy failed')
      } catch {
        toast.error('复制失败，浏览器可能拒绝了剪贴板权限')
        return
      }
    }
    copied.value = key
    toast.success(message)
    clearTimeout(timer)
    timer = setTimeout(() => {
      if (copied.value === key) copied.value = null
    }, 2000)
  }

  return { copied, copy }
}
