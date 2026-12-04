<script setup>
import { onUnmounted, ref, watch } from 'vue'
import { workbenchRequest } from '../services/workbenchApi.js'

const props = defineProps({
  mode: String,
  status: Object,
  statusError: String,
  token: String,
})
const emit = defineEmits(['retry', 'connect-workbench'])
const query = ref('')
const results = ref(null)
const error = ref('')
const busy = ref(false)
let pendingRequest

function sourceUrl(value) {
  try {
    const url = new URL(value)
    if (url.protocol === 'https:' || url.protocol === 'http:') return url.href
  } catch { /* The result title can still be shown. */ }
  return ''
}

function resetSearch() {
  pendingRequest?.abort()
  pendingRequest = null
  query.value = ''
  results.value = null
  error.value = ''
  busy.value = false
}

watch(() => props.token, resetSearch)
onUnmounted(resetSearch)

async function search() {
  const text = query.value.trim()
  if (busy.value || !text || !props.token || !props.status?.available) return
  const controller = new AbortController()
  pendingRequest = controller
  busy.value = true
  error.value = ''
  results.value = null

  try {
    const response = await workbenchRequest('/workbench/lead-search', props.token, 'POST', { query: text }, controller.signal)
    if (!controller.signal.aborted) {
      results.value = response.results.map(result => ({ ...result, url: sourceUrl(result.url) }))
    }
  } catch (failure) {
    if (!controller.signal.aborted) error.value = failure.message
  } finally {
    if (pendingRequest === controller) {
      pendingRequest = null
      busy.value = false
    }
  }
}
</script>

<template>
  <div class="workbench lead-search">
    <section class="wb-panel" aria-labelledby="lead-search-title">
      <header class="wb-panel-head">
        <h2 id="lead-search-title">公开网页搜索</h2>
      </header>

      <p v-if="mode === 'loading' || mode === 'unknown'" class="wb-muted" role="status">正在检查搜索服务…</p>
      <div v-else-if="mode === 'error'">
        <p class="wb-notice wb-error" role="alert">搜索服务检查失败。{{ statusError }}</p>
        <button type="button" class="wb-btn" @click="emit('retry')">重新检查</button>
      </div>
      <p v-else-if="!status?.available" class="wb-notice" role="status">公开线索搜索尚未启用，请联系管理员配置搜索服务。</p>
      <div v-else-if="!token">
        <p class="wb-muted">请先连接工作区，再搜索公开网页。</p>
        <button type="button" class="wb-btn wb-primary" @click="emit('connect-workbench')">前往工作台连接</button>
      </div>
      <template v-else>
        <form class="wb-fields" @submit.prevent="search">
          <label class="wb-grow">搜索关键词<input v-model="query" type="search" maxlength="200" required /></label>
          <button type="submit" class="wb-btn wb-primary" :disabled="busy || !query.trim()">
            {{ busy ? '搜索中…' : '搜索线索' }}
          </button>
        </form>
        <p v-if="error" class="wb-notice wb-error" role="alert">{{ error }}</p>
        <section v-else-if="results" class="lead-results" aria-live="polite">
          <p v-if="!results.length" class="wb-muted">未找到与该关键词匹配的公开线索。</p>
          <ul v-else>
            <li v-for="(result, index) in results" :key="index">
              <a v-if="result.url" :href="result.url" target="_blank" rel="noopener noreferrer">
                {{ result.title || result.url }}
              </a>
              <strong v-else>{{ result.title }}</strong>
              <p v-if="result.snippet">{{ result.snippet }}</p>
            </li>
          </ul>
        </section>
      </template>
    </section>
  </div>
</template>

<style scoped>
.lead-search { max-width: 880px; margin-inline: auto; }
.lead-results { margin-top: 1rem; }
.lead-results ul { list-style: none; margin: 0; padding: 0; }
.lead-results li { border-top: 1px solid var(--border); padding-block: 0.8rem; overflow-wrap: anywhere; }
.lead-results li p { margin-block: 0.35rem 0; }
</style>
