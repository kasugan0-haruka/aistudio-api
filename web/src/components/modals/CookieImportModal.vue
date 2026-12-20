<script setup lang="ts">
import { ref, watch } from 'vue'
import { useAccountsStore } from '@/stores/accounts.ts'
import Modal from '@/components/ui/Modal.vue'
import Button from '@/components/ui/Button.vue'
import CookieTextImportTab from './CookieTextImportTab.vue'
import CookieFileImportTab from './CookieFileImportTab.vue'
import { FileText, Upload } from 'lucide-vue-next'

const props = defineProps<{
  modelValue: boolean
}>()

const emit = defineEmits<{
  'update:modelValue': [val: boolean]
}>()

const accountsStore = useAccountsStore()

const activeTab = ref<'text' | 'file'>('text')

// 文本导入状态
const cookieInput = ref('')
const namePrefix = ref('')
const singleEmail = ref('')
const autoProbe = ref(true)
const outboundProxy = ref('')

// 文件导入状态
const fileTabRef = ref<InstanceType<typeof CookieFileImportTab> | null>(null)
const selectedFileContent = ref('')
const localFilePath = ref('')

function resetForm() {
  activeTab.value = 'text'
  cookieInput.value = ''
  namePrefix.value = ''
  singleEmail.value = ''
  autoProbe.value = true
  outboundProxy.value = ''
  localFilePath.value = ''
  selectedFileContent.value = ''
  fileTabRef.value?.clearSelectedFile()
}

watch(
  () => props.modelValue,
  (open) => {
    if (!open) {
      resetForm()
    }
  },
)

function isBundleJson(raw: string): boolean {
  try {
    const parsed: unknown = JSON.parse(raw)
    if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) {
      return false
    }
    return 'accounts' in parsed || 'bundle' in parsed
  } catch {
    return false
  }
}

async function handleSubmit() {
  const proxyOpt = outboundProxy.value.trim() || undefined

  if (activeTab.value === 'file') {
    const content = selectedFileContent.value.trim()
    const path = localFilePath.value.trim()
    if (!content && !path) return

    const ok = await accountsStore.importBundle({
      content: content || undefined,
      file_path: path || undefined,
      outbound_proxy: proxyOpt,
    })
    if (ok) {
      resetForm()
      emit('update:modelValue', false)
    }
    return
  }

  const raw = cookieInput.value.trim()
  if (!raw) return

  if (isBundleJson(raw)) {
    const ok = await accountsStore.importBundle({
      content: raw,
      outbound_proxy: proxyOpt,
    })
    if (ok) {
      resetForm()
      emit('update:modelValue', false)
    }
    return
  }
  const ok = autoProbe.value
    ? await accountsStore.probeAndImport({
        cookies: raw,
        name_prefix: namePrefix.value.trim() || undefined,
        outbound_proxy: proxyOpt,
      })
    : await accountsStore.importCookies({
        cookies: raw,
        name: namePrefix.value.trim() || undefined,
        email: singleEmail.value.trim() || undefined,
        outbound_proxy: proxyOpt,
      })

  if (ok) {
    resetForm()
    emit('update:modelValue', false)
  }
}
</script>

<template>
  <Modal
    :model-value="modelValue"
    max-width="lg"
    title="导入 Google 账号凭据"
    @update:model-value="emit('update:modelValue', $event)"
  >
    <div class="space-y-4">
      <!-- Tab Switcher -->
      <div class="flex items-center p-1 bg-gray-100 rounded-xl">
        <button
          type="button"
          class="flex-1 flex items-center justify-center gap-1.5 py-1.5 text-xs font-semibold rounded-lg transition-all"
          :class="activeTab === 'text' ? 'bg-white text-gray-900 shadow-sm' : 'text-gray-500 hover:text-gray-900'"
          @click="activeTab = 'text'"
        >
          <FileText class="w-3.5 h-3.5" />
          <span>文本粘贴导入</span>
        </button>
        <button
          type="button"
          class="flex-1 flex items-center justify-center gap-1.5 py-1.5 text-xs font-semibold rounded-lg transition-all"
          :class="activeTab === 'file' ? 'bg-white text-brand-600 shadow-sm' : 'text-gray-500 hover:text-gray-900'"
          @click="activeTab = 'file'"
        >
          <Upload class="w-3.5 h-3.5" />
          <span>文件批量导入</span>
        </button>
      </div>

      <CookieFileImportTab
        v-if="activeTab === 'file'"
        ref="fileTabRef"
        v-model:content="selectedFileContent"
        v-model:file-path="localFilePath"
      />

      <CookieTextImportTab
        v-else
        v-model:cookie-input="cookieInput"
        v-model:name-prefix="namePrefix"
        v-model:single-email="singleEmail"
        v-model:auto-probe="autoProbe"
      />

      <div class="space-y-1.5">
        <label class="block text-xs font-semibold text-gray-700 uppercase tracking-wider">
          出站代理 (Outbound Proxy) <span class="text-gray-400 font-normal">(可选)</span>
        </label>
        <input
          v-model="outboundProxy"
          type="text"
          placeholder="留空继承全局代理，填 direct 直连，或 http:// / socks5://..."
          class="w-full px-3 py-2 bg-gray-50 border border-gray-200 rounded-xl text-xs font-mono outline-none focus:bg-white focus:border-brand-500 focus:ring-2 focus:ring-brand-500/20 transition-all"
        >
      </div>
    </div>

    <template #footer>
      <Button
        variant="ghost"
        size="sm"
        :disabled="accountsStore.importing"
        @click="emit('update:modelValue', false)"
      >
        取消
      </Button>
      <Button
        variant="primary"
        size="sm"
        :loading="accountsStore.importing"
        :disabled="activeTab === 'file' ? (!selectedFileContent && !localFilePath.trim()) : !cookieInput.trim()"
        @click="handleSubmit"
      >
        <template #default>
          <span v-if="activeTab === 'file'">确认批量导入</span>
          <span v-else-if="autoProbe">探测并导入</span>
          <span v-else>导入 Cookie</span>
        </template>
      </Button>
    </template>
  </Modal>
</template>
