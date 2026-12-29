// Checks the Android download UI with valid, missing, or malformed hosted release metadata.
import { attachDiagnosticSnapshot } from '../diagnosticSnapshot'
import { expect, test } from '@playwright/test'

test('Main shows a centered name and right footer download with the hosted APK version', async ({ page }, testInfo) => {
  await page.route('**/app/latest', route => route.fulfill({ json: { version_name: '0.14.1', version_code: 73 } }))
  await page.goto('/web/')
  const heading = page.getByRole('heading', { name: 'ZenPTT', exact: true })
  await expect(heading).toBeVisible()
  const left = (await page.getByRole('button', { name: 'Connect', exact: true }).boundingBox())!
  const right = (await page.getByRole('button', { name: 'Settings', exact: true }).boundingBox())!
  const title = (await heading.boundingBox())!
  expect(title.x).toBeGreaterThan(left.x + left.width)
  expect(title.x + title.width).toBeLessThan(right.x)
  const leftGap = title.x - (left.x + left.width)
  const rightGap = right.x - (title.x + title.width)
  expect(leftGap).toBe(rightGap)
  const link = page.getByRole('link', { name: 'Android app · 0.14.1' })
  await expect(link).toHaveAttribute('title', 'Android app · 0.14.1')
  await expect(link).toHaveAttribute('href', '/app/releases/73/download')
  const footer = (await page.locator('footer').boundingBox())!, icon = (await link.boundingBox())!
  expect(icon.x + icon.width).toBe(footer.x + footer.width)
  expect(footer.y).toBeGreaterThan((await page.getByRole('button', { name: 'Push to talk' }).boundingBox())!.y)
  await page.screenshot({ path: testInfo.outputPath('main.png'), fullPage: true })
})

test('missing or invalid release metadata leaves a usable download without a false version', async ({ page }) => {
  for (const response of [{ status: 503, body: 'Unavailable' }, { json: { version_name: '<bad>', version_code: -1 } }]) {
    await page.route('**/app/latest', route => route.fulfill(response))
    await page.goto('/web/')
    const link = page.getByRole('link', { name: 'Android app · version unavailable' })
    await expect(link).toHaveAttribute('href', '/app/download')
    await expect(page.getByRole('button', { name: 'Connect', exact: true })).toBeEnabled()
    await expect(page.getByRole('alert')).toHaveCount(0)
    await page.unroute('**/app/latest')
  }
})

test.afterEach(async ({ context }, testInfo) => {
  for (const page of context.pages()) await attachDiagnosticSnapshot(page, testInfo)
})
