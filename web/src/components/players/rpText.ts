import type { HitKind, RpComparison, RpLocation, RpPayload, Side } from '@/types/distribution.ts'

export const labels: Record<string, string> = {
  gateway_echo: '网关回复文本复用',
  static_overlap: '静态卡面 / 公版预设重叠',
  modified: '局部改写 / Swipe 分支',
  single_side: '单侧独有轮次',
}

export const tones: Record<string, string> = {
  gateway_echo: 'bg-emerald-200 text-emerald-950',
  static_overlap: 'bg-slate-200 text-slate-800',
  modified: 'bg-amber-200 text-amber-950',
  single_side: 'bg-violet-100 text-violet-900',
}

export const blockNames: Record<number, string> = {
  210: '网关生成指纹',
}

function record(value: unknown): value is Record<string, unknown> {
  return !!value && typeof value === 'object' && !Array.isArray(value)
}

function thought(value: Record<string, unknown>) {
  // Empty collections are false in Python.
  return [value.thought, value.is_thought, value.isThought].some(flag =>
    Array.isArray(flag) ? flag.length > 0 : record(flag) ? Object.keys(flag).length > 0 : Boolean(flag))
}

// JS defaults to UTF-16 ordering. Python sorts Unicode code points, even for keys.
function compareKeys(a: string, b: string) {
  const x = Array.from(a), y = Array.from(b)
  for (let i = 0; i < Math.min(x.length, y.length); i++) {
    const diff = x[i].codePointAt(0)! - y[i].codePointAt(0)!
    if (diff) return diff
  }
  return x.length - y.length
}

function leaves(value: unknown): string {
  if (typeof value === 'string') return value
  if (Array.isArray(value)) return value.map(leaves).filter(Boolean).join('\n')
  if (!record(value)) return ''
  return Object.keys(value).sort(compareKeys).map(k => leaves(value[k])).filter(Boolean).join('\n')
}

function argumentsText(value: unknown): string {
  if (typeof value !== 'string') return leaves(value)
  try { return leaves(JSON.parse(value)) } catch { return value }
}

// Keep flattened messages and code-point offsets in sync with evidence/text.py.
function content(value: unknown): string {
  if (typeof value === 'string') return value
  if (Array.isArray(value)) return value.map(content).filter(Boolean).join('\n')
  if (!record(value) || thought(value)) return ''
  const unpack = value.role === 'tool' ? argumentsText : content
  const parts = [unpack(value.text), unpack(value.content), content(value.parts)]
  if (Array.isArray(value.tool_calls)) {
    for (const item of value.tool_calls) {
      if (!record(item) || thought(item)) continue
      const fn = item.function
      if (record(fn) && !thought(fn)) parts.push(argumentsText(fn.arguments))
    }
  }
  for (const key of ['functionCall', 'function_call', 'functionResponse', 'function_response']) {
    const obj = value[key]
    if (!record(obj) || thought(obj)) continue
    parts.push(argumentsText(key === 'functionCall' || key === 'function_call'
      ? obj.args ?? obj.arguments
      : obj.response ?? obj.content ?? obj.output))
  }
  return parts.filter(Boolean).join('\n')
}

export function message(payload: RpPayload, index: number) {
  const body = payload.request_payload ?? {}
  if (index === -2) return { role: 'assistant [网关已送达输出]', text: payload.out_text }
  if (index === -1) return { role: 'system [系统指令]', text: content(body.systemInstruction ?? body.system_instruction) }
  const rows = body.messages ?? body.contents
  const item = Array.isArray(rows) ? rows[index] : undefined
  const role = record(item) ? String(item.role ?? 'user') : '未知角色'
  return { role: (role === 'model' ? 'assistant' : role) + ' · #' + index, text: content(item) }
}

export interface Hit extends RpLocation {
  block: number
  side: Side
  kind: HitKind
  row: number
}

