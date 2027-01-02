import { expect, test } from '@playwright/test'

/**
 * With scripts off the page stays as the server sent it, which is also what a
 * fast user meets before the scripts arrive. Nothing typed may reach the address.
 */
test.use({ javaScriptEnabled: false })

test('the sign-in page never puts the password in the address', async ({ page }) => {
  test.setTimeout(90_000) // the first visit compiles the page
  await page.goto('/login', { timeout: 60_000 })
  const password = page.locator('input[name="password"]')
  await password.fill('typed-too-early')
  await password.press('Enter')
  await page.waitForTimeout(500)

  expect(page.url()).not.toContain('typed-too-early')
})
