<script setup>
import { computed, onUnmounted, ref } from 'vue'
import { downloadReport, reportJobStream, workbenchRequest } from '../services/workbenchApi.js'
import WorkbenchEvidence from '../components/WorkbenchEvidence.vue'
import WorkbenchOcr from '../components/WorkbenchOcr.vue'
import WorkbenchPdfArtifacts from '../components/WorkbenchPdfArtifacts.vue'
import WorkbenchSources from '../components/WorkbenchSources.vue'
import ReportChatPanel from '../components/ReportChatPanel.vue'
import '../assets/workbench.css'

const emit = defineEmits(['token-change'])
const tokenInput = ref('')
const token = ref('')
const identity = ref(null)
const documents = ref([])
const events = ref([])
const alerts = ref([])
const operations = ref(null)
const selectedEvent = ref(null)
const report = ref(null)
const job = ref(null)
const selectedEvidence = ref('')
const reviewReason = ref('')
const busy = ref(false)
const monitoring = ref(false)
const error = ref('')
const feedback = ref('')
const authorized = ref(false)
const importFile = ref(null)
const create = ref({ subject: 'A1263', theme: '充电宝安全', window_start: '2019-01-01', window_end: '2025-06-13' })
const isReviewer = computed(() => identity.value?.role === 'reviewer')
const jobActive = computed(() => ['queued', 'running'].includes(job.value?.status))
const chatModel = computed(() => selectedEvent.value?.subject || '')
const evidenceById = computed(() => new Map((report.value?.evidence || []).map(item => [item.evidence_id, item])))
const clockDisplay = new Intl.DateTimeFormat('zh-CN', { dateStyle: 'medium', timeStyle: 'medium' })
const labels = {
  analyst: '分析员', reviewer: '审核员', queued: '排队中', running: '研判中',
  completed: '研判完成', failed: '任务失败', pending_review: '待审核', draft: '草稿',
  approved: '已批准', rejected: '已驳回', pending: '待投递', published: '已投递',
  high: '高风险', medium: '中风险', low: '低风险', unknown: '待核验', unrated: '未评级',
  awaiting_receipt: '等待回执', received: '已收件', unavailable: '回执暂不可查',
}
let pollTimer
let progressController
let pendingSubmission

function label(value) {
  return labels[value?.toLowerCase?.()] || value
}

function themeLabel(theme) {
  return theme === 'battery safety' ? '电池安全' : theme
}

function timestamp(value) {
  const date = new Date(value)
  return Number.isNaN(date.getTime()) ? value : clockDisplay.format(date)
}

function openReportChat() {
  document.getElementById('chat-title')?.focus()
}

function request(path, method, body) {
  return workbenchRequest(`/workbench${path}`, token.value, method, body)
}

async function run(action) {
  busy.value = true
  error.value = ''
  feedback.value = ''
  try {
    await action()
  } catch (failure) {
    error.value = failure.message
  } finally {
    busy.value = false
  }
}

function disconnect() {
  stopTracking()
  token.value = ''
  emit('token-change', '')
  identity.value = null
  documents.value = []
  events.value = []
  alerts.value = []
  operations.value = null
  selectedEvent.value = null
  report.value = null
  job.value = null
  reviewReason.value = ''
  selectedEvidence.value = ''
  pendingSubmission = null
  importFile.value = null
  authorized.value = false
  error.value = ''
  feedback.value = ''
}

function connect() {
  const credential = tokenInput.value.trim()
  if (!credential) return
  tokenInput.value = ''
  return run(async () => {
    identity.value = await workbenchRequest('/workbench/identity', credential)
    token.value = credential
    emit('token-change', credential)
    await refreshOverview()
    if (events.value.length) await showEvent(events.value[0].event_id)
  })
}

async function refreshOverview() {
  const [source, incidentList, alertsList] = await Promise.all([
    request('/documents'), request('/events'), request('/alerts'),
  ])
  documents.value = source.documents
  events.value = incidentList.events
  alerts.value = alertsList.alerts
}

function loadFixture() {
  return run(async () => {
    const result = await request('/imports/fixture', 'POST')
    await refreshOverview()
    feedback.value = `导入 ${result.inserted} 条，已有 ${result.duplicates} 条。`
  })
}

