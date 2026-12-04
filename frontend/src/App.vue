<script setup>
import { ref } from 'vue'
import LeadSearchView from './views/LeadSearchView.vue'
import WorkbenchView from './views/WorkbenchView.vue'
import { workbenchRequest } from './services/workbenchApi.js'

const page = ref('workbench')
const token = ref('')
const searchMode = ref('unknown')
const searchStatus = ref(null)
const searchError = ref('')

async function openSearch() {
  page.value = 'search'
  if (searchMode.value === 'loading') return
  searchMode.value = 'loading'
  searchError.value = ''
  try {
    searchStatus.value = await workbenchRequest('/workbench/lead-search/status')
    searchMode.value = 'ready'
  } catch (failure) {
    searchError.value = failure.message
    searchMode.value = 'error'
  }
}
</script>

<template>
  <nav class="workspace-nav" aria-label="主导航">
    <strong>见微研判</strong>
    <button :aria-current="page === 'workbench' ? 'page' : null" @click="page = 'workbench'">研判工作台</button>
    <button :aria-current="page === 'search' ? 'page' : null" @click="openSearch">公开线索搜索</button>
  </nav>
  <main>
    <WorkbenchView v-show="page === 'workbench'" @token-change="token = $event" />
    <LeadSearchView v-if="page === 'search'" :mode="searchMode" :status="searchStatus"
      :status-error="searchError" :token="token" @retry="openSearch" @connect-workbench="page = 'workbench'" />
  </main>
</template>
