/**
 * 将完整模型名压缩为高辨识度简称（用于紧凑胶囊、焦点切换条与玩家可用摘要）。
 */
export function shortModelTag(model?: string | null): string {
  const raw = (model || '').trim()
  if (!raw) return '-'
  if (raw === '*') return '全模型'
  const lower = raw.toLowerCase()
  if (lower === 'ge/*' || lower === 'ge') return 'GE'
  if (lower.startsWith('ge/')) {
    const sub = raw.slice(3)
    if (sub.includes('2.5-pro')) return 'GE·2.5P'
    if (sub.includes('2.5-flash')) return 'GE·2.5F'
    if (sub.includes('3.1-pro')) return 'GE·3.1P'
    return `GE·${sub.replace(/^gemini-/i, '').slice(0, 10)}`
  }
  if (lower.includes('4-carbon') || lower === '*carbon*') return '4C'
  if (lower.includes('4-neon') || lower === '*neon*') return '4N'
  if (lower.includes('4-hydrogen') || lower === '*hydrogen*') return '4H'
  if (lower.includes('helium')) return 'Helium'
  if (lower.includes('3.1-pro')) return '3.1-Pro'
  if (lower.includes('3.8-flash')) return '3.8-Flash'
  if (lower.includes('3.6-flash')) return '3.6-Flash'
  if (lower.includes('3.5-flash-lite')) return '3.5-Lite'
  if (lower.includes('3.1-flash-lite')) return '3.1-Lite'
  if (lower.includes('3-flash')) return '3-Flash'
  if (lower.includes('4-argon')) return 'Argon'
  return raw.replace(/^gemini-/i, '')
}

/**
 * 格式化大规模物理 Token（万 / 亿），适合高信息密度算力表展示。
 */
export function formatLargeTokens(tokens?: number | null): string {
  if (tokens === null || tokens === undefined || !Number.isFinite(tokens)) return '—'
  const abs = Math.abs(tokens)
  if (abs >= 100_000_000) {
    const yi = tokens / 100_000_000
    return `${yi >= 10 ? yi.toFixed(1) : yi.toFixed(2)} 亿`
  }
  if (abs >= 10_000) {
    const wan = tokens / 10_000
    return `${wan >= 100 ? Math.round(wan) : wan.toFixed(1)} 万`
  }
  return Math.round(tokens).toLocaleString()
}
