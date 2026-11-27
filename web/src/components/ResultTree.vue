<script setup lang="ts">
import { computed, ref } from 'vue'
import { Check, ChevronDown, ChevronRight, ChevronsDownUp, ChevronsUpDown, CircleHelp, Clock, Minus, X } from '@lucide/vue'
import type { ArtifactBundle, ResultAssertion, ResultCase, ResultStep } from '../api'

const props = defineProps<{ artifacts: ArtifactBundle }>()
type Status = 'passed' | 'failed' | 'timeout' | 'skipped' | 'not_run' | 'unknown'
type CaseNode = { key: string; name: string; description?: string; scenarioId?: string | null; status: Status; message?: string; steps: StepNode[] }
type StepNode = { key: string; index: number; status: Status; data: ResultStep }
const labels: Record<Status, string> = { passed: 'OK', failed: 'NG', timeout: 'タイムアウト', skipped: 'スキップ', not_run: '未実行', unknown: '結果不明' }
const icons = { passed: Check, failed: X, timeout: Clock, skipped: Minus, not_run: Minus, unknown: CircleHelp }
const selectedRound = ref('')
const failuresOnly = ref(false)
const expanded = ref<Record<string, boolean>>({})

function statusOf(value?: string): Status {
  if (['pass', 'passed'].includes(value ?? '')) return 'passed'
  if (['fail', 'failed', 'error'].includes(value ?? '')) return 'failed'
  if (value === 'timeout') return 'timeout'
  if (['skipped', 'cancelled', 'canceled'].includes(value ?? '')) return 'skipped'
  return value ? 'unknown' : 'not_run'
}

function isFailure(status: Status) {
  return status === 'failed' || status === 'timeout'
}

function aggregate(statuses: Status[]): Status {
  if (statuses.includes('failed')) return 'failed'
  if (statuses.includes('timeout')) return 'timeout'
  if (!statuses.length || statuses.every((status) => status === 'not_run')) return 'not_run'
  if (statuses.every((status) => status === 'passed')) return 'passed'
  return 'unknown'
}

function caseNode(result: ResultCase, definitions: ResultCase[], key: string, snapshot: boolean): CaseNode {
  const matches = definitions.filter((item) => result.testcase_id ? item.testcase_id === result.testcase_id : item.name === result.name)
  const definition = matches.length === 1 ? matches[0] : undefined
  const status = statusOf(result.status)
  const planned = snapshot ? definition?.steps ?? [] : []
  const steps = result.steps ?? []
  const indices = new Set([...planned.map((_, index) => index), ...steps.map((step, index) => step.index ?? index)])
  return {
    key, name: result.name ?? definition?.name ?? '名称なし', description: result.description ?? definition?.description,
    scenarioId: result.scenario_id ?? definition?.scenario_id, status, message: result.error || result.message,
    steps: [...indices].sort((left, right) => left - right).map((index) => {
      const executed = steps.find((step, position) => (step.index ?? position) === index)
      const data = { ...planned[index], ...executed } as ResultStep
      const failedAssertion = data.assertions?.some((assertion) => assertion.passed === false)
      return { key: `${key}-step-${index}`, index, data, status: failedAssertion ? 'failed' : executed ? statusOf(executed.status) : 'not_run' }
    }),
  }
}

const rounds = computed(() => (props.artifacts.execution_logs ?? []).flatMap((log) => {
  const batches = log.entries.some((entry) => entry.result)
    ? log.entries.map((entry, index) => ({ key: `${log.round_number}-${index}`, label: `実行 ${log.round_number} / Agent ${entry.round ?? index + 1}`, cases: entry.result?.scenarios ?? [], definitions: entry.testcases, snapshot: !!entry.testcases }))
    : [{ key: `${log.round_number}-0`, label: `実行 ${log.round_number}`, cases: log.entries, definitions: undefined, snapshot: false }]
  return batches.map((batch) => ({
    key: batch.key, label: batch.label,
    cases: batch.cases.map((item, index) => caseNode(item, batch.definitions ?? props.artifacts.testcases, `${batch.key}-${index}`, batch.snapshot)),
  }))
}))
const activeRound = computed(() => rounds.value.find((round) => round.key === selectedRound.value) ?? rounds.value.at(-1))
const groups = computed(() => {
  const cases = activeRound.value?.cases ?? props.artifacts.testcases.map((item, index) => caseNode({ ...item, steps: undefined }, props.artifacts.testcases, `unrun-${index}`, true))
  const known = props.artifacts.scenarios ?? []
  const nodes = known.map((scenario) => ({ key: scenario.scenario_id, name: scenario.summary, cases: cases.filter((item) => item.scenarioId === scenario.scenario_id) }))
  const unmatched = cases.filter((item) => !known.some((scenario) => scenario.scenario_id === item.scenarioId))
  if (unmatched.length) nodes.push({ key: 'unlinked', name: '追加テスト・シナリオ対応未設定', cases: unmatched })
  return nodes.map((node) => ({ ...node, status: aggregate(node.cases.map((item) => item.status)), failures: node.cases.filter((item) => isFailure(item.status)).length }))
})
const visibleGroups = computed(() => groups.value.filter((group) => !failuresOnly.value || group.failures > 0).map((group) => ({ ...group, cases: group.cases.filter((item) => !failuresOnly.value || isFailure(item.status)) })))
const failedCount = computed(() => groups.value.reduce((total, group) => total + group.failures, 0))

