export type VerificationStatus =
  | 'accepted'
  | 'generating_scenarios'
  | 'reviewing_scenarios'
  | 'generating_testcases'
  | 'validating_testcases'
  | 'repairing_generated_testcases'
  | 'awaiting_approval'
  | 'uploading_product'
  | 'executing_tests'
  | 'analyzing_results'
  | 'repairing_testcases'
  | 'awaiting_result_approval'
  | 'completed'
  | 'completed_ok'
  | 'completed_ng'
  | 'error'
  | 'canceled'

export interface VerificationState {
  verification_id: string
  status: VerificationStatus
  workflow_step_id: string
  updated_at: string
  progress: { total: number; completed: number }
  remote_phase?: string
  agent_round: number
  max_rounds: number
  repair_count: number
  error?: string
  error_details?: {
    code: string
    message: string
    retryable: boolean
    details?: TestcaseValidationIssue[] | Record<string, unknown>
  }
  can_retry_testcase_generation?: boolean
}

export interface TestcaseValidationIssue {
  code: string
  field: string
  message: string
  received?: unknown
}

export interface ScenarioChange {
  operation: 'add' | 'update' | 'remove'
  index: number
  before?: Scenario
  after?: Scenario
}

export interface Scenario {
  scenario_id: string
  summary: string
  viewpoints: string[]
  viewpoint_ids: string[]
}

export interface ScenarioProposal {
  proposal_id: string
  reply: string
  reason: string
  status: 'pending' | 'accepted' | 'rejected'
  changes: ScenarioChange[]
}

export interface ScenarioQuestion {
  question_id: string
  kind: 'ambiguity' | 'contradiction'
  requirement: string
  question: string
  options: string[]
}

export interface ScenarioReview {
  verification_id: string
  revision: number
  scenarios: Scenario[]
  questions: ScenarioQuestion[]
  messages: Array<{ role: string; content: string; created_at: string }>
  proposals: ScenarioProposal[]
}

export interface ResultAssertion {
  field: string
  op: string
  expected: unknown
  actual?: unknown
  passed?: boolean
  message?: string
}

export interface ResultStep {
  index?: number
  description: string
  status?: string
  triggered_at?: number | null
  message?: string
  error?: string
  assertions?: ResultAssertion[]
  actions?: Array<Record<string, unknown>>
  trigger?: Record<string, unknown>
}

export interface ResultCase {
  name?: string
  testcase_id?: string
  scenario_id?: string | null
  description?: string
  status?: string
  error?: string
  message?: string
  elapsed_time?: number
  steps?: ResultStep[]
}

export interface ExecutionEntry extends ResultCase {
  round?: number
  testcases?: ResultCase[]
  result?: { scenarios?: ResultCase[] }
}

export interface ArtifactBundle {
  scenarios?: Scenario[]
  testcases: ResultCase[]
  execution_logs?: Array<{ round_number: number; entries: ExecutionEntry[] }>
  execution_log_paths: string[]
  testcase_validation_paths: string[]
  testcase_validations: Array<Record<string, unknown>>
  testcase_revisions: Array<{
    revision: number
    parent_revision?: number
    sha256: string
    created_by: string
    created_at: string
  }>
  execution_rounds: Array<{
    round_number: number
    testcase_revision: number
    remote_test_id?: string
    verdict: 'Pass' | 'Fail'
    counts: { passed: number; failed: number; unable: number }
    created_at: string
  }>
  result_analyses: Array<{
    classification: string
    summary: string
    facts: string[]
    inferences: string[]
    confidence: number
    recommendation: string
  }>
}

export interface FeedbackReportState {
  report_id: string
  verification_id: string
  status: 'generating' | 'completed' | 'failed'
  created_at: string
  finished_at: string | null
  source_updated_at: string
  source_status: VerificationStatus
  cycle_number: number
  snapshot_sha256: string | null
  error: string | null
  progress_message?: string | null
  stale: boolean
}

async function checkedResponse(path: string, init?: RequestInit): Promise<Response> {
  const response = await fetch(path, {
    ...init,
    headers: { 'Content-Type': 'application/json', ...init?.headers },
  })
  if (!response.ok) {
    const error = await response.json().catch(() => ({ detail: response.statusText }))
    throw new Error(error.detail ?? 'API request failed')
  }
  return response
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  return (await checkedResponse(path, init)).json() as Promise<T>
}

export const api = {
  create(payload: Record<string, unknown>) {
    return request<{ verification_id: string }>('/verifications', {
      method: 'POST',
      body: JSON.stringify(payload),
    })
  },
  state(id: string) {
    return request<VerificationState>(`/verifications/${id}`)
  },
  scenarios(id: string) {
    return request<ScenarioReview>(`/verifications/${id}/scenarios`)
  },
  refine(id: string, input: { message: string } | { answers: Record<string, string> }, baseRevision: number) {
    return request<ScenarioProposal | ScenarioReview>(`/verifications/${id}/scenarios/messages`, {
      method: 'POST',
      body: JSON.stringify({ ...input, base_revision: baseRevision }),
    })
  },
  proposal(id: string, proposalId: string, action: 'accept' | 'reject') {
    return request<ScenarioReview | ScenarioProposal>(
      `/verifications/${id}/scenarios/proposals/${proposalId}/${action}`,
      { method: 'POST' },
    )
  },
  approveScenarios(id: string) {
    return request(`/verifications/${id}/scenarios/approve`, { method: 'POST' })
  },
  approveResult(id: string, action: string, reason: string) {
    return request(`/verifications/${id}/result-approval`, {
      method: 'POST',
      body: JSON.stringify({ action, reason: reason || null }),
    })
  },
  artifacts(id: string) {
    return request<ArtifactBundle>(`/verifications/${id}/artifacts`)
  },
  feedbackReports(id: string) {
    return request<FeedbackReportState[]>(`/verifications/${id}/feedback-reports`)
  },
  createFeedbackReport(id: string) {
    return request<FeedbackReportState>(`/verifications/${id}/feedback-reports`, { method: 'POST' })
  },
  async downloadFeedbackReport(id: string, reportId: string, format: 'markdown' | 'json') {
    const response = await checkedResponse(
      `/verifications/${id}/feedback-reports/${reportId}/download?format=${format}`,
    )
    return response.blob()
  },
}
