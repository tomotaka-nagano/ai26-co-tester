<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import {
  Activity,
  Check,
  CheckCircle2,
  ChevronRight,
  CircleDot,
  FileText,
  FlaskConical,
  Play,
  RefreshCw,
  Send,
  X,
} from '@lucide/vue'
import { api, type ArtifactBundle, type ScenarioProposal, type ScenarioReview, type TestcaseValidationIssue, type VerificationState } from './api'
import ResultTree from './components/ResultTree.vue'
import FeedbackReports from './components/FeedbackReports.vue'
import ScenarioQuestions from './components/ScenarioQuestions.vue'

const verificationId = ref('')
const state = ref<VerificationState>()
const review = ref<ScenarioReview>()
const artifacts = ref<ArtifactBundle>()
const busy = ref(false)
const error = ref('')
const message = ref('')
const approvalReason = ref('')
let pollTimer: number | undefined
let pollInFlight = false
let refreshVersion = 0
let nextRequirementId = 2

const form = ref({
  workflowStepId: 'integration-test-01',
  requirements: [{ id: 1, path: 'C:/dev/ai26/resource/input/pot-spec-v6.pdf' }],
  productPath: 'C:/dev/ai26/ai26-pot-application',
  environmentId: 'ai-gen-test',
  maxRepairRounds: 2,
})

const steps = [
  { id: 1, label: 'シナリオ作成', icon: FileText },
  { id: 2, label: 'テストケース作成', icon: FlaskConical },
  { id: 3, label: 'テスト実行', icon: Play },
  { id: 4, label: '結果承認', icon: CheckCircle2 },
]

const currentStep = computed(() => {
  const status = state.value?.status
  if (!status || ['accepted', 'generating_scenarios', 'reviewing_scenarios'].includes(status)) return 1
  if (state.value?.can_retry_testcase_generation || ['generating_testcases', 'validating_testcases', 'repairing_generated_testcases', 'awaiting_approval'].includes(status)) return 2
  if (['uploading_product', 'executing_tests', 'analyzing_results', 'repairing_testcases'].includes(status)) return 3
  return 4
})

const phaseCopy: Record<VerificationState['status'], { title: string; detail: string; progress: number }> = {
  accepted: { title: '検証を受け付けました', detail: '検証処理の開始を待っています。', progress: 3 },
  generating_scenarios: { title: 'テストシナリオを作成しています', detail: '要求仕様から検証観点を抽出しています。', progress: 12 },
  reviewing_scenarios: { title: 'テストシナリオを確認してください', detail: 'シナリオの修正と確定を待っています。', progress: 25 },
  generating_testcases: { title: 'テストケースを作成しています', detail: '確定したシナリオを実行可能な手順へ変換しています。', progress: 38 },
  validating_testcases: { title: 'テストケースを検証しています', detail: 'MCPのスキーマに適合しているか確認しています。', progress: 42 },
  repairing_generated_testcases: { title: 'テストケースを修正しています', detail: 'スキーマ検証結果に基づいて不正な項目を修正しています。', progress: 44 },
  awaiting_approval: { title: 'テストケースの承認を待っています', detail: '生成したテストケースを確認してください。', progress: 45 },
  uploading_product: { title: 'テスト対象を準備しています', detail: 'テスト対象をシミュレーション環境へ送信しています。', progress: 52 },
  executing_tests: { title: 'テストを実行しています', detail: 'シミュレーション環境でテストケースを実行しています。', progress: 58 },
  analyzing_results: { title: 'テスト結果を分析しています', detail: '実行結果とログから判定理由を整理しています。', progress: 82 },
  repairing_testcases: { title: 'テストケースを修復しています', detail: '分析結果に基づいてテスト手順を修正しています。', progress: 86 },
  awaiting_result_approval: { title: 'テスト結果を確認してください', detail: '最終判定を待っています。', progress: 95 },
  completed: { title: '検証が完了しました', detail: 'すべての検証処理が完了しました。', progress: 100 },
  completed_ok: { title: '検証がOKで完了しました', detail: '検証結果はOKとして確定されました。', progress: 100 },
  completed_ng: { title: '検証がNGで完了しました', detail: '検証結果はNGとして確定されました。', progress: 100 },
  error: { title: '検証中にエラーが発生しました', detail: 'エラー内容を確認してください。', progress: 100 },
  canceled: { title: '検証を中止しました', detail: '検証処理はキャンセルされました。', progress: 100 },
}