function importAuthorized(event) {
  const input = event.currentTarget.elements.namedItem('dataset')
  if (!importFile.value || !authorized.value) return
  return run(async () => {
    const format = importFile.value.name.toLowerCase().split('.').pop()
    const content = await importFile.value.text()
    const result = await request('/imports', 'POST', { format, content, authorized: true })
    input.value = ''
    importFile.value = null
    authorized.value = false
    await refreshOverview()
    feedback.value = `导入 ${result.inserted} 条，已有 ${result.duplicates} 条。`
  })
}

async function loadReport(reportId) {
  report.value = await request(`/reports/${reportId}`)
  selectedEvidence.value = ''
  reviewReason.value = ''
}

async function showEvent(eventId) {
  stopTracking()
  job.value = null
  report.value = null
  selectedEvent.value = await request(`/events/${eventId}`)
  if (selectedEvent.value.current_report_id) await loadReport(selectedEvent.value.current_report_id)
}

function createEvent() {
  return run(async () => {
    validateWindow()
    const result = await request('/events', 'POST', create.value)
    await showEvent(result.event_id)
    await refreshOverview()
    feedback.value = '事件已创建。'
  })
}

function validateWindow() {
  const { window_start, window_end } = create.value
  if (!window_start || !window_end) throw new Error('请填写开始和截止日期。')
  if (window_start > window_end) throw new Error('开始日期须早于或等于截止日期。')
}

function scanMonitoringWindow() {
  return run(async () => {
    validateWindow()
    const { subject, theme, window_start, window_end } = create.value
    const scope = { window_start, window_end }
    if (subject) scope.subject = subject
    if (theme) scope.theme = theme

    monitoring.value = true
    try {
      const result = await request('/monitor/run', 'POST', scope)
      await refreshOverview()
      feedback.value = `已扫描 ${result.scanned_documents} 条证据、${result.scanned_groups} 个分组。新建 ${result.created} 个事件，保留 ${result.existing} 个已有事件。`
    } finally {
      monitoring.value = false
    }
  })
}

function stopTracking() {
  clearTimeout(pollTimer)
  progressController?.abort()
}

async function applyJob(result, credential, signal) {
  if (signal.aborted || credential !== token.value || result.event_id !== selectedEvent.value?.event_id) return false
  job.value = result
  if (result.status === 'completed') {
    const [updatedEvent, updatedReport] = await Promise.all([
      workbenchRequest(`/workbench/events/${result.event_id}`, credential, 'GET', undefined, signal),
      workbenchRequest(`/workbench/reports/${result.report_id}`, credential, 'GET', undefined, signal),
    ])
    if (signal.aborted) return false
    selectedEvent.value = updatedEvent
    report.value = updatedReport
    selectedEvidence.value = ''
    reviewReason.value = ''
  }
  return jobActive.value
}

function pollJob(jobId, credential, signal, attempt) {
  const delay = Math.min(12000, 800 * 2 ** Math.min(attempt, 4))
  pollTimer = setTimeout(async () => {
    if (signal.aborted) return
    try {
      const updated = await workbenchRequest(`/workbench/jobs/${jobId}`, credential, 'GET', undefined, signal)
      if (!(await applyJob(updated, credential, signal))) return
    } catch (failure) {
      if (signal.aborted) return
      if ([401, 403, 404].includes(failure.status) || !jobActive.value) {
        error.value = failure.message
        return
      }
    }
    if ((attempt + 1) % 3 === 0) await followStream(jobId, credential, signal, attempt + 1)
    else pollJob(jobId, credential, signal, attempt + 1)
  }, delay * (0.8 + Math.random() * 0.2))
}

async function followStream(jobId, credential, signal, attempt) {
  try {
    for await (const update of reportJobStream(jobId, credential, signal)) {
      if (!(await applyJob(update, credential, signal))) return
    }
  } catch (failure) {
    if (signal.aborted || credential !== token.value) return
    if (!jobActive.value) {
      error.value = failure.message
      return
    }
  }
  if (!signal.aborted) pollJob(jobId, credential, signal, attempt)
}

async function trackJob(result, credential = token.value) {
  stopTracking()
  progressController = new AbortController()
  const { signal } = progressController
  try {
    if (await applyJob(result, credential, signal)) await followStream(result.job_id, credential, signal, 0)
  } catch (failure) {
    if (!signal.aborted) error.value = failure.message
  }
}

