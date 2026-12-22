import type { AvailableModelItem } from '@/types/distribution.ts'

export function baseModels(items: AvailableModelItem[] = []) {
  const models = new Map<string, AvailableModelItem>()
  for (const item of items) {
    const id = (item.bare_id || item.id).trim().replace(/^models\//, '')
      .replace(/[(（]不支持工具调用[)）]$/, '').trim()
      .replace(/(?:-(?:流式|假流式|抗截断|stream|fake|nt)|[:-](?:none|minimal|low|medium|high|xhigh))+$/i, '')
    if (id && !models.has(id)) models.set(id, { ...item, id, bare_id: id, display_name: id })
  }
  return [...models.values()]
}

export function rewardModels(models: string[], quotas: Record<string, number> = {}) {
  return models.length ? models : Object.keys(quotas).filter(name => name.trim() && Number.isInteger(quotas[name]) && quotas[name] > 0)
}