const phase = computed(() => state.value ? phaseCopy[state.value.status] : phaseCopy.accepted)
const progress = computed(() => {
  const current = state.value
  if (!current) return phase.value.progress
  if (current.status === 'generating_testcases' && current.progress.total) {
    const ratio = Math.min(current.progress.completed / current.progress.total, 1)
    return Math.round(25 + ratio * 13)
  }
  if (current.status === 'analyzing_results') return Math.min(80 + current.repair_count * 11, 95)
  if (current.status === 'repairing_testcases') return Math.min(78 + current.repair_count * 6, 94)
  if (current.status !== 'executing_tests' || !current.progress.total) return phase.value.progress
  const ratio = Math.min(current.progress.completed / current.progress.total, 1)
  const start = current.repair_count ? Math.min(78 + current.repair_count * 6, 93) : phase.value.progress
  const range = current.repair_count ? Math.min(6, 95 - start) : 20
  return Math.round(start + ratio * range)
})
const progressLabel = computed(() => {
  const value = state.value?.progress
  if (['generating_testcases', 'executing_tests'].includes(state.value?.status ?? '') && value?.total) return `${value.completed} / ${value.total} 件`
  return `${progress.value}%`
})
const progressActive = computed(() => !terminal.value && !['reviewing_scenarios', 'awaiting_approval', 'awaiting_result_approval', 'error', 'canceled'].includes(state.value?.status ?? ''))
const validationIssues = computed<TestcaseValidationIssue[]>(() => {
  const details = state.value?.error_details?.details
  return Array.isArray(details) ? details : []
})
const errorReason = computed(() => {
  const details = state.value?.error_details?.details
  if (!details || Array.isArray(details) || typeof details !== 'object') return ''
  return typeof details.reason === 'string' ? details.reason : JSON.stringify(details)
})

const pendingProposals = computed(() => review.value?.proposals.filter((item) => item.status === 'pending') ?? [])
const questions = computed(() => review.value?.questions ?? [])
const terminal = computed(() => state.value?.status.startsWith('completed'))

async function run(action: (isCurrent: () => boolean) => Promise<void>, background = false) {
  if (busy.value || (background && pollInFlight)) return
  if (background) {
    pollInFlight = true
  } else {
    busy.value = true
    refreshVersion++
  }
  const version = refreshVersion
  const isCurrent = () => !background || version === refreshVersion
  error.value = ''
  try {
    await action(isCurrent)
  } catch (reason) {
    if (isCurrent()) error.value = reason instanceof Error ? reason.message : String(reason)
  } finally {
    if (background) pollInFlight = false
    else busy.value = false
  }
}

function addRequirement() {
  form.value.requirements.push({ id: nextRequirementId++, path: '' })
}

async function createVerification() {
  await run(async () => {
    const paths = form.value.requirements.map(({ path }) => path.trim())
    if (paths.some((path) => !path)) throw new Error('要求仕様書のパスをすべて入力してください。')
    const response = await api.create({
      workflow_step_id: form.value.workflowStepId,
      source_documents: paths.map((path, index) => ({
        type: 'requirement_spec',
        title: paths.length === 1 ? '要求仕様書' : `要求仕様書 ${index + 1}`,
        artifact: { path },
      })),
      product: { path: form.value.productPath },
      test_environment_id: form.value.environmentId,
      idempotency_key: `${form.value.workflowStepId}-${Date.now()}`,
      review_scenarios: true,
      require_result_approval: true,
      max_repair_rounds: form.value.maxRepairRounds,
    })
    verificationId.value = response.verification_id
    window.history.replaceState(null, '', `?verification=${encodeURIComponent(verificationId.value)}`)
    await refresh()
    startPolling()
  })
}

async function refresh(isCurrent = () => true) {
  const id = verificationId.value
  if (!id) return
  const nextState = await api.state(id)
  if (!isCurrent()) return
  state.value = nextState
  if (nextState.status === 'reviewing_scenarios') {
    const nextReview = await api.scenarios(id)
    if (!isCurrent()) return
    review.value = nextReview
  }
  if (['awaiting_result_approval', 'completed', 'completed_ok', 'completed_ng'].includes(nextState.status)) {
    const nextArtifacts = await api.artifacts(id)
    if (!isCurrent()) return
    artifacts.value = nextArtifacts
  }
  if (terminal.value || nextState.status === 'error') stopPolling()
}

function startPolling() {
  stopPolling()
  pollTimer = window.setInterval(() => run(refresh, true), 1500)
}

