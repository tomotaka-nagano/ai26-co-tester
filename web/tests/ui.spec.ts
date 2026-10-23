import { expect, test } from '@playwright/test'

const url = 'http://127.0.0.1:8000/ui/'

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
