import { expect, test } from '@playwright/test'

const url = process.env.CO_TEST_UI_URL ?? 'http://127.0.0.1:8000/ui/'

test.beforeEach(async ({ page }) => {
  await page.route('**/feedback-reports', (route) => route.fulfill({ json: [] }))
})

async function expectNoHorizontalOverflow(page: import('@playwright/test').Page) {
  const dimensions = await page.evaluate(() => ({
    viewport: document.documentElement.clientWidth,
    content: document.documentElement.scrollWidth,
  }))
  expect(dimensions.content).toBeLessThanOrEqual(dimensions.viewport)
}

test('verification workspace renders on desktop and mobile', async ({ page }) => {
  await page.setViewportSize({ width: 1440, height: 900 })
  await page.goto(url)
  await expect(page.getByRole('heading', { name: '結合検証を開始' })).toBeVisible()
  await expect(page.getByLabel('要求仕様書')).toBeVisible()
  await expect(page.getByLabel('シミュレーションI/F')).toHaveCount(0)
  await expect(page.getByRole('button', { name: '検証を開始' })).toBeVisible()
  await expectNoHorizontalOverflow(page)
  await page.screenshot({ path: 'test-results/ui-desktop.png', fullPage: true })

  await page.setViewportSize({ width: 390, height: 844 })
  await page.reload()
  await expect(page.getByRole('heading', { name: '結合検証を開始' })).toBeVisible()
  await expect(page.getByRole('button', { name: '検証を開始' })).toBeVisible()
  await expectNoHorizontalOverflow(page)
  await page.screenshot({ path: 'test-results/ui-mobile.png', fullPage: true })
})

test('verification submits multiple requirement paths in order after removing a row', async ({ page }) => {
  await page.route('**/verifications', (route) => route.fulfill({
    json: { verification_id: 'multiple-requirements', status: 'accepted' },
  }))
  await page.route('**/verifications/multiple-requirements', (route) => route.fulfill({ json: {
    status: 'generating_scenarios', progress: { total: 0, completed: 0 },
  } }))
  await page.setViewportSize({ width: 390, height: 844 })
  await page.goto(url)
  await expect(page.getByRole('button', { name: /要求仕様書 .* を削除/ })).toHaveCount(0)
  await page.getByLabel('要求仕様書', { exact: true }).fill('C:/specs/base.pdf')
  const add = page.getByRole('button', { name: '要求仕様書を追加' })
  await add.click()
  await page.getByLabel('要求仕様書 2', { exact: true }).fill('C:/specs/remove.pdf')
  await add.click()
  await page.getByLabel('要求仕様書 3', { exact: true }).fill('  C:/specs/追加仕様.pdf  ')
  await page.getByRole('button', { name: '要求仕様書 2 を削除' }).click()
  await expect(page.getByLabel('要求仕様書 2', { exact: true })).toHaveValue('C:/specs/追加仕様.pdf')
  await expectNoHorizontalOverflow(page)

  const request = page.waitForRequest((request) =>
    request.method() === 'POST' && new URL(request.url()).pathname === '/verifications',
  )
  await page.getByRole('button', { name: '検証を開始' }).click()
  expect((await request).postDataJSON().source_documents).toEqual([
    { type: 'requirement_spec', title: '要求仕様書 1', artifact: { path: 'C:/specs/base.pdf' } },
    { type: 'requirement_spec', title: '要求仕様書 2', artifact: { path: 'C:/specs/追加仕様.pdf' } },
  ])
})

test('processing view describes its phase and reports workflow progress', async ({ page }) => {
  await page.route('**/verifications', (route) => route.fulfill({
    json: { verification_id: 'verification-progress', status: 'accepted' },
  }))
  await page.route('**/verifications/verification-progress', (route) => route.fulfill({
    json: {
      verification_id: 'verification-progress',
      status: 'generating_scenarios',
      workflow_step_id: 'integration-test-01',
      progress: { total: 0, completed: 0 },
      agent_round: 0,
      max_rounds: 2,
      repair_count: 0,
    },
  }))

  await page.goto(url)
  await page.getByRole('button', { name: '検証を開始' }).click()

  await expect(page.getByRole('heading', { name: 'テストシナリオを作成しています' })).toBeVisible()
  await expect(page.getByText('要求仕様から検証観点を抽出しています。')).toBeVisible()
  await expect(page.getByText('12%')).toBeVisible()
  await expect(page.getByRole('progressbar', { name: '検証進捗' }).last()).toHaveAttribute('aria-valuenow', '12')
})

