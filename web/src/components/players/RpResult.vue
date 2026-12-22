<script setup lang="ts">
import { computed, nextTick, ref } from 'vue'
import type { RpComparison } from '@/types/distribution.ts'
import { frequency, sideLabel, sides } from './evidence.ts'
import { blockNames, differences, hitIndex, labels, message, tones, type Hit } from './rpText.ts'
import RpTextPage from './RpTextPage.vue'

const props = defineProps<{ payload: RpComparison }>()
const tabs = ['逻辑对话轮次对齐', '字符级命中与差异', '完整脱敏原文', '块级稀有度清单']
const mode = ref(0)
const page = ref(0)
const blockPage = ref(0)
const selected = ref(-1)
const root = ref<HTMLElement>()
const size = 20
const blockSize = 60
const index = computed(() => hitIndex(props.payload))
const focus = computed(() => index.value.hits[selected.value])
const turns = computed(() => {
  const start = page.value * size
  return props.payload.alignment.slice(start,start+size).map((row,i) => {
    const left = row.left == null ? null : message(props.payload.left,row.left)
    const right = row.right == null ? null : message(props.payload.right,row.right)
    const diff = mode.value === 1 && left && right && left.text !== right.text
      ? differences(left.text, right.text) : undefined
    return { number: start+i, left, right, diff, kind: row.classification }
  })
})
const blocks = computed(() => props.payload.intervals
  .map((interval,i) => ({ interval, i, locations: index.value.blocks[i] }))
  .sort((a,b) => a.interval.k - b.interval.k || a.interval.kind - b.interval.kind))
const raw = computed(() => ({
  left: JSON.stringify(props.payload.left.request_payload, null, 2),
  right: JSON.stringify(props.payload.right.request_payload, null, 2),
}))

async function jump(hit?: Hit) {
  if (!hit) return
  mode.value = 1
  selected.value = index.value.hits.indexOf(hit)
  page.value = Math.floor(hit.row / size)
  await nextTick()
  root.value?.querySelector('[data-focus]')?.scrollIntoView({ block: 'center', inline: 'nearest' })
}
function move(delta: number) {
  const hits = index.value.hits
  const base = selected.value < 0 && delta < 0 ? 0 : selected.value
  void jump(hits[(base+delta+hits.length)%hits.length])
}
</script>