async function loadOperations() {
  operations.value = await request('/operations')
}

function queueResearch() {
  return run(async () => {
    const eventId = selectedEvent.value.event_id
    if (pendingSubmission?.eventId !== eventId) {
      pendingSubmission = { eventId, requestId: crypto.randomUUID() }
    }
    const result = await request(`/events/${eventId}/research`, 'POST', { request_id: pendingSubmission.requestId })
    pendingSubmission = null
    void trackJob(result)
  })
}

function refreshJob() {
  return run(async () => {
    stopTracking()
    const result = await request(`/jobs/${job.value.job_id}`)
    void trackJob(result)
  })
}

function reviewReport(decision) {
  return run(async () => {
    report.value = await request(`/reports/${report.value.report_id}/review`, 'POST', {
      decision,
      reason: reviewReason.value.trim(),
    })
    selectedEvent.value = await request(`/events/${selectedEvent.value.event_id}`)
    reviewReason.value = ''
    await refreshOverview()
    feedback.value = decision === 'approve' ? '审核已批准。' : '报告已驳回。'
  })
}

onUnmounted(stopTracking)
</script>

<template>
  <div class="workbench">
    <header class="wb-hero">
      <div>
        <h1>舆情工作台</h1>
        <p>导入资料、核对证据并跟进研判与预警。</p>
      </div>
      <dl v-if="identity" class="wb-overview" aria-label="工作区概况">
        <div><dt>研判事件</dt><dd>{{ events.length }}</dd></div>
        <div><dt>证据材料</dt><dd>{{ documents.length }}</dd></div>
        <div><dt>预警记录</dt><dd>{{ alerts.length }}</dd></div>
      </dl>
    </header>

    <div v-if="identity" class="wb-identity">
      <span class="wb-pill">{{ label(identity.role) }}</span>
      <strong>{{ identity.user_id }}</strong>
      <span class="wb-muted">{{ identity.workspace_id }}</span>
      <button class="wb-btn" :disabled="busy" @click="disconnect">切换身份</button>
    </div>

    <p v-if="error" class="wb-notice wb-error" role="alert">{{ error }}</p>
    <p v-if="feedback" class="wb-notice" role="status">{{ feedback }}</p>

    <section v-if="!identity" class="wb-panel wb-login" aria-labelledby="access-title">
      <h2 id="access-title">连接工作区</h2>
      <form class="wb-fields" @submit.prevent="connect">
        <label class="wb-grow">访问令牌<input v-model="tokenInput" type="password" required autocomplete="off" placeholder="粘贴工作区分配的令牌" /></label>
        <button class="wb-btn wb-primary" :disabled="busy">{{ busy ? '连接中…' : '连接工作区' }}</button>
      </form>
    </section>

    <div v-else class="wb-layout">
      <aside class="wb-rail" aria-label="事件和数据来源">
        <section class="wb-panel" aria-labelledby="events-title">
          <header class="wb-panel-head"><h2 id="events-title">事件</h2><button class="wb-btn" :disabled="busy" @click="run(refreshOverview)">刷新</button></header>
          <ul v-if="events.length" class="wb-event-list">
            <li v-for="event in events" :key="event.event_id">
              <button class="wb-event" :class="{ 'wb-event-selected': event.event_id === selectedEvent?.event_id }" :aria-current="event.event_id === selectedEvent?.event_id ? 'true' : undefined" :disabled="busy" @click="run(() => showEvent(event.event_id))">
                <strong>{{ event.subject }}</strong><span>{{ themeLabel(event.theme) }}</span><small>{{ event.window_start }} 至 {{ event.window_end }}</small>
              </button>
            </li>
          </ul>
          <p v-else class="wb-muted">工作区还没有事件。</p>
          <details v-if="!isReviewer" class="wb-settings" :open="!events.length">
            <summary>监测与建事件</summary>
            <form class="wb-stack" @submit.prevent="createEvent">
              <label>监测对象<input v-model.trim="create.subject" required /></label>
              <label>研判主题<input v-model.trim="create.theme" required /></label>
              <div class="wb-date-grid">
                <label>开始日期<input v-model="create.window_start" type="date" required /></label>
                <label>截止日期<input v-model="create.window_end" type="date" required /></label>
              </div>
              <p class="wb-muted">扫描可留空监测对象和研判主题。</p>
              <div class="wb-actions">
                <button class="wb-btn wb-primary" type="button" :disabled="busy" @click="scanMonitoringWindow">{{ monitoring ? '扫描中…' : '扫描线索' }}</button>
                <button class="wb-btn" :disabled="busy">创建事件</button>
              </div>
            </form>
          </details>
        </section>
        <section class="wb-panel" aria-labelledby="source-title">
          <header class="wb-panel-head">
            <h2 id="source-title">数据来源</h2>
          </header>
          <template v-if="!isReviewer">
            <button class="wb-btn wb-load-sample" :disabled="busy" @click="loadFixture">导入 CPSC 样例</button>
            <details class="wb-settings">
              <summary>导入已授权文件</summary>
              <form class="wb-stack" @submit.prevent="importAuthorized">
                <label>JSON 或 CSV 文件<input name="dataset" type="file" accept=".json,.csv" required @change="importFile = $event.target.files[0] || null" /></label>
                <label class="wb-check"><input v-model="authorized" type="checkbox" required /> 我有权将此文件用于本工作区分析</label>
                <button class="wb-btn" :disabled="busy || !importFile || !authorized">导入文件</button>
              </form>
            </details>
            <WorkbenchOcr :token="token" />
          </template>
          <WorkbenchPdfArtifacts :token="token" :role="identity.role" @updated="run(refreshOverview)" />
          <WorkbenchSources :token="token" />
          <details v-if="documents.length" class="wb-settings">
            <summary>查看已导入证据</summary>
            <WorkbenchEvidence :items="documents" :token="token" />
          </details>
        </section>
      </aside>

      <div class="wb-main">
        <section v-if="!selectedEvent" class="wb-panel wb-empty">
          <h2>选择研判事件</h2>
          <p>{{ isReviewer ? '选择左侧事件，查看证据和待审核报告。' : '从数据来源导入线索，在左侧创建或选择事件。' }}</p>
        </section>
        <template v-else>
          <section class="wb-panel" aria-labelledby="event-title">
            <header class="wb-panel-head">
              <div><h2 id="event-title">{{ selectedEvent.subject }} · {{ themeLabel(selectedEvent.theme) }}</h2><p>{{ selectedEvent.window_start }} 至 {{ selectedEvent.window_end }}</p></div>
              <button v-if="!isReviewer" class="wb-btn wb-primary" :disabled="busy || jobActive" @click="queueResearch">{{ jobActive ? '研判进行中' : '提交研判' }}</button>
            </header>
            <div v-if="job" class="wb-notice" role="status">
              {{ label(job.status) }}<span v-if="job.error"> · {{ job.error }}</span>
              <button v-if="jobActive" class="wb-btn" :disabled="busy" @click="refreshJob">更新进度</button>
            </div>
          </section>

          <section v-if="report" class="wb-panel" aria-labelledby="report-title">
            <header class="wb-panel-head">
              <div><h2 id="report-title">研判报告</h2><p>v{{ report.version }} · {{ label(report.status) }}</p></div>
              <div class="wb-actions">
                <label v-if="selectedEvent.report_versions?.length > 1">报告版本
                  <select :value="report.report_id" :disabled="busy" @change="run(() => loadReport($event.target.value))">
                    <option v-for="version in selectedEvent.report_versions" :key="version.report_id" :value="version.report_id">v{{ version.version }} · {{ label(version.status) }}</option>
                  </select>
                </label>
                <button class="wb-btn" type="button" @click="openReportChat">向报告提问</button>
                <button class="wb-btn" :disabled="busy" @click="run(() => downloadReport(report.report_id, report.version, token))">下载报告</button>
              </div>
            </header>

            <p class="wb-report-summary">{{ report.summary }}</p>
            <div v-if="report.risk" class="wb-risk" :data-risk="report.risk.level">
              <strong>{{ label(report.risk.level) }}</strong>
              <ul><li v-for="reason in report.risk.reasons" :key="reason">{{ reason }}</li></ul>
            </div>
            <ul v-if="report.findings?.length" class="wb-findings">
              <li v-for="(finding, index) in report.findings" :key="index">
                <p>{{ finding.text }}</p>
                <div class="wb-actions">
                  <button v-for="id in finding.evidence_ids" :key="id" class="wb-reference" @click="selectedEvidence = id">{{ evidenceById.get(id)?.source_record_id || id }}</button>
                </div>
              </li>
            </ul>
            <WorkbenchEvidence :items="report.evidence || []" :selected="selectedEvidence" :token="token" />
            <details v-if="report.core_artifacts?.markdown" class="wb-settings">
              <summary>待核对补查材料</summary>
              <p class="wb-evidence-text">{{ report.core_artifacts.markdown }}</p>
            </details>

            <form v-if="isReviewer && report.status === 'pending_review' && report.report_id === selectedEvent.current_report_id" class="wb-review" @submit.prevent="reviewReport('approve')">
              <label>审核意见<textarea v-model.trim="reviewReason" rows="2" required /></label>
              <div class="wb-actions">
                <button class="wb-btn wb-primary" :disabled="busy || !reviewReason">批准报告</button>
                <button class="wb-btn" type="button" :disabled="busy || !reviewReason" @click="reviewReport('reject')">驳回报告</button>
              </div>
            </form>
          </section>

          <ReportChatPanel
            v-if="report"
            :key="report.report_id"
            :token="token"
            :report-id="report.report_id"
            :report-version="report.version"
            :report-versions="selectedEvent.report_versions"
            :default-model="chatModel"
            :default-as-of="selectedEvent.window_end"
          />
        </template>

      </div>
      <aside class="wb-monitor" aria-label="预警和运行情况">
        <section class="wb-panel" aria-labelledby="alerts-title">
          <header class="wb-panel-head"><h2 id="alerts-title">预警记录</h2><button class="wb-btn" :disabled="busy" @click="run(refreshOverview)">刷新回执</button></header>
          <ul v-if="alerts.length" class="wb-alerts">
            <li v-for="alert in alerts" :key="alert.alert_id">
              <div class="wb-delivery">
                <span>Kafka {{ alert.broker?.state === 'published' ? '已确认' : label(alert.broker?.state || alert.status) }}<template v-if="alert.broker"> · 已尝试 {{ alert.broker.attempts }} 次</template></span>
                <small v-if="alert.broker?.next_attempt_at">下次尝试 {{ timestamp(alert.broker.next_attempt_at) }}</small>
                <small v-if="alert.broker?.last_error">发布错误 {{ alert.broker.last_error }}</small>
                <template v-if="alert.delivery">
                  <span class="wb-delivery-state" :data-state="alert.delivery.state">
                    {{ alert.delivery.channel === 'local_inbox' ? '本地收件箱' : 'Webhook' }} · {{ label(alert.delivery.state) }}
                    <template v-if="Number.isInteger(alert.delivery.attempts)"> · 已尝试 {{ alert.delivery.attempts }} 次</template>
                  </span>
                  <small v-if="alert.delivery.received_at">收件时间 {{ timestamp(alert.delivery.received_at) }}</small>
                  <small v-if="alert.delivery.last_error">收件错误 {{ alert.delivery.last_error }}</small>
                </template>
              </div>
              <details class="wb-alert-id">
                <summary>回执明细</summary>
                <span>报告 {{ alert.report_id }}</span><br /><time :datetime="alert.created_at">{{ timestamp(alert.created_at) }}</time>
              </details>
            </li>
          </ul>
          <p v-else class="wb-muted">暂无预警记录。</p>
          <details class="wb-settings" @toggle="$event.currentTarget.open && run(loadOperations)">
            <summary>运行状态</summary>
            <div v-if="operations" class="wb-stack">
              <p>任务排队 {{ operations.jobs.queued }} · 运行 {{ operations.jobs.running }} · 失败 {{ operations.jobs.failed }}</p>
              <p>最长排队 {{ operations.oldest_queued_seconds ?? 0 }} 秒 · 已过期运行租约 {{ operations.expired_running_leases }}</p>
              <p>待发预警 {{ operations.outbox.pending }} · 发布失败 {{ operations.outbox.failed }} · 曾重试 {{ operations.retried_outbox_records }}</p>
              <button class="wb-btn" :disabled="busy" @click="run(loadOperations)">刷新运行状态</button>
            </div>
          </details>
        </section>
      </aside>
    </div>
  </div>
</template>