test('schema validation error shows actionable details', async ({ page }) => {
  await page.route('**/verifications', (route) => route.fulfill({
    json: { verification_id: 'verification-error', status: 'accepted' },
  }))
  await page.route('**/verifications/verification-error', (route) => route.fulfill({
    json: {
      verification_id: 'verification-error',
      status: 'error',
      workflow_step_id: 'integration-test-01',
      progress: { total: 0, completed: 0 },
      agent_round: 0,
      max_rounds: 2,
      repair_count: 0,
      error: 'INVALID_SCHEMA: The test case is invalid.',
      error_details: {
        code: 'INVALID_SCHEMA',
        message: 'MCPスキーマ検証に合格するテストケースを生成できませんでした',
        retryable: false,
        details: [{
          code: 'INVALID_SCHEMA',
          field: '$.scenarios[0].steps[0].trigger.condition',
          message: 'Extra inputs are not permitted',
          received: null,
        }],
      },
    },
  }))

  await page.goto(url)
  await page.getByRole('button', { name: '検証を開始' }).click()

  await expect(page.getByRole('heading', { name: '検証中にエラーが発生しました' })).toBeVisible()
  await expect(page.getByText('$.scenarios[0].steps[0].trigger.condition')).toBeVisible()
  await expect(page.getByText('Extra inputs are not permitted')).toBeVisible()
  await expectNoHorizontalOverflow(page)
})

test('generation error shows the provider rejection reason', async ({ page }) => {
  await page.route('**/verifications', (route) => route.fulfill({
    json: { verification_id: 'generation-error', status: 'accepted' },
  }))
  await page.route('**/verifications/generation-error', (route) => route.fulfill({
    json: {
      verification_id: 'generation-error',
      status: 'error',
      workflow_step_id: 'integration-test-01',
      progress: { total: 1, completed: 0 },
      agent_round: 0,
      max_rounds: 2,
      repair_count: 0,
      error: 'generation failed',
      error_details: {
        code: 'TESTCASE_GENERATION_FAILED',
        message: 'シナリオ1のテストケース生成が1回失敗しました',
        retryable: false,
        details: { reason: "Invalid schema: 'oneOf' is not permitted" },
      },
    },
  }))

  await page.goto(url)
  await page.getByRole('button', { name: '検証を開始' }).click()

  await expect(page.getByText("詳細: Invalid schema: 'oneOf' is not permitted")).toBeVisible()
  await expectNoHorizontalOverflow(page)
})

