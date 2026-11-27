<script setup lang="ts">
import { computed, onUnmounted, ref, watch } from 'vue'
import { api, type FeedbackReportState, type VerificationStatus } from '../api'

const props = defineProps<{
  verificationId: string
  status: VerificationStatus
  updatedAt: string
}>()
const reports = ref<FeedbackReportState[]>([])
const error = ref('')
const busy = ref(false)
const downloading = ref(false)
const loaded = ref(false)
const generating = computed(() => reports.value.some((report) => report.status === 'generating'))
const allowed = computed(() => ['awaiting_result_approval', 'completed', 'completed_ok', 'completed_ng', 'error'].includes(props.status))
const labels = { generating: '生成中', completed: '生成完了', failed: '生成失敗' }
let timer: number | undefined
let active = true
let requestVersion = 0

function scheduleRefresh() {
  window.clearTimeout(timer)
  if (active && generating.value) timer = window.setTimeout(refresh, 1500)
}

async function refresh() {
  const version = ++requestVersion
  window.clearTimeout(timer)
  try {
    const result = await api.feedbackReports(props.verificationId)
    if (active && version === requestVersion) {
      reports.value = result
      loaded.value = true
      error.value = ''
    }
  } catch (reason) {
    if (active && version === requestVersion) error.value = reason instanceof Error ? reason.message : String(reason)
  } finally {
    if (version === requestVersion) scheduleRefresh()
  }
}

async function generate() {
  ++requestVersion
  busy.value = true
  error.value = ''
  try {
    const report = await api.createFeedbackReport(props.verificationId)
    if (active) reports.value = [report, ...reports.value]
    scheduleRefresh()
  } catch (reason) {
    if (active) error.value = reason instanceof Error ? reason.message : String(reason)
  } finally {
    busy.value = false
  }
}

async function download(report: FeedbackReportState, format: 'markdown' | 'json') {
  downloading.value = true
  error.value = ''
  try {
    const blob = await api.downloadFeedbackReport(props.verificationId, report.report_id, format)
    const url = URL.createObjectURL(blob)
    const link = document.createElement('a')
    link.href = url
    link.download = `feedback-report-${report.report_id}.${format === 'markdown' ? 'md' : 'json'}`
    link.click()
    window.setTimeout(() => URL.revokeObjectURL(url), 1000)
  } catch (reason) {
    if (active) error.value = reason instanceof Error ? reason.message : String(reason)
  } finally {
    downloading.value = false
  }
}

watch(() => props.updatedAt, refresh, { immediate: true })
onUnmounted(() => {
  active = false
  window.clearTimeout(timer)
})
</script>

<template>
  <section class="feedback-panel" aria-label="フィードバックレポート">
    <div class="feedback-heading">
      <div><h2>フィードバックレポート</h2><p>要求と実行記録を根拠に、製品・テスト環境への修正提案をまとめます。</p></div>
      <button class="primary" :disabled="!allowed || !loaded || busy || generating" @click="generate">
        {{ busy || generating ? 'レポート生成中' : reports.length ? 'レポートを再生成' : 'レポートを生成' }}
      </button>
    </div>
    <p v-if="!allowed">結果承認待ち・完了・エラー終了後に生成できます。過去のレポートは引き続き参照できます。</p>
    <p>AIによる提案です。原因や修正内容は担当者が確認してください。再生成しても以前の版は残ります。</p>
    <div v-if="error" class="error-banner" role="alert">{{ error }}</div>
    <button class="feedback-refresh" @click="refresh">レポート履歴を更新</button>
    <p v-if="!loaded && !error" role="status">履歴を読み込んでいます。</p>
    <article v-for="report in reports" :key="report.report_id" class="feedback-entry">
      <div class="feedback-meta">
        <strong role="status">{{ labels[report.status] }}</strong>
        <span>cycle {{ report.cycle_number }} / {{ report.created_at }}</span>
        <span>生成時点: {{ report.source_status }}</span>
        <span v-if="report.stale" class="feedback-stale">最新の検証状態と異なります</span>
        <span v-if="report.source_status === 'awaiting_result_approval'">承認前のレポート</span>
      </div>
      <code>{{ report.report_id }}</code>
      <p v-if="report.progress_message" role="status">{{ report.progress_message }}</p>
      <p v-if="report.error" class="feedback-failure" role="alert">{{ report.error }}</p>
      <p v-if="report.status === 'failed'">検証結果は変更されていません。原因を確認し、レポートを再生成してください。</p>
      <div v-if="report.status === 'completed'" class="feedback-downloads">
        <button :disabled="downloading" @click="download(report, 'markdown')">Markdownをダウンロード</button>
        <button :disabled="downloading" @click="download(report, 'json')">JSONをダウンロード</button>
      </div>
    </article>
  </section>
</template>

<style scoped>
.feedback-panel { max-width:940px; margin:24px auto; padding:24px; border:1px solid var(--line); background:white; border-radius:4px; overflow-wrap:anywhere; }
.feedback-heading { display:flex; flex-wrap:wrap; align-items:start; justify-content:space-between; gap:16px; }
h2 { font-size:20px; margin-bottom:8px; }
p { font-size:12px; color:var(--muted); line-height:1.6; margin:8px 0; }
.feedback-refresh { font-size:12px; margin:8px 0; }
.feedback-entry { border-top:1px solid var(--line); padding:16px 0; }
.feedback-meta,.feedback-downloads { display:flex; flex-wrap:wrap; gap:8px 16px; align-items:center; }
.feedback-meta span,code { font-size:11px; }
code { display:block; margin-top:8px; }
.feedback-stale { color:var(--amber); font-weight:700; }
.feedback-failure { color:var(--red); }
.feedback-downloads { margin-top:12px; }
@media(max-width:600px) { .feedback-panel { padding:16px; }.feedback-downloads button { width:100%; } }
</style>