function stopPolling() {
  refreshVersion++
  if (pollTimer) window.clearInterval(pollTimer)
  pollTimer = undefined
}

async function sendMessage() {
  const content = message.value.trim()
  if (!content) return
  await refineScenarios({ message: content })
}

async function refineScenarios(input: { message: string } | { answers: Record<string, string> }) {
  const revision = review.value?.revision
  if (!revision) return
  await run(async () => {
    const response = await api.refine(verificationId.value, input, revision)
    review.value = 'questions' in response ? response : await api.scenarios(verificationId.value)
    if ('message' in input) message.value = ''
  })
}

function submitAnswers(answers: Record<string, string>) {
  return refineScenarios({ answers })
}

async function decideProposal(proposal: ScenarioProposal, action: 'accept' | 'reject') {
  await run(async () => {
    await api.proposal(verificationId.value, proposal.proposal_id, action)
    review.value = await api.scenarios(verificationId.value)
  })
}

async function approveScenarios() {
  await run(async () => {
    await api.approveScenarios(verificationId.value)
    review.value = undefined
    await refresh()
    startPolling()
  })
}

async function approveResult(action: string) {
  await run(async () => {
    await api.approveResult(verificationId.value, action, approvalReason.value)
    approvalReason.value = ''
    if (['restart_from_scenarios', 'restart_from_execution', 'retry_testcase_generation'].includes(action)) startPolling()
    await refresh()
  })
}

function resetVerification() {
  stopPolling()
  state.value = undefined
  artifacts.value = undefined
  review.value = undefined
  verificationId.value = ''
  window.history.replaceState(null, '', window.location.pathname)
}

onMounted(() => {
  const id = new URLSearchParams(window.location.search).get('verification')
  if (!id) return
  verificationId.value = id
  run(async () => {
    await refresh()
    if (!terminal.value && state.value?.status !== 'error') startPolling()
  })
})
onUnmounted(stopPolling)
</script>