for (const viewport of [{ width: 1440, height: 1000 }, { width: 390, height: 844 }]) {
  test(`result tree traces failures through scenarios, cases and steps at ${viewport.width}px`, async ({ page }) => {
    await page.setViewportSize(viewport)
    let status = 'awaiting_result_approval'
    const original = {
      testcase_id: 'case-1', scenario_id: 'scenario-1', name: '保温温度の確認',
      steps: [
        { description: '保温を開始する' },
        { description: '設定温度を確認する' },
        { description: '保温を終了する' },
      ],
    }
    const passing = { testcase_id: 'case-2', scenario_id: 'scenario-2', name: '待機状態の確認', steps: [] }
    const additional = { testcase_id: 'case-3', scenario_id: null, name: '追加の沸騰確認', steps: [{ description: '沸騰完了を待つ' }] }
    const artifacts = {
      scenarios: [
        { scenario_id: 'scenario-1', summary: '保温機能の検証', viewpoints: [], viewpoint_ids: [] },
        { scenario_id: 'scenario-2', summary: '待機機能の検証', viewpoints: [], viewpoint_ids: [] },
      ],
      testcases: [{ ...original, steps: [{ description: '修正版の手順' }] }, passing, additional],
      execution_log_paths: ['round-1.json', 'round-2.json'],
      testcase_revisions: [], execution_rounds: [], result_analyses: [],
      execution_logs: [
        { round_number: 1, entries: [{ round: 1, testcases: [original, passing], result: { scenarios: [
          { name: original.name, status: 'failed', steps: [
            { index: 0, description: '保温を開始する', status: 'passed', triggered_at: 0, assertions: [] },
            { index: 1, description: '設定温度を確認する', status: 'failed', triggered_at: 5,
              assertions: [{ field: 'target_temperature', op: '==', expected: 98, actual: 90, passed: false, message: '目標温度が一致しません' }] },
          ] },
          { name: passing.name, status: 'passed', steps: [] },
        ] } }] },
        { round_number: 2, entries: [{ round: 1, testcases: [original, additional], result: { scenarios: [
          { name: original.name, status: 'passed', steps: [] },
          { name: additional.name, status: 'timeout', steps: [
            { index: 0, description: '沸騰完了を待つ', status: 'timeout', message: '待機条件が成立しません', assertions: [] },
          ] },
        ] } }] },
      ],
    }
    await page.route('**/verifications', (route) => route.fulfill({ json: { verification_id: 'tree-result', status: 'accepted' } }))
    await page.route('**/verifications/tree-result', (route) => route.fulfill({ json: {
      verification_id: 'tree-result', status, workflow_step_id: 'step-1',
      progress: { completed: 3, total: 3 }, agent_round: 1, max_rounds: 3, repair_count: 1,
    } }))
    await page.route('**/verifications/tree-result/artifacts', (route) => route.fulfill({ json: artifacts }))
    await page.route('**/verifications/tree-result/result-approval', (route) => {
      status = 'completed_ng'
      return route.fulfill({ json: { status } })
    })

    await page.goto(url)
    await page.getByRole('button', { name: '検証を開始' }).click()
    const tree = page.getByRole('region', { name: 'テスト結果ツリー' })
    await expect(tree.getByText('待機条件が成立しません')).toBeVisible()
    await expect(tree.getByRole('button', { name: /追加テスト・シナリオ対応未設定/ })).toBeVisible()
    await tree.getByLabel('実行ラウンド').selectOption('1-0')
    await expect(tree.getByText('目標温度が一致しません')).toBeVisible()
    await expect(tree.getByText('期待値', { exact: true })).toBeVisible()
    await expect(tree.getByText('実際値', { exact: true })).toBeVisible()
    await expect(tree.locator('dd').filter({ hasText: /^98$/ })).toBeVisible()
    await expect(tree.locator('dd').filter({ hasText: /^90$/ })).toBeVisible()
    await expect(tree.getByRole('button', { name: /ステップ 3.*保温を終了する.*未実行/ })).toBeVisible()
    await expect(tree.getByText('修正版の手順')).toHaveCount(0)
    await tree.getByLabel('NGのみ').check()
    await expect(tree.getByText('待機機能の検証')).toHaveCount(0)
    await tree.getByRole('button', { name: 'すべて折りたたむ', exact: true }).click()
    await expect(tree.getByText('目標温度が一致しません')).toHaveCount(0)
    await tree.getByRole('button', { name: 'すべて展開', exact: true }).click()
    await expect(tree.getByText('目標温度が一致しません')).toBeVisible()
    await expectNoHorizontalOverflow(page)
    await page.screenshot({ path: `test-results/result-tree-${viewport.width}.png`, fullPage: true })
    await page.getByRole('button', { name: 'NGで完了', exact: true }).click()
    await expect(page.getByRole('heading', { name: '検証がNGで完了しました' })).toBeVisible()
    await expect(tree.getByText('目標温度が一致しません')).toBeVisible()
    await expectNoHorizontalOverflow(page)
    await page.reload()
    await expect(page.getByRole('heading', { name: '検証がNGで完了しました' })).toBeVisible()
    await expect(tree.getByText('待機条件が成立しません')).toBeVisible()
    await expectNoHorizontalOverflow(page)
  })
}
