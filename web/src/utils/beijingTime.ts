const BJT_OFFSET_MS = 8 * 3600 * 1000

function pad2(n: number): string {
  return String(n).padStart(2, '0')
}

/**
 * 将 Unix 秒时间戳转为北京时间 (UTC+8) 的 `datetime-local` 输入值 (`YYYY-MM-DDTHH:mm`)，
 * 不受当前浏览器宿主操作系统时区影响。
 */
export function unixToBeijingDatetimeLocal(unixSeconds?: number | null): string {
  if (!unixSeconds || !Number.isFinite(unixSeconds) || unixSeconds <= 0) return ''
  const shifted = new Date(unixSeconds * 1000 + BJT_OFFSET_MS)
  const y = shifted.getUTCFullYear()
  const m = pad2(shifted.getUTCMonth() + 1)
  const d = pad2(shifted.getUTCDate())
  const hh = pad2(shifted.getUTCHours())
  const mm = pad2(shifted.getUTCMinutes())
  return `${y}-${m}-${d}T${hh}:${mm}`
}

/**
 * 将北京时间 `datetime-local` 字符串 (`YYYY-MM-DDTHH:mm` 或含秒) 转为带 `+08:00` 显式时区的 ISO 字符串。
 */
export function beijingDatetimeLocalToIso(localVal?: string | null): string | null {
  const clean = (localVal || '').trim()
  if (!clean) return null
  if (/[zZ]|[+-]\d{2}:\d{2}$/.test(clean)) return clean
  const withSeconds = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}$/.test(clean) ? `${clean}:00` : clean
  return `${withSeconds}+08:00`
}

/**
 * 将北京时间 `datetime-local` 字符串转为 Unix 秒时间戳。
 */
export function beijingDatetimeLocalToUnix(localVal?: string | null): number | null {
  const iso = beijingDatetimeLocalToIso(localVal)
  if (!iso) return null
  const ms = Date.parse(iso)
  return Number.isFinite(ms) ? ms / 1000 : null
}

/**
 * 将 Unix 秒格式化为清晰可读的北京时间 (`YYYY-MM-DD HH:mm` 或含秒)。
 */
export function formatBeijingTime(
  unixSeconds?: number | null,
  opts: { withYear?: boolean; withSeconds?: boolean } = {}
): string {
  if (!unixSeconds || !Number.isFinite(unixSeconds) || unixSeconds <= 0) return '-'
  const shifted = new Date(unixSeconds * 1000 + BJT_OFFSET_MS)
  const y = shifted.getUTCFullYear()
  const m = pad2(shifted.getUTCMonth() + 1)
  const d = pad2(shifted.getUTCDate())
  const hh = pad2(shifted.getUTCHours())
  const mm = pad2(shifted.getUTCMinutes())
  const ss = pad2(shifted.getUTCSeconds())
  const datePart = opts.withYear ? `${y}-${m}-${d}` : `${m}-${d}`
  const timePart = opts.withSeconds ? `${hh}:${mm}:${ss}` : `${hh}:${mm}`
  return `${datePart} ${timePart}`
}

export const drawPresets = [
  { key: 'plus15m', label: '+15m' },
  { key: 'plus25m', label: '+25m' },
  { key: 'today1601', label: '今日16:01' },
] as const

export type BeijingQuickTimePreset = typeof drawPresets[number]['key'] | 'today16' | 'tomorrow16' | 'next16'

/**
 * 计算北京时间今日或明日 16:00 的 Unix 秒时间戳。
 */
export function getBeijing16TargetUnix(kind: 'today16' | 'tomorrow16' | 'next16', nowMs = Date.now()): number {
  const shiftedNow = new Date(nowMs + BJT_OFFSET_MS)
  const y = shiftedNow.getUTCFullYear()
  const m = shiftedNow.getUTCMonth()
  const d = shiftedNow.getUTCDate()

  const today16Shifted = Date.UTC(y, m, d, 16, 0, 0)
  const tomorrow16Shifted = Date.UTC(y, m, d + 1, 16, 0, 0)

  if (kind === 'today16') {
    return (today16Shifted - BJT_OFFSET_MS) / 1000
  }
  if (kind === 'tomorrow16') {
    return (tomorrow16Shifted - BJT_OFFSET_MS) / 1000
  }
  if (today16Shifted > nowMs + BJT_OFFSET_MS) {
    return (today16Shifted - BJT_OFFSET_MS) / 1000
  }
  return (tomorrow16Shifted - BJT_OFFSET_MS) / 1000
}

/** 展示用小时数。自动到期由服务端按边界精确结算。 */
export function getHoursUntilBeijing16(kind: 'today16' | 'tomorrow16' | 'next16', baseUnixSec?: number | null): number {
  const now = baseUnixSec ?? Date.now() / 1000
  const end = getBeijing16TargetUnix(kind, now * 1000)
  const seconds = end > now ? end - now : end + 86400 - now
  return Math.max(0.0001, Math.round(seconds / 3600 * 10000) / 10000)
}

export function buildBeijingQuickPreset(preset: BeijingQuickTimePreset, nowMs = Date.now()): string {
  if (preset === 'plus15m' || preset === 'plus25m') {
    return unixToBeijingDatetimeLocal(nowMs / 1000 + (preset === 'plus15m' ? 15 : 25) * 60)
  }
  if (preset === 'today1601') {
    return unixToBeijingDatetimeLocal(getBeijing16TargetUnix('today16', nowMs) + 60)
  }
  return unixToBeijingDatetimeLocal(getBeijing16TargetUnix(preset, nowMs))
}

export function lotteryEffectiveTime(mode: string, draw: string, signup: string, now = Date.now() / 1000) {
  return mode === 'instant'
    ? Math.max(now, beijingDatetimeLocalToUnix(signup) ?? now)
    : beijingDatetimeLocalToUnix(draw) ?? now
}

/**
 * 格式化剩余秒数为 HH:MM:SS 倒计时。
 */
export function formatHmsCountdown(seconds?: number | null): string {
  if (seconds === null || seconds === undefined || !Number.isFinite(seconds) || seconds <= 0) {
    return '00:00:00'
  }
  const diff = Math.max(0, Math.floor(seconds))
  const hours = Math.floor(diff / 3600)
  const mins = Math.floor((diff % 3600) / 60)
  const secs = diff % 60
  return `${pad2(hours)}:${pad2(mins)}:${pad2(secs)}`
}

/**
 * 格式化剩余秒数为可读倒计时。
 */
export function formatRemainingCountdown(targetUnixSec: number, nowUnixSec: number): string {
  const diff = Math.max(0, Math.floor(targetUnixSec - nowUnixSec))
  if (diff <= 0) return '即将揭晓'
  const days = Math.floor(diff / 86400)
  const hours = Math.floor((diff % 86400) / 3600)
  const mins = Math.floor((diff % 3600) / 60)
  const secs = diff % 60
  if (days > 0) {
    return `${days}天 ${pad2(hours)}:${pad2(mins)}:${pad2(secs)}`
  }
  return `${pad2(hours)}:${pad2(mins)}:${pad2(secs)}`
}
