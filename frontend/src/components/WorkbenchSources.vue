<script setup>
import { onBeforeUnmount, ref, watch } from 'vue'
import { workbenchRequest } from '../services/workbenchApi'

const props = defineProps({ token: { type: String, required: true } })

const expanded = ref(false)
const sources = ref([])
const runs = ref([])
const selected = ref('')
const loading = ref(false)
const error = ref('')
let serial = 0

const sourceTypes = {
  official_recall: '召回公告',
  public_incident_report: '公开报告',
  authorized_document: '授权文档',
  media_report: '媒体报道',
}

const statuses = {
  registered: '待同步',
  idle: '等待新记录',
  completed: '已提交',
  failed: '失败',
}

function formatTime(value) {
  return new Date(value).toLocaleString('zh-CN', { hour12: false })
}

async function refreshSources() {
  if (!props.token) return
  const requestNumber = ++serial
  const token = props.token
  loading.value = true
  error.value = ''
  try {
    const result = await workbenchRequest('/workbench/sources', token)
    if (requestNumber !== serial) return
    sources.value = result.sources
    const current = sources.value.find(item => item.source_key === selected.value)
    selected.value = current?.source_key ?? sources.value[0]?.source_key ?? ''
    runs.value = []
    if (selected.value) await refreshRuns()
  } catch (cause) {
    if (requestNumber === serial) error.value = cause.message || '来源状态暂不可用。'
  } finally {
    if (requestNumber === serial) loading.value = false
  }
}

async function refreshRuns() {
  if (!props.token || !selected.value) return
  const requestNumber = ++serial
  const token = props.token
  const sourceKey = selected.value
  loading.value = true
  error.value = ''
  runs.value = []
  try {
    const result = await workbenchRequest(`/workbench/sources/${encodeURIComponent(sourceKey)}/runs`, token)
    if (requestNumber === serial) runs.value = result.runs
  } catch (cause) {
    if (requestNumber === serial) error.value = cause.message || '本来源的同步记录暂不可用。'
  } finally {
    if (requestNumber === serial) loading.value = false
  }
}

function toggle(event) {
  expanded.value = event.currentTarget.open
  if (expanded.value) refreshSources()
}

watch(() => props.token, () => {
  serial += 1
  sources.value = []
  runs.value = []
  selected.value = ''
  error.value = ''
  loading.value = false
  if (expanded.value) refreshSources()
})
onBeforeUnmount(() => { serial += 1 })
</script>

<template>
    <details class="wb-settings" @toggle="toggle">
      <summary>授权来源同步</summary>
      <div v-if="expanded" class="source-sync">
        <div class="wb-panel-head">
          <label v-if="sources.length">查看来源
            <select v-model="selected" :disabled="loading" @change="refreshRuns">
              <option v-for="source in sources" :key="source.source_key" :value="source.source_key">
                {{ source.source_key }}
              </option>
            </select>
          </label>
          <button type="button" class="wb-btn" :disabled="loading" @click="refreshSources">刷新</button>
        </div>
        <p v-if="error" role="alert">{{ error }}</p>
        <p v-else-if="loading" class="wb-muted" role="status">正在读取同步状态…</p>
        <p v-else-if="!sources.length" class="wb-muted">当前工作区尚未登记同步来源。</p>
        <template v-for="source in sources" :key="source.source_key">
          <div v-if="source.source_key === selected">
            <p>
              <strong>{{ sourceTypes[source.source_type] || source.source_type }}</strong>
              · {{ source.trust === 'official_notice' ? '已授权官方目录' : '来源陈述' }}
              · {{ statuses[source.last_status] || source.last_status }}
            </p>
            <p class="wb-muted">授权编号 {{ source.approval_ref }} · 游标 {{ source.cursor_offset }} 字节</p>
            <p v-if="source.failures" class="wb-muted">
              失败 {{ source.failures }} 次 · 下次可重试 {{ formatTime(source.next_retry_at * 1000) }}
            </p>
          </div>
        </template>
        <ul v-if="runs.length" class="source-sync-runs">
          <li v-for="run in runs" :key="run.run_id">
            <strong>{{ statuses[run.status] || run.status }}</strong>
            <span class="wb-muted"> {{ formatTime(run.started_at) }}</span>
            <p v-if="run.status === 'failed'" class="wb-muted">{{ run.error }}</p>
            <p v-else class="wb-muted">新增 {{ run.inserted }} · 修订 {{ run.revised }} · 重复 {{ run.duplicates }}</p>
          </li>
        </ul>
        <p v-else-if="selected && !loading && !error" class="wb-muted">该来源暂无同步批次。</p>
      </div>
    </details>
</template>

<style scoped>
.source-sync { display: grid; gap: .75rem; margin-top: 1rem; }
.source-sync label, .source-sync select { display: block; max-width: 100%; }
.source-sync select { margin-top: .25rem; }
.source-sync p { margin: 0; overflow-wrap: anywhere; }
.source-sync-runs { display: grid; gap: .65rem; list-style: none; margin: 0; padding: 0; }
.source-sync-runs li { border-top: 1px solid var(--wb-border); padding: .65rem 0 0; }
</style>