<template>
  <div
    ref="root"
    class="space-y-3"
  >
    <div class="flex flex-wrap gap-1 rounded-xl bg-gray-100 p-1">
      <button
        v-for="(label,i) in tabs"
        :key="label"
        class="flex-1 whitespace-nowrap px-3 py-2 rounded-lg cursor-pointer"
        :class="mode===i ? 'bg-white text-brand-800 font-bold shadow-xs' : 'text-gray-600'"
        @click="mode=i"
      >
        {{ label }}
      </button>
    </div>
    <template
      v-for="side in sides"
      :key="side"
    >
      <p
        v-if="!payload[side].request_payload"
        class="text-amber-900 rounded-xl p-3 bg-amber-50"
      >
        账号 {{ sideLabel[side] }} · 输入请求已滚动淘汰，以下为保留 30 天的网关真实已送达输出原文
      </p>
    </template>
    <template v-if="mode < 2">
      <div class="sticky top-0 z-10 bg-white border-b border-gray-100 py-2 flex flex-wrap items-center gap-2">
        <template v-if="mode===1">
          <button
            class="nav"
            :disabled="!index.hits.length"
            @click="move(-1)"
          >
            上一处命中
          </button>
          <b>{{ selected+1 }} / {{ index.hits.length }}</b>
          <button
            class="nav"
            :disabled="!index.hits.length"
            @click="move(1)"
          >
            下一处命中
          </button>
          <span class="text-amber-800">橙色下划线表示差异</span>
          <span
            v-if="focus"
            class="rounded px-2 py-1"
            :class="tones[focus.kind]"
          >{{ sideLabel[focus.side] }} · {{ labels[focus.kind] }} · {{ frequency(payload.intervals[focus.block]) }}</span>
        </template>
        <div class="ml-auto flex gap-2 items-center">
          <button
            v-if="payload.alignment.length > size"
            class="nav"
            :disabled="!page"
            @click="page--; selected=-1"
          >
            前 20 轮
          </button>
          <span>{{ payload.alignment.length ? page*size+1 : 0 }}–{{ page*size+turns.length }} / {{ payload.alignment.length }} 轮</span>
          <button
            v-if="payload.alignment.length > size"
            class="nav"
            :disabled="(page+1)*size >= payload.alignment.length"
            @click="page++; selected=-1"
          >
            后 20 轮
          </button>
        </div>
      </div>
      <div
        v-for="turn in turns"
        :key="turn.number"
        class="rounded-xl border border-gray-200 overflow-hidden"
      >
        <div class="flex gap-2 items-center bg-gray-50 p-2">
          <span class="text-gray-500">第 {{ turn.number+1 }} 轮</span>
          <strong
            :class="tones[turn.kind]"
            class="rounded-md px-2 py-1"
          >{{ labels[turn.kind] }}</strong>
        </div>
        <div class="grid grid-cols-2 divide-x divide-gray-200">
          <div
            v-for="side in sides"
            :key="side"
            class="min-w-0 p-3"
          >
            <template v-if="turn[side]">
              <div class="text-gray-500 break-all mb-1 font-semibold">
                {{ sideLabel[side] }} · {{ turn[side].role }}
              </div>
              <RpTextPage
                :text="turn[side].text"
                :diff="turn.diff?.[side]"
                :hits="mode === 1 ? index.rows[turn.number][side] : undefined"
                :focus="mode===1 && focus?.row===turn.number && focus.side===side ? focus : undefined"
              />
            </template>
            <span
              v-else
              class="text-gray-400"
            >此侧无对应消息</span>
          </div>
        </div>
      </div>
      <p
        v-if="!turns.length"
        class="text-gray-500"
      >
        未提取到可对齐的消息，请查看完整脱敏原文。
      </p>
    </template>
    <div
      v-else-if="mode===2"
      class="grid grid-cols-2 gap-3"
    >
      <div
        v-for="side in sides"
        :key="side"
        class="min-w-0 space-y-2"
      >
        <h3 class="font-bold">
          账号 {{ sideLabel[side] }} · 请求体
        </h3>
        <RpTextPage
          v-if="payload[side].request_payload"
          class="bg-gray-50 p-2 rounded-xl"
          :text="raw[side]"
        />
        <p v-else>
          请求已淘汰
        </p>
        <h3 class="font-bold">
          网关已送达输出 · 标记 {{ payload[side].out_flags }}
        </h3>
        <RpTextPage
          class="bg-teal-50/50 p-2 rounded-xl"
          :text="payload[side].out_text || '没有保留的输出原文'"
        />
      </div>
    </div>
    <div
      v-else
      class="overflow-auto"
    >
      <div class="flex items-center gap-2 mb-2">
        <b>{{ blocks.length }} 个命中块 · 按站内人数升序</b>
        <button
          class="nav"
          :disabled="!blockPage"
          @click="blockPage--"
        >
          上一页
        </button>
        {{ blockPage+1 }} / {{ Math.max(1,Math.ceil(blocks.length/blockSize)) }}
        <button
          class="nav"
          :disabled="(blockPage+1)*blockSize >= blocks.length"
          @click="blockPage++"
        >
          下一页
        </button>
      </div>
      <table class="w-full text-left min-w-[580px]">
        <thead class="bg-gray-50">
          <tr><th>文本块</th><th>分类</th><th>站内频次</th><th>定位轮次</th></tr>
        </thead>
        <tbody class="divide-y divide-gray-100">
          <tr
            v-for="{ interval, i, locations } in blocks.slice(blockPage*blockSize,(blockPage+1)*blockSize)"
            :key="i"
          >
            <td>{{ blockNames[interval.kind] || '文本块' }} #{{ i+1 }}</td>
            <td>
              <span
                class="rounded px-2 py-1"
                :class="tones[interval.classification]"
              >{{ labels[interval.classification] }}</span>
            </td>
            <td>{{ frequency(interval) }}</td>
            <td>
              <button
                v-for="(hit,j) in locations"
                :key="j"
                class="nav"
                @click="jump(hit)"
              >
                {{ sideLabel[hit.side] }} · {{ hit.row+1 }} ↗
              </button>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
  </div>
</template>

<style scoped>
.nav { padding: 5px 8px; color: var(--color-brand-700); cursor: pointer; border-radius: 6px; }
.nav:hover { background: var(--color-brand-50); }
.nav:disabled { color: #9ca3af; cursor: default; }
td, th { padding: 10px; }
</style>