export function hitIndex(data: RpComparison) {
  const hits: Hit[] = []
  const rows = data.alignment.map(() => ({ left: [] as Hit[], right: [] as Hit[] }))
  const blocks = data.intervals.map(() => [] as Hit[])
  for (const side of ['left','right'] as const) {
    const positions = new Map(data.alignment.map((pair, i) => [pair[side], i]))
    data.intervals.forEach((interval, block) => {
      for (const loc of interval[side]) {
        const row = positions.get(loc.message_index)
        if (row == null || loc.end <= loc.start) continue
        const hit = { ...loc, block, side, row, kind: interval.classification }
        rows[row][side].push(hit)
        hits.push(hit)
        blocks[block].push(hit)
      }
    })
  }
  hits.sort((a,b) => a.row - b.row || a.start - b.start || a.side.localeCompare(b.side) || b.end - a.end)
  return { rows, hits, blocks }
}

// Long common prefixes/suffixes cost linear time. Cap the LCS matrix per turn,
// falling back to lines for large presets, then a single changed middle.
export function differences(left: string, right: string) {
  const a = Array.from(left)
  const b = Array.from(right)
  const changes = { left: new Uint8Array(a.length), right: new Uint8Array(b.length) }
  let start = 0, endA = a.length, endB = b.length
  while (start < endA && a[start] === b[start]) start++
  while (endA > start && endB > start && a[endA - 1] === b[endB - 1]) { endA--; endB-- }
  changes.left.fill(1, start, endA)
  changes.right.fill(1, start, endB)
  if (start === endA || start === endB) return changes
  const tokens = (chars: string[], end: number, lines: boolean) =>
    chars.slice(start,end).join('').match(lines ? /[^\n]*\n|[^\n]+/gu : /[a-zA-Z0-9_]+|\s+|./gu) ?? []
  let x = tokens(a, endA, false), y = tokens(b, endB, false)
  const limit = 300000
  if ((x.length+1)*(y.length+1) > limit) {
    x = tokens(a, endA, true)
    y = tokens(b, endB, true)
    if ((x.length+1)*(y.length+1) > limit) return changes
  }
  const width = y.length + 1
  const dp = new Uint32Array((x.length + 1) * width)
  for (let i = x.length - 1; i >= 0; i--) {
    for (let j = y.length - 1; j >= 0; j--) {
      const k = i * width + j
      dp[k] = x[i] === y[j] ? 1 + dp[k+width+1] : Math.max(dp[k+width], dp[k+1])
    }
  }
  let i = 0, j = 0, p = start, q = start
  while (i < x.length && j < y.length) {
    const k = i * width + j
    if (x[i] === y[j]) {
      const length = Array.from(x[i]).length
      changes.left.fill(0,p,p+length)
      changes.right.fill(0,q,q+length)
      p += length
      q += length
      i++
      j++
    } else if (dp[k+width] >= dp[k+1]) p += Array.from(x[i++]).length
    else q += Array.from(y[j++]).length
  }
  return changes
}

const kinds: HitKind[] = ['static_overlap', 'gateway_echo']
export function segments(chars: string[], offset: number, hits: Hit[], diff?: Uint8Array, focus?: Hit) {
  const marks = new Uint8Array(chars.length)
  for (const h of hits) {
    const rank = kinds.indexOf(h.kind) + 1
    const end = Math.min(chars.length, h.end - offset)
    for (let i = Math.max(0,h.start-offset); i < end; i++) marks[i] = Math.max(marks[i],rank)
  }
  function style(i: number) {
    const pos = i + offset
    const active = !!focus && focus.start <= pos && pos < focus.end
    const kind = active ? focus.kind : kinds[marks[i]-1]
    const changed = !!diff?.[pos]
    return {
      active, kind, changed,
      color: kind ? tones[kind] : changed ? tones.modified : '',
    }
  }
  const parts = []
  for (let i=0; i<chars.length;) {
    const part = style(i)
    let j = i+1
    while (j < chars.length) {
      const next = style(j)
      if (next.active !== part.active || next.kind !== part.kind || next.changed !== part.changed) break
      j++
    }
    parts.push({ ...part, text: chars.slice(i,j).join('') })
    i=j
  }
  return parts
}
