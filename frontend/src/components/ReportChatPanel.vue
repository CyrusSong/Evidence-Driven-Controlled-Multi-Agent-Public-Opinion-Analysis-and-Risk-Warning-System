<script setup>
import { computed, ref, watch } from 'vue'
import { workbenchRequest } from '../services/workbenchApi.js'
import WorkbenchEvidence from './WorkbenchEvidence.vue'

const props = defineProps({
  token: { type: String, required: true },
  reportId: { type: String, required: true },
  reportVersion: Number,
  reportVersions: { type: Array, default: () => [] },
  defaultModel: String,
  defaultAsOf: String,
})

const session = ref(null)
const question = ref('')
const comparisonReportId = ref('')
const resumeId = ref('')
const lastRequest = ref(null)
const preference = ref('standard')
const savedPreference = ref(null)
const busy = ref(false)
const feedback = ref('')
const error = ref('')
const savedSessions = ref([])
const nextSessionCursor = ref(null)
const loadingSessions = ref(false)
const sessionListError = ref('')
let sessionListRequest = 0
const historyPageSize = 12
const dateDisplay = new Intl.DateTimeFormat('zh-CN', { dateStyle: 'short', timeStyle: 'short' })
const labels = {
  answered: '已回答', partial: '部分回答', no_evidence: '证据不足',
  out_of_scope: '超出问答范围', clarification_required: '待澄清',
}
const scopeLabels = { public_incident_report: '公开事故报告', verified_notice: '已核验官方公告' }
const activeEvidenceScope = computed(() => scopeLabels[session.value?.state?.evidence_scope])
const comparisonVersions = computed(() => props.reportVersions
  .filter(version => version.report_id !== props.reportId)
  .sort((first, second) => second.version - first.version))

function request(path, method, body) {
  return workbenchRequest(`/report-chat${path}`, props.token, method, body)
}

function historyPath(path, before) {
  const params = new URLSearchParams({ limit: historyPageSize })
  if (before != null) params.set('before', before)
  return `${path}?${params}`
}

async function loadSessionList(before = null) {
  const requestNumber = ++sessionListRequest
  const params = new URLSearchParams({ report_id: props.reportId, limit: historyPageSize })
  if (before) params.set('before', before)
  loadingSessions.value = true
  sessionListError.value = ''
  if (!before) nextSessionCursor.value = null
  try {
    const page = await request(`/sessions?${params}`)
    if (requestNumber !== sessionListRequest) return
    if (before) {
      const existing = new Set(savedSessions.value.map(item => item.session_id))
      savedSessions.value.push(...page.sessions.filter(item => !existing.has(item.session_id)))
    } else {
      savedSessions.value = page.sessions
    }
    nextSessionCursor.value = page.next_before
  } catch (failure) {
    if (requestNumber === sessionListRequest) sessionListError.value = failure.message
  } finally {
    if (requestNumber === sessionListRequest) loadingSessions.value = false
  }
}

