import AxeBuilder from '@axe-core/playwright'
import { expect, test, type Locator, type Page } from '@playwright/test'
import { loginAsAdmin } from './utils/auth'
import { gotoAdmin } from './utils/nav'

// `toBeVisible` already passes while a parent is fading in, and axe would then
// measure the half-transparent colours as a contrast violation.
async function waitForFadeIn(locator: Locator) {
  await expect
    .poll(
      () =>
        locator.evaluate((element) => {
          let opacity = 1
          for (let node: Element | null = element; node; node = node.parentElement) {
            opacity *= Number(getComputedStyle(node).opacity)
          }
          return opacity
        }),
      { timeout: 15_000 },
    )
    .toBe(1)
}

async function assertNoSeriousA11yViolations(page: Page, routeLabel: string) {
  const results = await new AxeBuilder({ page })
    .withTags(['wcag2a', 'wcag2aa'])
    .analyze()

  const blocking = results.violations.filter(
    (v) => v.impact === 'critical' || v.impact === 'serious',
  )
  const summary = blocking
    .map((v) => `${v.id} (${v.impact}): ${v.nodes.map((n) => n.target.join(' ')).join(', ')}`)
    .join('\n')

  expect(blocking, `a11y violations on ${routeLabel}:\n${summary}`).toEqual([])
}

test.describe('Accessibility smoke (WCAG 2 A/AA)', () => {
  test('login page has zero critical or serious axe violations', async ({ page }) => {
    await page.goto('/login', { waitUntil: 'domcontentloaded' })
    await expect(page.locator('input[type="password"]').first()).toBeVisible()
    // The footer fades in last, inside the login box.
    await waitForFadeIn(page.getByRole('link', { name: 'กลับสู่หน้าหลัก' }))
    await assertNoSeriousA11yViolations(page, '/login')
  })

  test('admin requests page has zero critical or serious axe violations', async ({ page }) => {
    await loginAsAdmin(page)
    await gotoAdmin(page, '/admin/requests')
    await expect(page.locator('main, [role="main"], h1').first()).toBeVisible({ timeout: 15_000 })
    await assertNoSeriousA11yViolations(page, '/admin/requests')
  })
})
