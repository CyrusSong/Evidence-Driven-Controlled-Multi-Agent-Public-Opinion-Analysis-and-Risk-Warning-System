<script setup>
import WorkbenchPdfPreview from './WorkbenchPdfPreview.vue'

defineProps({
  items: { type: Array, required: true },
  selected: { type: String, default: '' },
  token: String,
})

function sourceName(item) {
  if (item.applicability === 'different_model') return '其他型号 · 仅作对照'
  if (item.video_locator || item.video_segments?.length) return '视频线索'
  if (item.search_card) return { weather: '天气卡片', calendar: '日历卡片', stock: '行情卡片' }[item.search_card.card_type] || '搜索卡片'
  if (item.source_type === 'official_recall') {
    return item.official_notice_verified ? '已核验召回公告' : '公告来源待核验'
  }
  return {
    public_incident_report: '公开报告 · 待核验',
    authorized_document: '授权材料',
    media_report: '媒体来源',
  }[item.source_type] || '来源记录'
}

function safeUrl(value) {
  return /^https?:\/\//i.test(value || '') ? value : null
}

function pageLocator(item) {
  if (item.locator) return item.locator
  const first = item.passages?.[0]
  if (!first || !item.artifact_id || !item.artifact_version_id) return null
  return { ...first, artifact_id: item.artifact_id, version_id: item.artifact_version_id }
}

function citationKey(item) {
  return JSON.stringify([item.report_id, item.evidence_id, item.locator?.version_id, item.locator?.passage_id, item.video_locator?.segment_id])
}

function videoTime(segment) {
  const seconds = milliseconds => (milliseconds / 1000).toFixed(1)
  return `${seconds(segment.start_ms)}–${seconds(segment.end_ms)} 秒`
}

const extractionNames = { asr: '语音转写', ocr: '画面文字', subtitle: '字幕' }
</script>

<template>
  <div v-if="items.length" class="wb-evidence">
    <details
      v-for="item in items"
      :key="citationKey(item)"
      :open="selected === item.evidence_id"
    >
      <summary>
        <span v-if="item.report_version != null" class="wb-pill">报告 v{{ item.report_version }}</span>
        <span class="wb-pill">{{ sourceName(item) }}</span>
        <strong>{{ item.source_record_id || item.evidence_id }}</strong>
        <span v-if="item.locator?.page">第 {{ item.locator.page }} 页</span>
        <span v-if="item.video_locator">{{ videoTime(item.video_locator) }}</span>
        <time>{{ item.published_at }}</time>
      </summary>
      <p v-if="item.models?.length" class="wb-muted">适用型号 {{ item.models.join('、') }}</p>
      <p v-if="item.video_locator" class="wb-muted">{{ extractionNames[item.video_locator.kind] }} · 按时间码核对原视频</p>
      <p v-if="item.search_card" class="wb-muted">背景资料 · {{ item.search_card.provider }} · 观察时间 {{ item.search_card.observed_at }}</p>
      <p class="wb-evidence-text">{{ item.excerpt || item.text }}</p>
      <WorkbenchPdfPreview v-if="token && pageLocator(item)" :token="token" :locator="pageLocator(item)" />
      <div class="wb-actions">
        <a v-if="safeUrl(item.source_url || item.url)" :href="safeUrl(item.source_url || item.url)" target="_blank" rel="noopener noreferrer">打开来源</a>
        <template v-for="asset in item.assets || []" :key="asset.url">
          <a v-if="safeUrl(asset.url)" :href="safeUrl(asset.url)" target="_blank" rel="noopener noreferrer">{{ asset.caption || '查看图片附件' }}</a>
        </template>
      </div>
    </details>
  </div>
</template>
