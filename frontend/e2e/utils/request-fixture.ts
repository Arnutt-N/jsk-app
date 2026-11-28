import { test, type Page } from '@playwright/test'

const API_PATH = process.env.E2E_API_PATH ?? '/api/v1'

const csrfTokens = new WeakMap<Page, string>()
const fixtureIds = new WeakMap<Page, Set<number>>()

/**
 * State-changing API calls need the CSRF token that the login response carries.
 * The app keeps it in memory and never exposes it to the DOM, so capture it off
 * the login response. Call this before the page logs in.
 */
export function captureCsrf(page: Page): void {
  page.on('response', (res) => {
    if (!res.url().includes('/auth/login') && !res.url().includes('/auth/refresh')) return
    void res
      .json()
      .then((body: { csrf_token?: string }) => {
        if (body.csrf_token) csrfTokens.set(page, body.csrf_token)
      })
      .catch(() => {})
  })
}

/**
 * Specs own the rows they operate on. The dev database is shared and other
 * specs delete request rows, so a spec that assumes seeded rows is flaky.
 */
export async function createRequestFixture(
  page: Page,
  firstname: string,
  overrides: { phone_number?: string } = {},
): Promise<number> {
  const csrf = csrfTokens.get(page)
  if (!csrf) {
    throw new Error('captureCsrf(page) must run before the page logs in, then retry the fixture.')
  }
  const res = await page.request.post(`${API_PATH}/admin/requests`, {
    headers: { 'x-csrf-token': csrf },
    data: {
      firstname,
      lastname: 'Fixture',
      topic_category: 'E2E',
      description: `e2e fixture ${firstname}`,
      ...overrides,
    },
  })
  if (!res.ok()) {
    throw new Error(`request fixture failed with status ${res.status()}`)
  }
  const body = (await res.json()) as { id: number }
  const ids = fixtureIds.get(page) ?? new Set<number>()
  ids.add(body.id)
  fixtureIds.set(page, ids)
  return body.id
}

/** Delete only rows created by this page. Returns ids that could not be deleted.
 *
 * Successful ids are removed from the registry; failures stay, so a later
 * cleanup pass (or a retry after an intentional assertion failure) can try
 * again instead of leaking rows (F15).
 */
export async function cleanupRequestFixtures(page: Page): Promise<number[]> {
  const ids = fixtureIds.get(page)
  if (!ids || ids.size === 0) {
    fixtureIds.delete(page)
    return []
  }
  const csrf = csrfTokens.get(page)
  if (!csrf) return [...ids]

  const failed: number[] = []
  for (const id of [...ids]) {
    try {
      const res = await page.request.delete(`${API_PATH}/admin/requests/${id}`, {
        headers: { 'x-csrf-token': csrf },
      })
      if (!res.ok()) {
        failed.push(id)
        continue
      }
      ids.delete(id)
    } catch {
      failed.push(id)
    }
  }
  if (ids.size === 0) fixtureIds.delete(page)
  return failed
}

// Automatic teardown: any spec that imports this helper gets its fixture rows
// removed at the end of every test, including one that ends in an assertion
// failure. The registry keeps failed ids so a retry can still remove them.
// Guarded out of Vitest, which also imports this module for its unit tests and
// rejects a Playwright hook in that context.
if (!process.env.VITEST) {
  test.afterEach(async ({ page }, testInfo) => {
    const failed = await cleanupRequestFixtures(page)
    if (failed.length) {
      testInfo.annotations.push({
        type: 'fixture-cleanup-failed',
        description: `request ids: ${failed.join(', ')}`,
      })
    }
  })
}
