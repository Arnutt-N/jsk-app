import { expect, test, type Page } from '@playwright/test'
import { loginAs, loginAsAdmin } from './utils/auth'
import { gotoAdmin } from './utils/nav'

/** A new staff member asks for access, gets a first password, and replaces it. */
const FIRST_PASSWORD = 'first-password-1'
const OWN_PASSWORD = 'my-own-password-2'

const waitingLink = (page: Page) => page.locator('nav a[href="/admin/access-requests"]')

async function deactivate(admin: Page, username: string): Promise<void> {
  const list = await admin.request.get(`/api/v1/admin/users?search=${username}`)
  const { users } = (await list.json()) as { users: { id: number; username: string }[] }
  const csrf = (await admin.context().cookies()).find((c) => c.name === 'csrf_token')?.value ?? ''
  for (const user of users.filter((found) => found.username === username)) {
    await admin.request.delete(`/api/v1/admin/users/${user.id}`, { headers: { 'x-csrf-token': csrf } })
  }
}

test('staff sign up, are approved, and replace the first password', async ({ browser }) => {
  test.setTimeout(240_000) // six pages, each compiled on its first visit
  const username = `signup_${Date.now().toString(36)}`
  const staff = await (await browser.newContext()).newPage()
  const admin = await (await browser.newContext()).newPage()

  // The old address still leads somewhere useful.
  await staff.goto('/register', { timeout: 60_000 })
  await expect(staff).toHaveURL(/\/request-access$/)
  await staff.locator('#display_name').fill('ทดสอบ ลงทะเบียน')
  await staff.locator('#username').fill(username)
  await staff.locator('#email').fill(`${username}@example.com`)
  await staff.locator('#phone').fill('081-234-5678')
  await staff.getByRole('button', { name: 'ส่งคำขอใช้งาน' }).click()
  await expect(staff.getByText('ส่งคำขอแล้ว รอแอดมินอนุมัติ').first()).toBeVisible({ timeout: 30_000 })

  try {
    await loginAsAdmin(admin)
    await gotoAdmin(admin, '/admin/access-requests')
    const row = admin.getByRole('row').filter({ hasText: username })
    await expect(row).toContainText('081-234-5678', { timeout: 30_000 })
    await expect(waitingLink(admin)).toHaveText(/\d+$/)
    const waiting = Number((await waitingLink(admin).innerText()).match(/\d+$/)?.[0])

    await row.getByRole('button', { name: 'อนุมัติ' }).click()
    await admin.getByPlaceholder('อย่างน้อย 8 ตัวอักษร').fill(FIRST_PASSWORD)
    await admin.getByPlaceholder('พิมพ์รหัสผ่านอีกครั้ง').fill(FIRST_PASSWORD)
    await admin.getByRole('button', { name: 'อนุมัติและสร้างบัญชี' }).click()
    await expect(row).toHaveCount(0, { timeout: 30_000 })
    await expect(waitingLink(admin)).toHaveText(waiting > 1 ? new RegExp(`\\D${waiting - 1}$`) : /\D$/)

    await loginAs(staff, username, FIRST_PASSWORD)
    await staff.getByLabel('Open profile menu').click()
    await staff.getByRole('menuitem', { name: 'เปลี่ยนรหัสผ่าน' }).click()
    await expect(staff).toHaveURL(/\/admin\/change-password$/, { timeout: 60_000 })
    await staff.locator('#current-password').fill(FIRST_PASSWORD)
    await staff.locator('#new-password').fill(OWN_PASSWORD)
    await staff.locator('#confirm-password').fill(OWN_PASSWORD)
    await staff.getByRole('button', { name: 'เปลี่ยนรหัสผ่าน', exact: true }).click()
    await expect(staff).toHaveURL(/\/login$/, { timeout: 30_000 })

    await loginAs(staff, username, OWN_PASSWORD)
  } finally {
    await deactivate(admin, username)
    await staff.context().close()
    await admin.context().close()
  }
})
