<script setup>
import { computed, onUnmounted, ref } from 'vue'

const props = defineProps({ token: { type: String, required: true } })
const file = ref(null)
const preview = ref('')
const result = ref(null)
const activeRegion = ref(-1)
const busy = ref(false)
const error = ref('')
const feedback = ref('')
const recognizedText = computed(() => result.value?.regions.map(region => region.text).join('\n') || '')

function chooseFile(event) {
  file.value = event.target.files[0] || null
  if (preview.value) URL.revokeObjectURL(preview.value)
  preview.value = file.value ? URL.createObjectURL(file.value) : ''
  result.value = null
  activeRegion.value = -1
  error.value = file.value?.size > 4 * 1024 * 1024 ? '图片须小于或等于 4 MiB。' : ''
  feedback.value = ''
}

async function recognize() {
  if (!file.value || error.value || busy.value) return
  busy.value = true
  feedback.value = ''
  try {
    const body = new FormData()
    body.append('file', file.value)
    const response = await fetch('/api/workbench/ocr', {
      method: 'POST', body, headers: { Authorization: `Bearer ${props.token}` },
    })
    const data = await response.json()
    if (!response.ok) throw new Error(typeof data.detail === 'string' ? data.detail : `OCR 请求失败（HTTP ${response.status}）`)
    result.value = data
  } catch (failure) {
    error.value = failure.message
  } finally {
    busy.value = false
  }
}

function regionBox(region) {
  const xs = region.polygon.map(point => point[0])
  const ys = region.polygon.map(point => point[1])
  const left = Math.min(...xs)
  const top = Math.min(...ys)
  return {
    left: `${100 * left / result.value.width}%`,
    top: `${100 * top / result.value.height}%`,
    width: `${100 * (Math.max(...xs) - left) / result.value.width}%`,
    height: `${100 * (Math.max(...ys) - top) / result.value.height}%`,
  }
}

async function copyText() {
  try {
    await navigator.clipboard.writeText(recognizedText.value)
    feedback.value = '已复制识别文字。'
  } catch {
    feedback.value = '剪贴板不可用，可在文本框中选择并复制文字。'
  }
}

onUnmounted(() => { if (preview.value) URL.revokeObjectURL(preview.value) })
</script>

<template>
  <details class="wb-settings">
    <summary>识别图片文字</summary>
    <form class="wb-stack" @submit.prevent="recognize">
      <label>选择图片<input type="file" accept="image/png,image/jpeg,image/webp" required :disabled="busy" @change="chooseFile" /></label>
      <p class="wb-muted">可核对并复制识别文字。证据通过已授权文件导入。</p>
      <button class="wb-btn" :disabled="!file || busy || Boolean(error)">{{ busy ? '识别中…' : '识别文字' }}</button>
    </form>
    <p v-if="error" class="wb-notice wb-error" role="alert">{{ error }}</p>
    <div v-if="preview" class="wb-ocr-preview">
      <img :src="preview" alt="待识别图片预览" />
      <template v-if="result">
        <span v-for="(region, index) in result.regions" :key="index" class="wb-ocr-box" :class="{ 'wb-ocr-highlight': activeRegion === index }" :style="regionBox(region)" aria-hidden="true" />
      </template>
    </div>
    <template v-if="result">
      <p v-if="!result.regions.length" class="wb-muted" role="status">未识别到文字。</p>
      <div v-else class="wb-stack">
        <ul class="wb-findings">
          <li v-for="(region, index) in result.regions" :key="index">
            <button class="wb-reference" :aria-pressed="activeRegion === index" @click="activeRegion = index">{{ region.text }}</button>
          </li>
        </ul>
        <label>识别文字<textarea :value="recognizedText" rows="3" readonly /></label>
        <button class="wb-btn" @click="copyText">复制识别文字</button>
      </div>
    </template>
    <p v-if="feedback" class="wb-muted" role="status">{{ feedback }}</p>
  </details>
</template>
