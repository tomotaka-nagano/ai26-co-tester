import { expect, test, type Page } from '@playwright/test'
import { readFile } from 'node:fs/promises'

const url = process.env.CO_TEST_UI_URL ?? 'http://127.0.0.1:8000/ui/'
const base = '**/verifications/report-job/feedback-reports'
const created = '2026-11-13T01:00:00Z'

function report(status: 'generating' | 'completed' | 'failed', reportId = 'report-1') {
  return {
    report_id: reportId, verification_id: 'report-job', status, created_at: created,
    finished_at: status === 'generating' ? null : created, source_updated_at: created,
    source_status: 'awaiting_result_approval', cycle_number: 1, snapshot_sha256: 'digest',
    error: status === 'failed' ? 'AI unavailable' : null, stale: false,
    progress_message: status === 'generating' ? 'AIの利用上限のため約1秒待機して再試行します（分割 1/2）' : null,
  }
}

async function mockVerification(page: Page, status = 'awaiting_result_approval') {
  await page.route('**/verifications/report-job', (route) => route.fulfill({ json: {
    verification_id: 'report-job', status, updated_at: created, workflow_step_id: 'step-1',
    progress: { completed: 1, total: 1 }, agent_round: 1, max_rounds: 3, repair_count: 0,
    error: status === 'error' ? 'MCP connection failed' : null,
  } }))
  await page.route('**/verifications/report-job/artifacts', (route) => route.fulfill({ json: {
    scenarios: [], testcases: [], execution_logs: [], execution_log_paths: [],
    testcase_revisions: [], execution_rounds: [], result_analyses: [],
  } }))
}

for (const width of [1440, 390]) {
  test(`generates and downloads both report formats at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 })
    await mockVerification(page)
    let started = false
    let polls = 0
    await page.route(base, (route) => {
      if (route.request().method() === 'POST') {
        started = true
        return route.fulfill({ status: 202, json: report('generating') })
      }
      if (!started) return route.fulfill({ json: [] })
      polls++
      return route.fulfill({ json: [report(polls > 1 ? 'completed' : 'generating')] })
    })
    await page.route(`${base}/report-1/download?format=*`, (route) => {
      const markdown = route.request().url().endsWith('markdown')
      return route.fulfill({
        contentType: markdown ? 'text/markdown' : 'application/json',
        body: markdown ? '# feedback report-1' : '{"report_id":"report-1"}',
      })
    })
    await page.goto(`${url}?verification=report-job`)
    await page.getByRole('button', { name: 'レポートを生成', exact: true }).click()
    await expect(page.getByRole('button', { name: 'レポート生成中' })).toBeDisabled()
    await expect(page.getByText('AIの利用上限のため約1秒待機して再試行します（分割 1/2）', { exact: true })).toBeVisible()
    await expect(page.getByRole('status').filter({ hasText: '生成完了' })).toBeVisible({ timeout: 10000 })
    await expect(page.getByText('承認前のレポート', { exact: true })).toBeVisible()
    for (const [label, extension] of [['Markdown', 'md'], ['JSON', 'json']]) {
      const event = page.waitForEvent('download')
      await page.getByRole('button', { name: `${label}をダウンロード` }).click()
      const download = await event
      expect(download.suggestedFilename()).toBe(`feedback-report-report-1.${extension}`)
      const path = await download.path()
      if (!path) throw new Error('ダウンロードファイルがありません')
      expect(await readFile(path, 'utf-8')).toContain('report-1')
    }
    const dimensions = await page.evaluate(() => ({
      viewport: document.documentElement.clientWidth, content: document.documentElement.scrollWidth,
    }))
    expect(dimensions.content).toBeLessThanOrEqual(dimensions.viewport)
  })
}

test('error verification supports retry and retains failed report history', async ({ page }) => {
  await mockVerification(page, 'error')
  let retried = false
  await page.route(base, (route) => {
    if (route.request().method() === 'POST') {
      retried = true
      return route.fulfill({ status: 202, json: { ...report('completed', 'report-2'), source_status: 'error' } })
    }
    return route.fulfill({ json: [
      ...(retried ? [{ ...report('completed', 'report-2'), source_status: 'error' }] : []),
      { ...report('failed'), source_status: 'error', stale: true },
    ] })
  })
  await page.goto(`${url}?verification=report-job`)
  await expect(page.getByRole('heading', { name: '検証中にエラーが発生しました' })).toBeVisible()
  await expect(page.getByText('AI unavailable', { exact: true })).toBeVisible()
  await expect(page.getByText('最新の検証状態と異なります', { exact: true })).toBeVisible()
  await page.getByRole('button', { name: 'レポートを再生成' }).click()
  await expect(page.getByRole('status').filter({ hasText: '生成完了' })).toBeVisible()
  await expect(page.getByRole('status').filter({ hasText: '生成失敗' })).toBeVisible()
})

test('history and download failures are visible and recoverable', async ({ page }) => {
  await mockVerification(page, 'completed')
  let available = false
  await page.route(base, (route) => available
    ? route.fulfill({ json: [report('completed')] })
    : route.fulfill({ status: 503, json: { detail: 'history unavailable' } }))
  await page.route(`${base}/report-1/download?format=*`, (route) => route.fulfill({
    status: 404, json: { detail: 'report file missing' },
  }))
  await page.goto(`${url}?verification=report-job`)
  await expect(page.getByRole('alert')).toHaveText('history unavailable')
  available = true
  await page.getByRole('button', { name: 'レポート履歴を更新' }).click()
  await expect(page.getByRole('alert')).toHaveCount(0)
  await page.getByRole('button', { name: 'Markdownをダウンロード' }).click()
  await expect(page.getByRole('alert')).toHaveText('report file missing')
})
