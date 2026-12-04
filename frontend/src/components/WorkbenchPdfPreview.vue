<script setup>
import { computed, onUnmounted, ref, watch } from 'vue'
import { workbenchFile } from '../services/workbenchApi.js'

const props = defineProps({ token: String, locator: { type: Object, required: true } })
const imageUrl = ref('')
const busy = ref(false)
const error = ref('')
let controller
const path = computed(() =>
  `/pdf-artifacts/${encodeURIComponent(props.locator.artifact_id)}/versions/${encodeURIComponent(props.locator.version_id)}`
)
const highlight = computed(() => {
  const [left, top, right, bottom] = props.locator.bbox || []
  if (![left, top, right, bottom].every(value => Number.isFinite(value))) return null
  return {
    left: `${left * 100}%`, top: `${top * 100}%`,
    width: `${(right - left) * 100}%`, height: `${(bottom - top) * 100}%`,
  }
})

function reset() {
  controller?.abort()
  if (imageUrl.value) URL.revokeObjectURL(imageUrl.value)
  imageUrl.value = ''
  busy.value = false
  error.value = ''
}

async function preview(event) {
  if (!event.currentTarget.open) return reset()
  const load = new AbortController()
  controller = load
  busy.value = true
  try {
    const blob = await workbenchFile(`${path.value}/pages/${props.locator.page}/image`, props.token, load.signal)
    if (!load.signal.aborted) imageUrl.value = URL.createObjectURL(blob)
  } catch (failure) {
    if (!load.signal.aborted) error.value = failure.message
  } finally {
    if (controller === load) busy.value = false
  }
}

async function download() {
  try {
    const url = URL.createObjectURL(await workbenchFile(`${path.value}/download`, props.token))
    const link = document.createElement('a')
    link.href = url
    link.download = 'evidence.pdf'
    link.click()
    setTimeout(() => URL.revokeObjectURL(url), 1000)
  } catch (failure) {
    error.value = failure.message
  }
}

watch([path, () => props.locator.page, () => props.token], reset)
onUnmounted(reset)
</script>

<template>
  <details class="wb-settings" @toggle="preview">
    <summary>PDF 第 {{ locator.page }} 页<span v-if="locator.heading"> · {{ locator.heading }}</span></summary>
    <p v-if="locator.font_mapping_warning" class="wb-muted">片段含无法映射的字体字符，请对照原页。</p>
    <p v-else-if="locator.extraction === 'ocr'" class="wb-muted">片段来自 OCR，请对照原页核对。</p>
    <p v-if="busy" role="status">载入页面…</p>
    <p v-if="error" role="alert" class="wb-notice wb-error">{{ error }}</p>
    <div v-if="imageUrl" class="wb-pdf-preview">
      <img :src="imageUrl" :alt="`PDF 第 ${locator.page} 页`" />
      <span v-if="highlight" class="wb-pdf-highlight" :style="highlight" aria-label="引用位置"></span>
    </div>
    <button class="wb-btn" type="button" @click="download">下载该版原件</button>
  </details>
</template>