<template>
  <div class="shell">
    <header class="topbar">
      <div class="brand-mark">CT</div>
      <div>
        <strong>Co-Test Workspace</strong>
        <span>結合検証オーケストレーター</span>
      </div>
      <div class="topbar-status">
        <CircleDot :size="15" />
        {{ state?.status ?? '準備完了' }}
      </div>
    </header>

    <aside class="rail">
      <div class="rail-heading">検証工程</div>
      <button v-for="step in steps" :key="step.id" class="step" :class="{ active: currentStep === step.id, done: currentStep > step.id }">
        <span class="step-index"><Check v-if="currentStep > step.id" :size="15" /><component :is="step.icon" v-else :size="17" /></span>
        <span><small>STEP {{ step.id }}</small>{{ step.label }}</span>
        <ChevronRight :size="16" />
      </button>
      <div v-if="verificationId" class="job-meta">
        <small>VERIFICATION ID</small>
        <code>{{ verificationId }}</code>
        <button class="icon-button" title="状態を更新" @click="run(refresh)"><RefreshCw :size="16" /></button>
      </div>
    </aside>

    <main class="workspace">
      <div v-if="error" class="error-banner">{{ error }}</div>

      <section v-if="!state" class="setup-panel">
        <div class="section-heading">
          <span class="eyebrow">NEW VERIFICATION</span>
          <h1>結合検証を開始</h1>
          <p>入力資料と実行環境を指定し、AIと共同で検証を進めます。</p>
        </div>
        <form class="setup-form" @submit.prevent="createVerification">
          <label>工程ID<input v-model="form.workflowStepId" required /></label>
          <div class="wide requirement-fields">
            <div v-for="(requirement, index) in form.requirements" :key="requirement.id" class="requirement-row">
              <label>
                {{ index === 0 ? '要求仕様書' : `要求仕様書 ${index + 1}` }}
                <input v-model.trim="requirement.path" required />
              </label>
              <button
                v-if="form.requirements.length > 1"
                type="button"
                :aria-label="`要求仕様書 ${index + 1} を削除`"
                @click="form.requirements.splice(index, 1)"
              >削除</button>
            </div>
            <button type="button" class="requirement-add" @click="addRequirement">要求仕様書を追加</button>
          </div>
          <label class="wide">テスト対象ソフトウェア<input v-model="form.productPath" required /></label>
          <label>テスト環境<select v-model="form.environmentId"><option value="ai-gen-test">AI Gen Test MCP</option><option value="local">Local command runner</option></select></label>
          <label>自動修復上限<input v-model.number="form.maxRepairRounds" type="number" min="0" max="10" /></label>
          <button class="primary wide" :disabled="busy"><Play :size="17" />検証を開始</button>
        </form>
      </section>

      <template v-else>
        <section class="status-strip">
          <div><span>現在の工程</span><strong>{{ steps[currentStep - 1]?.label }}</strong></div>
          <div><span>進捗</span><strong>{{ progressLabel }}</strong></div>
          <div><span>Agent round</span><strong>{{ state.agent_round }} / {{ state.max_rounds }}</strong></div>
          <div><span>Repair</span><strong>{{ state.repair_count }}</strong></div>
          <div class="progress-track" :class="{ 'is-active': progressActive }" role="progressbar" aria-label="検証進捗" aria-valuemin="0" aria-valuemax="100" :aria-valuenow="progress"><i :style="{ width: `${progress}%` }"></i></div>
        </section>

        <section v-if="state.status === 'reviewing_scenarios' && review" class="review-layout">
          <div class="scenario-pane">
            <div class="pane-heading"><div><span class="eyebrow">REVISION {{ review.revision }}</span><h2>テストシナリオ</h2></div><span class="count">{{ review.scenarios.length }}件</span></div>
            <article v-for="(scenario, index) in review.scenarios" :key="index" class="scenario-row">
              <span class="number">{{ String(index + 1).padStart(2, '0') }}</span>
              <div><h3>{{ scenario.summary }}</h3><ul><li v-for="viewpoint in scenario.viewpoints" :key="viewpoint">{{ viewpoint }}</li></ul></div>
            </article>
            <p v-if="questions.length > 0" class="question-source">要求の確認項目が解決するまで確定できません。</p>
            <button class="primary approve" :disabled="busy || questions.length > 0 || pendingProposals.length > 0" @click="approveScenarios"><CheckCircle2 :size="18" />シナリオを確定</button>
          </div>

          <div class="conversation-pane">
            <div class="pane-heading"><div><span class="eyebrow">COLLABORATION</span><h2>AIレビュー</h2></div></div>
            <div class="messages">
              <div v-if="review.messages.length === 0 && questions.length === 0" class="empty-message">修正したい観点を入力してください。</div>
              <div v-for="item in review.messages" :key="item.created_at" class="message" :class="item.role">{{ item.content }}</div>
            </div>
            <article v-for="proposal in pendingProposals" :key="proposal.proposal_id" class="proposal">
              <strong>変更提案</strong><p>{{ proposal.reason }}</p>
              <div v-for="change in proposal.changes" :key="change.index" class="change"><span :class="change.operation">{{ change.operation }}</span><b>#{{ change.index + 1 }}</b>{{ change.after?.summary ?? change.before?.summary }}</div>
              <p v-if="proposal.changes.length === 0">シナリオ本文の変更はありません。</p>
              <p v-if="questions.length > 0">提案を採用すると、確認項目への回答が反映されます。</p>
              <div class="proposal-actions"><button title="提案を却下" :disabled="busy" @click="decideProposal(proposal, 'reject')"><X :size="17" />却下</button><button class="accept" title="提案を採用" :disabled="busy" @click="decideProposal(proposal, 'accept')"><Check :size="17" />採用</button></div>
            </article>
            <ScenarioQuestions v-if="questions.length > 0" v-show="pendingProposals.length === 0"
              :key="questions.map((item) => item.question_id).join(':')"
              :questions="questions" :disabled="busy || pendingProposals.length > 0" @submit="submitAnswers" />
            <form v-else class="composer" @submit.prevent="sendMessage"><textarea v-model="message" placeholder="例: 異常系の観点を追加してください" rows="3"></textarea><button class="icon-button send" title="メッセージを送信" :disabled="busy"><Send :size="18" /></button></form>
          </div>
        </section>

        <section v-else-if="state.status === 'awaiting_result_approval' || terminal" class="result-panel">
          <div class="section-heading"><span class="eyebrow">{{ terminal ? 'VERIFICATION RESULT' : 'HUMAN DECISION' }}</span><h1>{{ terminal ? phase.title : 'テスト結果を承認' }}</h1></div>
          <div v-if="artifacts?.result_analyses.length" class="analysis">
            <Activity :size="21" /><div><strong>{{ artifacts.result_analyses.at(-1)?.summary }}</strong><p>{{ artifacts.result_analyses.at(-1)?.recommendation }}</p></div><span>{{ Math.round((artifacts.result_analyses.at(-1)?.confidence ?? 0) * 100) }}%</span>
          </div>
          <div class="result-metrics"><div><span>テストケース</span><strong>{{ artifacts?.testcases.length ?? 0 }}</strong></div><div><span>実行ラウンド</span><strong>{{ artifacts?.execution_log_paths.length ?? 0 }}</strong></div><div><span>自動修復</span><strong>{{ state.repair_count }}</strong></div></div>
          <ResultTree v-if="artifacts" :artifacts="artifacts" />
          <div class="audit-grid">
            <section class="audit-list">
              <h2>実行ラウンド</h2>
              <article v-for="item in artifacts?.execution_rounds" :key="item.round_number">
                <span>ROUND {{ item.round_number }}</span>
                <strong :class="item.verdict.toLowerCase()">{{ item.verdict }}</strong>
                <small>ケース版 {{ item.testcase_revision }}</small>
                <small>OK {{ item.counts.passed }} / NG {{ item.counts.failed }} / 実行不能 {{ item.counts.unable }}</small>
              </article>
            </section>
            <section class="audit-list">
              <h2>テストケース版</h2>
              <article v-for="item in artifacts?.testcase_revisions" :key="item.revision">
                <span>REVISION {{ item.revision }}</span>
                <strong>{{ item.created_by === 'ai_repair' ? 'AI修復' : '初期生成' }}</strong>
                <small v-if="item.parent_revision">親版 {{ item.parent_revision }}</small>
                <code>{{ item.sha256.slice(0, 12) }}</code>
              </article>
            </section>
          </div>
          <template v-if="!terminal">
            <label class="reason">判断理由<textarea v-model="approvalReason" rows="3" placeholder="実行判定と異なる判断をする場合は必須です"></textarea></label>
            <div class="decision-row">
              <button :disabled="busy" @click="approveResult('restart_from_scenarios')"><RefreshCw :size="18" />シナリオからやり直す</button>
              <button :disabled="busy" @click="approveResult('restart_from_execution')"><RefreshCw :size="18" />テスト実行からやり直す</button>
              <button class="danger" :disabled="busy" @click="approveResult('complete_ng')"><X :size="18" />NGで完了</button>
              <button class="primary" :disabled="busy" @click="approveResult('complete_ok')"><Check :size="18" />OKで完了</button>
            </div>
          </template>
          <button v-else class="secondary" @click="resetVerification">新しい検証を開始</button>
        </section>

        <section v-else-if="state.status === 'error'" class="error-panel">
          <X :size="38" class="error-icon" />
          <span class="eyebrow">VERIFICATION ERROR</span>
          <h1>検証中にエラーが発生しました</h1>
          <div class="error-summary">
            <strong>{{ state.error_details?.code ?? 'INTERNAL_ERROR' }}</strong>
            <p>{{ state.error_details?.message ?? state.error ?? '原因を特定できませんでした。' }}</p>
          </div>
          <div v-if="validationIssues.length" class="validation-issues">
            <article v-for="(issue, index) in validationIssues" :key="`${issue.field}-${index}`">
              <div><span>{{ issue.code }}</span><code>{{ issue.field }}</code></div>
              <p>{{ issue.message }}</p>
              <small v-if="issue.received !== undefined">受信値: {{ JSON.stringify(issue.received) }}</small>
            </article>
          </div>
          <p v-if="errorReason" class="error-fallback">詳細: {{ errorReason }}</p>
          <p v-else-if="!validationIssues.length" class="error-fallback">{{ state.error }}</p>
          <div v-if="state.can_retry_testcase_generation" class="decision-row">
            <button :disabled="busy" @click="approveResult('retry_testcase_generation')"><RefreshCw :size="18" />テストケース生成を再試行</button>
          </div>
        </section>

        <section v-else class="running-panel">
          <Activity :size="38" class="pulse" /><span class="eyebrow">PROCESSING</span><h1>{{ phase.title }}</h1><p>{{ state.remote_phase || phase.detail }}</p>
          <div class="large-progress" :class="{ 'is-active': progressActive }" role="progressbar" aria-label="検証進捗" aria-valuemin="0" aria-valuemax="100" :aria-valuenow="progress"><i :style="{ width: `${progress}%` }"></i></div>
          <button v-if="terminal" class="secondary" @click="resetVerification">新しい検証を開始</button>
        </section>
        <FeedbackReports :key="verificationId" :verification-id="verificationId" :status="state.status" :updated-at="state.updated_at" />
      </template>
    </main>
  </div>
</template>