function mergeTurns(earlier, later) {
  const turns = new Map([...earlier, ...later].map(turn => [turn.ordinal, turn]))
  return [...turns.values()].sort((first, second) => first.ordinal - second.ordinal)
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

function setPreference(result) {
  savedPreference.value = result.detail_level
  preference.value = result.detail_level || 'standard'
}

function resetSession() {
  session.value = null
  resumeId.value = ''
  question.value = ''
  lastRequest.value = null
}

watch([() => props.reportId, () => props.token], () => {
  resetSession()
  savedSessions.value = []
  loadSessionList()
  run(async () => setPreference(await request('/preferences')))
}, { immediate: true })

watch(comparisonVersions, versions => {
  if (versions.some(version => version.report_id === comparisonReportId.value)) return
  const previous = versions.find(version => version.version < props.reportVersion)
  comparisonReportId.value = (previous || versions.at(-1))?.report_id || ''
}, { immediate: true })

async function createSession() {
  session.value = await request(historyPath('/sessions'), 'POST', { report_id: props.reportId })
  resumeId.value = session.value.session_id
  lastRequest.value = null
}

function startSession() {
  return run(createSession)
}

function restoreSession(sessionId = resumeId.value.trim()) {
  return run(async () => {
    const saved = await request(historyPath(`/sessions/${encodeURIComponent(sessionId)}`))
    if ((saved.report_id || saved.state?.report_id) !== props.reportId) {
      throw new Error('此会话对应其他报告版本，请切换至该报告后恢复。')
    }
    session.value = saved
    resumeId.value = saved.session_id
    question.value = ''
    lastRequest.value = null
  })
}

function switchSession() {
  resetSession()
  return loadSessionList()
}

function loadEarlierTurns() {
  const active = session.value
  if (!active?.history?.has_more) return
  return run(async () => {
    const path = `/sessions/${encodeURIComponent(active.session_id)}`
    const page = await request(historyPath(path, active.history.next_before))
    session.value = {
      ...active,
      turns: mergeTurns(page.turns, active.turns),
      history: page.history,
    }
  })
}

function deleteSession() {
  if (!session.value || !window.confirm('删除此会话及其问答记录？')) return
  const sessionId = session.value.session_id
  return run(async () => {
    await request(`/sessions/${encodeURIComponent(sessionId)}`, 'DELETE')
    resetSession()
    savedSessions.value = savedSessions.value.filter(item => item.session_id !== sessionId)
    feedback.value = '会话已删除。'
    await loadSessionList()
  })
}

function sendQuestion() {
  const text = question.value.trim()
  if (!text || !session.value) return
  return sendTurn(text, undefined, true)
}

function explainRisk() {
  return sendTurn('为什么评为这个风险等级？')
}

function compareVersion() {
  const target = comparisonVersions.value.find(version => version.report_id === comparisonReportId.value)
  if (!target) return
  return sendTurn(`比较报告 v${props.reportVersion} 和 v${target.version}。`, target.report_id)
}

function sendTurn(text, compareReportId, clearQuestion = false) {
  return run(async () => {
    if (!session.value) await createSession()
    const active = session.value
    if (text !== lastRequest.value?.question || compareReportId !== lastRequest.value?.compare_report_id) {
      lastRequest.value = { question: text, request_id: crypto.randomUUID() }
      if (compareReportId) lastRequest.value.compare_report_id = compareReportId
    }
    const path = `/sessions/${encodeURIComponent(active.session_id)}/turns`
    const updated = await request(historyPath(path), 'POST', lastRequest.value)
    const latestKnown = active.turns.at(-1)?.ordinal
    const firstUpdated = updated.turns[0]?.ordinal
    // Another client can add enough turns to leave a gap. The latest page then has the next cursor.
    session.value = latestKnown != null && firstUpdated <= latestKnown + 1
      ? { ...updated, turns: mergeTurns(active.turns, updated.turns), history: active.history }
      : updated
    if (clearQuestion) question.value = ''
    lastRequest.value = null
  })
}

function savePreference() {
  return run(async () => {
    setPreference(await request('/preferences', 'PUT', { detail_level: preference.value }))
    feedback.value = '已保存回答偏好。'
  })
}

function clearPreference() {
  return run(async () => {
    setPreference(await request('/preferences', 'DELETE'))
    feedback.value = '已清除回答偏好。'
  })
}
</script>

<template>
  <section class="wb-panel wb-chat" aria-labelledby="chat-title">
    <header class="wb-panel-head">
      <div>
        <h2 id="chat-title" tabindex="-1">报告追问</h2>
        <p>围绕报告 v{{ reportVersion }} 解释风险、比较版本或追问引用。</p>
      </div>
    </header>

    <div v-if="error" class="wb-notice wb-error" role="alert">{{ error }}</div>
    <p v-if="feedback" class="wb-notice" role="status">{{ feedback }}</p>

    <div class="wb-fields">
      <button class="wb-btn" type="button" :disabled="busy" @click="explainRisk">解释风险结论</button>
      <form v-if="comparisonVersions.length" class="wb-fields" @submit.prevent="compareVersion">
        <label>对比版本
          <select v-model="comparisonReportId" :disabled="busy" required>
            <option v-for="version in comparisonVersions" :key="version.report_id" :value="version.report_id">v{{ version.version }}</option>
          </select>
        </label>
        <button class="wb-btn" :disabled="busy || !comparisonReportId">比较报告版本</button>
      </form>
    </div>

    <template v-if="!session">
      <div class="wb-chat-scope">
        <span class="wb-pill">{{ defaultModel }}</span>
        <span v-if="defaultAsOf">截至 {{ defaultAsOf }}</span>
        <button class="wb-btn wb-primary" :disabled="busy" @click="startSession">新建追问会话</button>
      </div>
      <section class="wb-session-catalog" aria-labelledby="chat-session-list" :aria-busy="loadingSessions">
        <h3 id="chat-session-list">历史会话</h3>
        <ul v-if="savedSessions.length" class="wb-event-list">
          <li v-for="item in savedSessions" :key="item.session_id">
            <button class="wb-event" type="button" :disabled="busy" @click="restoreSession(item.session_id)">
              <strong>{{ item.first_question || '空白会话' }}</strong>
              <small>{{ item.turn_count }} 轮 · <time :datetime="item.updated_at">{{ dateDisplay.format(new Date(item.updated_at)) }}</time></small>
            </button>
          </li>
        </ul>
        <p v-if="loadingSessions" class="wb-muted" role="status">正在读取会话…</p>
        <div v-else-if="sessionListError" class="wb-notice wb-error" role="alert">
          {{ sessionListError }} <button class="wb-btn" type="button" @click="loadSessionList(nextSessionCursor)">重试</button>
        </div>
        <p v-else-if="!savedSessions.length" class="wb-muted">这份报告还没有追问会话。</p>
        <button v-else-if="nextSessionCursor" class="wb-btn" type="button" @click="loadSessionList(nextSessionCursor)">加载更早会话</button>
      </section>
    </template>

    <template v-if="session">
      <div class="wb-chat-scope">
        <span class="wb-pill">{{ session.model }}</span>
        <span>截至 {{ session.as_of }}</span>
        <span>{{ session.state?.turn_count ?? session.turns.length }} 轮</span>
        <span v-if="activeEvidenceScope" class="wb-pill">仅检索{{ activeEvidenceScope }}</span>
        <button class="wb-btn" :disabled="busy" @click="switchSession">切换会话</button>
        <button class="wb-btn" :disabled="busy" @click="deleteSession">删除会话</button>
      </div>
      <div v-if="session.history?.has_more" class="wb-actions">
        <button class="wb-btn" type="button" :disabled="busy" @click="loadEarlierTurns">加载更早对话</button>
        <span class="wb-muted">已显示 {{ session.turns.length }} 轮</span>
      </div>
      <ol v-if="session.turns.length" class="wb-turns" aria-live="polite">
        <li v-for="turn in session.turns" :key="turn.ordinal">
          <h3>{{ turn.question }}</h3>
          <div class="wb-actions">
            <span class="wb-muted">第 {{ turn.ordinal }} 轮</span>
            <span class="wb-pill wb-answer-status" :data-status="turn.status">{{ labels[turn.status] || turn.status }}</span>
          </div>
          <p class="wb-answer">{{ turn.answer }}</p>
          <WorkbenchEvidence :items="turn.evidence" :token="token" />
          <p class="wb-muted">{{ turn.context_summary }}</p>
        </li>
      </ol>
      <p v-else class="wb-muted">可询问「有哪些公开事故报告？」或「截至 2025-06-13 有什么变化？」。</p>
      <form class="wb-chat-compose" @submit.prevent="sendQuestion">
        <label>向这份报告提问<textarea v-model="question" rows="2" required maxlength="2000" /></label>
        <button class="wb-btn wb-primary" :disabled="busy || !question.trim()">{{ busy ? '处理中…' : '发送问题' }}</button>
      </form>
    </template>

    <details class="wb-settings">
      <summary>会话恢复与回答偏好</summary>
      <form class="wb-fields" @submit.prevent="restoreSession()">
        <label class="wb-grow">会话编号<input v-model="resumeId" required spellcheck="false" autocomplete="off" /></label>
        <button class="wb-btn" :disabled="busy">恢复会话</button>
      </form>
      <form class="wb-fields" @submit.prevent="savePreference">
        <label>回答详略
          <select v-model="preference">
            <option value="brief">简洁</option>
            <option value="standard">标准</option>
            <option value="detailed">详细</option>
          </select>
        </label>
        <button class="wb-btn" :disabled="busy">保存偏好</button>
        <button class="wb-btn" type="button" :disabled="busy || !savedPreference" @click="clearPreference">清除偏好</button>
      </form>
    </details>
  </section>
</template>
