import { defineStore } from 'pinia'
import { ref, watch } from 'vue'

const STORAGE_KEY = 'asp_screenshot_privacy_mode'

function readInitialPrivacyState(): boolean {
  if (typeof window === 'undefined') return false
  try {
    return localStorage.getItem(STORAGE_KEY) === '1'
  } catch {
    return false
  }
}

/**
 * FNV-1a 32-bit 稳定确定性哈希 -> 4 位大写十六进制（如 7F3A），
 * 同一玩家昵称或 Discord ID 在全站任意页面始终映射为完全一致的代号。
 */
export function stableHexHash4(seed: string): string {
  const clean = seed.trim().toLowerCase()
  let h = 0x811c9dc5
  for (let i = 0; i < clean.length; i++) {
    h ^= clean.charCodeAt(i)
    h = Math.imul(h, 0x01000193)
  }
  const hex = ((h >>> 0) & 0xffff).toString(16).toUpperCase()
  return hex.padStart(4, '0')
}

export const usePrivacyStore = defineStore('privacy', () => {
  const screenshotMode = ref<boolean>(readInitialPrivacyState())

  // 账号 ID / 原始名称 -> 稳定 PG-01..NN 编号映射表
  const accountSlotRegistry = ref<Record<string, string>>({})

  watch(screenshotMode, (val) => {
    try {
      if (val) {
        localStorage.setItem(STORAGE_KEY, '1')
      } else {
        localStorage.removeItem(STORAGE_KEY)
      }
    } catch {
      // ignore storage quota errors
    }
  })

  function toggleScreenshotMode() {
    screenshotMode.value = !screenshotMode.value
  }

  /**
   * 由容量引擎或账号列表同步注册账号顺序，确保任意处 PG 账号均稳定显示为 PG-01..07。
   */
  function registerAccountsOrder(
    items: Array<{ id?: string | null; name?: string | null; email?: string | null }>
  ) {
    const next: Record<string, string> = { ...accountSlotRegistry.value }
    items.forEach((item, idx) => {
      const code = `PG-${String(idx + 1).padStart(2, '0')}`
      if (item.id) next[item.id] = code
      if (item.name) next[item.name] = code
      if (item.email) next[item.email] = code
    })
    accountSlotRegistry.value = next
  }

  /**
   * 玩家昵称脱敏：开启截图模式后统一显示为 `玩家·7F3A`。
   */
  function maskPlayerName(displayName?: string | null, discordIdOrKey?: string | null): string {
    const rawName = (displayName || '').trim()
    if (!screenshotMode.value) {
      return rawName || (discordIdOrKey ? `玩家(${discordIdOrKey.slice(-4)})` : '匿名调用方')
    }
    if (!rawName && !discordIdOrKey) return '玩家·ANON'
    if (rawName === '-' || rawName === 'system') return rawName
    const seed = (discordIdOrKey || rawName).trim()
    return `玩家·${stableHexHash4(seed)}`
  }

  /**
   * Discord 用户名 (@handle) 脱敏。
   */
  function maskDiscordUsername(username?: string | null): string {
    if (!username) return ''
    if (!screenshotMode.value) return `@${username.replace(/^@/, '')}`
    return '@••••'
  }

  /**
   * Discord UID 脱敏：截图模式下完全隐藏。
   */
  function maskDiscordId(discordId?: string | null): string {
    if (!discordId) return ''
    if (!screenshotMode.value) return discordId
    return 'UID·已隐藏'
  }

  function maskIp(ip?: string | null): string {
    if (!ip || ip === 'unknown') return '—'
    return screenshotMode.value ? `IP·${stableHexHash4(ip)}` : ip
  }

  function maskDeviceId(deviceId: string): string {
    return screenshotMode.value ? `设备·${stableHexHash4(deviceId)}` : deviceId
  }

  /**
   * API Key / 掩码 Key 脱敏：截图模式下隐藏尾号与前缀。
   */
  function maskKey(keyOrMasked?: string | null, suffix?: string | null): string {
    if (screenshotMode.value) {
      return 'sk-••••-HIDDEN'
    }
    if (keyOrMasked) {
      if (keyOrMasked.includes('••')) return keyOrMasked
      if (keyOrMasked.length <= 12) return `${keyOrMasked.slice(0, 4)}••••`
      return `${keyOrMasked.slice(0, 8)}••••${keyOrMasked.slice(-4)}`
    }
    if (suffix) {
      return `sk-••••${suffix}`
    }
    return '-'
  }

  /**
   * Google 账号名称/邮箱脱敏：截图模式下统一显示为 PG-01..07（GE 渠道显示为 GE-8800）。
   */
  function maskAccountName(
    nameOrEmail?: string | null,
    indexHint?: number | null,
    accountId?: string | null,
    channel?: string | null
  ): string {
    if ((channel || '').toLowerCase() === 'ge') {
      return nameOrEmail && !screenshotMode.value ? nameOrEmail : 'GE-共享池'
    }
    if (channel === 'ext' && screenshotMode.value) return '外部-' + stableHexHash4(accountId || '')
    const raw = (nameOrEmail || accountId || '').trim()
    if (!raw) return '-'

    if (!screenshotMode.value) {
      return raw
    }

    return resolveSafeAccountAlias(nameOrEmail, indexHint, accountId)
  }

  /**
   * 始终返回不含真实邮箱的 PG 号位代号（用于脱敏排障卡对外发送，即使未开截图模式也不泄露主理人 Google 邮箱！）。
   */
  function resolveSafeAccountAlias(
    nameOrEmail?: string | null,
    indexHint?: number | null,
    accountId?: string | null
  ): string {
    const raw = (nameOrEmail || '').trim()
    if (/^PG[-_#]?\d+$/i.test(raw)) {
      const num = raw.replace(/\D+/g, '')
      return `PG-${num.padStart(2, '0')}`
    }
    if (accountId && accountSlotRegistry.value[accountId]) {
      return accountSlotRegistry.value[accountId]
    }
    if (raw && accountSlotRegistry.value[raw]) {
      return accountSlotRegistry.value[raw]
    }
    if (indexHint !== undefined && indexHint !== null && indexHint >= 0) {
      return `PG-${String(indexHint + 1).padStart(2, '0')}`
    }
    if (accountId) {
      const m = accountId.match(/(\d+)$/)
      if (m) {
        return `PG-${m[1].padStart(2, '0')}`
      }
    }
    const hashNum = (parseInt(stableHexHash4(accountId || raw || '0'), 16) % 7) + 1
    return `PG-${String(hashNum).padStart(2, '0')}`
  }

  /**
   * 出站代理地址脱敏：截图模式下隐藏 IP / 端口 / 凭据。
   */
  function maskProxy(proxy?: string | null): string {
    const raw = (proxy || '').trim()
    if (!raw) return ''
    if (!screenshotMode.value) return raw
    return '代理已隐藏'
  }

  /**
   * 对自由诊断文本/告警文案执行隐私清洗（抹除邮箱、sk-密钥、代理 URL 与 17~20 位 Discord ID）。
   */
  function sanitizeText(text?: string | null): string {
    if (!text) return ''
    let out = text
    // 始终清洗明文 sk- 密钥
    out = out.replace(/\bsk-[A-Za-z0-9_-]{8,}\b/g, 'sk-••••-HIDDEN')
    if (!screenshotMode.value) return out

    // 清洗邮箱
    out = out.replace(/[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}/g, (email) =>
      resolveSafeAccountAlias(email)
    )
    // 清洗 http/socks 代理地址
    out = out.replace(/\b(?:https?|socks5h?):\/\/[^\s)'"]+/gi, '[代理已隐藏]')
    // 清洗 Discord Snowflake ID
    out = out.replace(/\b\d{17,20}\b/g, (uid) => `玩家·${stableHexHash4(uid)}`)
    return out
  }

  return {
    screenshotMode,
    accountSlotRegistry,
    toggleScreenshotMode,
    registerAccountsOrder,
    maskPlayerName,
    maskDiscordUsername,
    maskDiscordId,
    maskIp,
    maskDeviceId,
    maskKey,
    maskAccountName,
    resolveSafeAccountAlias,
    maskProxy,
    sanitizeText,
  }
})
