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

export type BeijingQuickTimePreset =
  | 'plus30m'
  | 'plus1h'
  | 'today16'
  | 'tomorrow16'
  | 'next16'
  | 'tonight20'
  | 'tomorrow12'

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
  // next16: 若距今日 16:00 尚余 > 5 分钟则取今日 16:00，否则取明日 16:00
  if (today16Shifted > nowMs + BJT_OFFSET_MS + 5 * 60_000) {
    return (today16Shifted - BJT_OFFSET_MS) / 1000
  }
  return (tomorrow16Shifted - BJT_OFFSET_MS) / 1000
}

/**
 * 计算距离北京时间今日或明日 16:00 的小时数（保留 1 位小数，最少 0.5 小时）。
 */
export function getHoursUntilBeijing16(kind: 'today16' | 'tomorrow16' | 'next16', baseUnixSec?: number | null): number {
  const refMs = baseUnixSec && baseUnixSec > 0 ? baseUnixSec * 1000 : Date.now()
  let targetSec = getBeijing16TargetUnix(kind, refMs)
  if (targetSec <= refMs / 1000 + 600) {
    targetSec = getBeijing16TargetUnix('tomorrow16', refMs)
  }
  const hours = (targetSec - refMs / 1000) / 3600
  return Math.max(0.5, Math.round(hours * 10) / 10)
}

/**
 * 生成常用快捷开奖/到期时间的北京时间 `datetime-local` 值（仅用于表单快捷填充，绝不自动提交）。
 */
export function buildBeijingQuickPreset(
  preset: BeijingQuickTimePreset,
  nowMs = Date.now()
): string {
  if (preset === 'plus30m') {
    return unixToBeijingDatetimeLocal((nowMs + 30 * 60_000) / 1000)
  }
  if (preset === 'plus1h') {
    return unixToBeijingDatetimeLocal((nowMs + 60 * 60_000) / 1000)
  }
  if (preset === 'today16' || preset === 'tomorrow16' || preset === 'next16') {
    return unixToBeijingDatetimeLocal(getBeijing16TargetUnix(preset, nowMs))
  }

  const shiftedNow = new Date(nowMs + BJT_OFFSET_MS)
  const y = shiftedNow.getUTCFullYear()
  const m = shiftedNow.getUTCMonth()
  const d = shiftedNow.getUTCDate()

  if (preset === 'tonight20') {
    let targetShifted = Date.UTC(y, m, d, 20, 0, 0)
    if (targetShifted <= nowMs + BJT_OFFSET_MS + 60_000) {
      targetShifted += 86400_000
    }
    return unixToBeijingDatetimeLocal((targetShifted - BJT_OFFSET_MS) / 1000)
  }

  // tomorrow12
  const tomorrowShifted = Date.UTC(y, m, d + 1, 12, 0, 0)
  return unixToBeijingDatetimeLocal((tomorrowShifted - BJT_OFFSET_MS) / 1000)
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