function isOpen(key: string, status: Status) {
  return expanded.value[key] ?? isFailure(status)
}

function toggle(key: string, status: Status) {
  expanded.value[key] = !isOpen(key, status)
}

function expandAll(open: boolean) {
  for (const group of groups.value) {
    expanded.value[group.key] = open
    for (const item of group.cases) {
      expanded.value[item.key] = open
      for (const step of item.steps) expanded.value[step.key] = open
    }
  }
}

function valueText(value: unknown): string {
  return value === undefined ? '記録なし' : JSON.stringify(value)
}

function assertionStatus(assertion: ResultAssertion): Status {
  return assertion.passed === true ? 'passed' : assertion.passed === false ? 'failed' : 'unknown'
}
</script>

<template>
  <section class="result-tree" aria-label="テスト結果ツリー">
    <div class="tree-heading"><h2>検証結果の詳細</h2><span class="failure-count">NG {{ failedCount }}件</span></div>
    <div class="tree-toolbar">
      <label v-if="rounds.length">実行ラウンド<select :value="activeRound?.key" @change="selectedRound = ($event.target as HTMLSelectElement).value"><option v-for="round in rounds" :key="round.key" :value="round.key">{{ round.label }}</option></select></label>
      <label class="tree-filter"><input v-model="failuresOnly" type="checkbox" />NGのみ</label>
      <button class="icon-button" title="すべて展開" aria-label="すべて展開" @click="expandAll(true)"><ChevronsUpDown :size="17" /></button>
      <button class="icon-button" title="すべて折りたたむ" aria-label="すべて折りたたむ" @click="expandAll(false)"><ChevronsDownUp :size="17" /></button>
    </div>
    <p v-if="!activeRound" class="tree-empty">実行結果はまだありません。</p>
    <p v-else-if="!visibleGroups.length" class="tree-empty">{{ failuresOnly ? 'NGのテストケースはありません。' : 'テストケースはありません。' }}</p>
    <div v-for="group in visibleGroups" :key="group.key" class="tree-group">
      <button class="tree-row scenario-node" :aria-expanded="isOpen(group.key, group.status)" @click="toggle(group.key, group.status)">
        <component :is="isOpen(group.key, group.status) ? ChevronDown : ChevronRight" :size="16" />
        <span class="node-title"><small>シナリオ</small>{{ group.name }}</span>
        <span class="node-count">{{ group.cases.length }}件</span><span class="result-status" :class="group.status"><component :is="icons[group.status]" :size="14" />{{ labels[group.status] }}</span>
      </button>
      <div v-if="isOpen(group.key, group.status)" class="tree-branch">
        <p v-if="!group.cases.length" class="tree-empty">このラウンドでは実行されていません。</p>
        <div v-for="item in group.cases" :key="item.key" class="case-node">
          <button class="tree-row" :aria-expanded="isOpen(item.key, item.status)" @click="toggle(item.key, item.status)">
            <component :is="isOpen(item.key, item.status) ? ChevronDown : ChevronRight" :size="16" />
            <span class="node-title"><small>テストケース</small>{{ item.name }}</span>
            <span class="result-status" :class="item.status"><component :is="icons[item.status]" :size="14" />{{ labels[item.status] }}</span>
          </button>
          <div v-if="isOpen(item.key, item.status)" class="tree-branch">
            <p v-if="item.description" class="node-description">{{ item.description }}</p>
            <p v-if="item.message" class="failure-message">{{ item.message }}</p>
            <p v-if="!item.steps.length" class="tree-empty">ステップの実行記録はありません。</p>
            <div v-for="step in item.steps" :key="step.key">
              <button class="tree-row step-node" :aria-expanded="isOpen(step.key, step.status)" @click="toggle(step.key, step.status)">
                <component :is="isOpen(step.key, step.status) ? ChevronDown : ChevronRight" :size="16" />
                <span class="node-title"><small>ステップ {{ step.index + 1 }}<template v-if="step.data.triggered_at != null"> · {{ step.data.triggered_at }}秒</template></small>{{ step.data.description }}</span>
                <span class="result-status" :class="step.status"><component :is="icons[step.status]" :size="14" />{{ labels[step.status] }}</span>
              </button>
              <div v-if="isOpen(step.key, step.status)" class="step-details">
                <p v-if="step.data.error || step.data.message" class="failure-message">{{ step.data.error || step.data.message }}</p>
                <div v-if="step.data.actions?.length" class="step-actions"><strong>操作</strong><code v-for="(action, index) in step.data.actions" :key="index">{{ JSON.stringify(action) }}</code></div>
                <div v-for="(assertion, index) in step.data.assertions" :key="index" class="assertion" :class="{ 'assertion-failed': assertion.passed === false }">
                  <div class="assertion-heading"><code>{{ assertion.field }} {{ assertion.op }}</code><span class="result-status" :class="assertionStatus(assertion)">{{ labels[assertionStatus(assertion)] }}</span></div>
                  <dl><div><dt>期待値</dt><dd>{{ valueText(assertion.expected) }}</dd></div><div><dt>実際値</dt><dd>{{ valueText(assertion.actual) }}</dd></div></dl>
                  <p v-if="assertion.message" class="failure-message">{{ assertion.message }}</p>
                </div>
                <p v-if="!step.data.assertions?.length" class="tree-empty">判定項目の記録はありません。</p>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>
  </section>
