<script setup>
import { computed, ref } from 'vue'
import { workbenchRequest } from '../services/workbenchApi.js'
import WorkbenchPdfPreview from './WorkbenchPdfPreview.vue'

const props = defineProps({ token: String, role: String })
const emit = defineEmits(['updated'])
const root = '/workbench/pdf-artifacts'
const artifacts = ref([])
const versions = ref([])
const artifactId = ref('')
const version = ref(null)
const selectedPassage = ref('')
const busy = ref(false)
const error = ref('')
const feedback = ref('')
const authorizesFiles = ref(false)
const sourceFile = ref(null)
const replaceVersion = ref(false)
const reason = ref('')
const fields = ref({ source_url: '', source_record_id: '', brand: '', models: '', theme: '', published_at: '' })
const mayReview = computed(() => ['reviewer', 'admin'].includes(props.role))
const mayUpload = computed(() => props.role !== 'reviewer')
const statuses = { pending_review: '待核对', approved: '已纳入证据', rejected: '已退回', superseded: '历史版本' }
const locator = computed(() => {
  const passage = version.value?.passages?.find(item => item.passage_id === selectedPassage.value)
  if (!passage) return null
  return { ...passage, artifact_id: artifactId.value, version_id: version.value.version_id }
})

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

async function refresh() {
  artifacts.value = (await workbenchRequest(root, props.token)).artifacts
}

async function selectVersion(id) {
  version.value = await workbenchRequest(`${root}/${artifactId.value}/versions/${id}`, props.token)
  selectedPassage.value = version.value.passages?.[0]?.passage_id || ''
  reason.value = ''
}

async function selectArtifact(id, chosenVersion) {
  replaceVersion.value = false
  artifactId.value = id
  if (!id) {
    versions.value = []
    version.value = null
    return
  }
  versions.value = (await workbenchRequest(`${root}/${id}/versions`, props.token)).versions
  await selectVersion(chosenVersion || versions.value[0].version_id)
}

function selectReplacement(value) {
  replaceVersion.value = value
  if (!value) return
  const { source_url, source_record_id, brand, models, theme, published_at } = version.value
  fields.value = { source_url, source_record_id, brand, models: models.join(', '), theme, published_at }
}

function upload(event) {
  const input = event.currentTarget.elements.namedItem('pdf')
  if (!sourceFile.value || !authorizesFiles.value) return
  return run(async () => {
    const body = new FormData()
    body.set('file', sourceFile.value)
    for (const [key, value] of Object.entries(fields.value)) body.set(key, value)
    body.set('models', JSON.stringify(fields.value.models.split(/[|,，、]/).map(item => item.trim()).filter(Boolean)))
    body.set('authorized', 'true')
    if (replaceVersion.value) body.set('artifact_id', artifactId.value)
    const result = await workbenchRequest(root, props.token, 'POST', body)
    input.value = ''
    sourceFile.value = null
    authorizesFiles.value = false
    await refresh()
    await selectArtifact(result.artifact_id, result.version_id)
    feedback.value = 'PDF 已解析，请核对页面和片段。'
  })
}

function review(decision) {
  return run(async () => {
    const selected = version.value.version_id
    await workbenchRequest(`${root}/${artifactId.value}/versions/${selected}/review`, props.token, 'POST', {
      decision, reason: reason.value.trim(),
    })
    await refresh()
    await selectArtifact(artifactId.value, selected)
    emit('updated')
    feedback.value = decision === 'approve' ? '证据已更新，可提交研判。' : 'PDF 已退回。'
  })
}
</script>

<template>
  <details class="wb-settings" @toggle="$event.currentTarget.open && run(refresh)">
    <summary>PDF 原件与版面</summary>
    <p v-if="error" class="wb-notice wb-error" role="alert">{{ error }}</p>
    <p v-if="feedback" class="wb-notice" role="status">{{ feedback }}</p>
    <form v-if="mayUpload" class="wb-stack" @submit.prevent="upload">
      <label v-if="version" class="wb-check"><input :checked="replaceVersion" type="checkbox" @change="selectReplacement($event.target.checked)" /> 上传所选资料的新版本</label>
      <label>PDF 原件<input name="pdf" type="file" accept=".pdf,application/pdf" required @change="sourceFile = $event.target.files[0]" /></label>
      <label>来源编号<input v-model.trim="fields.source_record_id" maxlength="200" :readonly="replaceVersion" required /></label>
      <label>来源地址<input v-model.trim="fields.source_url" type="url" required /></label>
      <label>公开日期<input v-model="fields.published_at" type="date" required /></label>
      <label>品牌或主体<input v-model.trim="fields.brand" required /></label>
      <label>型号<input v-model.trim="fields.models" placeholder="多个型号用逗号分隔" /></label>
      <label>研判主题<input v-model.trim="fields.theme" required /></label>
      <label class="wb-check"><input v-model="authorizesFiles" type="checkbox" required /> 我有权将此文件用于本工作区分析</label>
      <button class="wb-btn" :disabled="busy || !sourceFile || !authorizesFiles">上传并解析 PDF</button>
    </form>
    <div v-if="artifacts.length" class="wb-stack">
      <label>资料
        <select aria-label="资料" :value="artifactId" :disabled="busy" @change="run(() => selectArtifact($event.target.value))">
          <option value="">选择 PDF</option>
          <option v-for="item in artifacts" :key="item.artifact_id" :value="item.artifact_id">
            {{ item.filename }} · {{ statuses[item.status] || item.status }}
          </option>
        </select>
      </label>
      <template v-if="version">
        <label>原件版本
          <select aria-label="原件版本" :value="version.version_id" :disabled="busy" @change="run(() => selectVersion($event.target.value))">
            <option v-for="item in versions" :key="item.version_id" :value="item.version_id">
              v{{ item.version }} · {{ statuses[item.status] || item.status }}
            </option>
          </select>
        </label>
        <p>{{ version.page_count }} 页 · {{ version.passages.length }} 个片段</p>
        <ul v-if="version.warnings?.length">
          <li v-for="notice in version.warnings" :key="notice">{{ notice }}</li>
        </ul>
        <label v-if="version.passages.length">核对片段
          <select v-model="selectedPassage">
            <option v-for="part in version.passages" :key="part.passage_id" :value="part.passage_id">
              第 {{ part.page }} 页 · {{ part.text.slice(0, 68) }}
            </option>
          </select>
        </label>
        <p v-if="locator?.extraction === 'ocr'" class="wb-muted">OCR 置信度 {{ Math.round(locator.confidence * 100) }}%</p>
        <p v-if="locator" class="wb-evidence-text">{{ locator.text }}</p>
        <WorkbenchPdfPreview v-if="locator" :key="locator.passage_id" :token="token" :locator="locator" />
        <form v-if="mayReview && version.status === 'pending_review'" class="wb-stack" @submit.prevent="review('approve')">
          <label>核对意见<textarea v-model="reason" required maxlength="200" rows="2"></textarea></label>
          <div class="wb-actions">
            <button class="wb-btn wb-primary" :disabled="busy || !reason.trim() || !version.passages.length">确认并纳入证据</button>
            <button class="wb-btn" type="button" :disabled="busy || !reason.trim()" @click="review('reject')">退回 PDF</button>
          </div>
        </form>
      </template>
    </div>
    <p v-else-if="!busy && !mayUpload" class="wb-muted">工作区还没有 PDF。</p>
  </details>
</template>