</template>

<style scoped>
.result-tree { margin:24px 0; border-top:1px solid var(--line); min-width:0; }
.tree-heading { display:flex; align-items:center; justify-content:space-between; gap:12px; padding:18px 0 12px; }
.tree-heading h2 { font-size:18px; }
.failure-count { color:var(--red); font-size:13px; font-weight:700; }
.tree-toolbar { display:flex; align-items:flex-end; flex-wrap:wrap; gap:10px; padding:0 0 16px; }
.tree-toolbar label:first-child:not(.tree-filter) { min-width:190px; flex:1; }
.tree-toolbar select { padding:7px; }
.tree-filter { flex-direction:row; align-items:center; align-self:center; white-space:nowrap; }
.tree-filter input { width:16px; height:16px; accent-color:var(--green); }
.tree-group { border-top:1px solid var(--line); }
.tree-row { display:flex; justify-content:flex-start; width:100%; gap:8px; padding:12px 6px; border:0; border-radius:0; background:transparent; text-align:left; }
.tree-row:hover { background:#f3f7f4; }
.tree-row:focus-visible { outline:2px solid var(--green); outline-offset:-2px; }
.tree-row>svg { flex-shrink:0; }
.scenario-node { background:#f5f7f4; }
.node-title { flex:1; min-width:0; overflow-wrap:anywhere; font-size:13px; line-height:1.5; }
.node-title small { display:block; color:var(--muted); font-size:10px; font-weight:500; }
.node-count { font-size:11px; color:var(--muted); white-space:nowrap; }
.result-status { display:inline-flex; align-items:center; justify-content:center; gap:3px; flex-shrink:0; font-size:11px; font-weight:700; padding:3px 5px; border-radius:3px; background:#eef0ee; color:var(--muted); white-space:nowrap; }
.result-status.passed { color:var(--green); background:var(--green-soft); }
.result-status.failed { color:var(--red); background:#fae9e7; }
.result-status.timeout { color:#87500d; background:#fff1d7; }
.tree-branch { margin-left:14px; padding-left:10px; border-left:1px solid var(--line); }
.case-node+.case-node { border-top:1px solid var(--line); }
.step-node { border-top:1px solid #edf0ed; }
.step-details { padding:4px 8px 16px 24px; }
.node-description,.tree-empty { padding:8px 6px; font-size:12px; line-height:1.6; color:var(--muted); overflow-wrap:anywhere; }
.assertion { padding:10px 0; border-bottom:1px solid var(--line); min-width:0; }
.assertion-failed { border-left:3px solid var(--red); padding-left:10px; }
.assertion-heading { display:flex; justify-content:space-between; align-items:flex-start; gap:8px; }
code { font-size:12px; overflow-wrap:anywhere; white-space:pre-wrap; }
dl { display:grid; grid-template-columns:1fr 1fr; gap:10px; margin:8px 0 0; }
dt { color:var(--muted); font-size:10px; }
dd { margin:3px 0 0; font-size:13px; overflow-wrap:anywhere; white-space:pre-wrap; }
.failure-message { margin-top:7px; color:var(--red); font-size:12px; line-height:1.6; overflow-wrap:anywhere; }
.step-actions { display:flex; flex-direction:column; gap:5px; padding-bottom:8px; }
.step-actions strong { font-size:11px; color:var(--muted); }
@media (max-width:560px) { .tree-branch { margin-left:5px; padding-left:5px; }.tree-row { gap:5px; padding:10px 3px; }.node-title { font-size:12px; }.node-count { display:none; }.step-details { padding-left:8px; }.result-status { font-size:10px; }.tree-toolbar label:first-child:not(.tree-filter) { min-width:0; flex-basis:100%; }dl { grid-template-columns:1fr; } }
</style>