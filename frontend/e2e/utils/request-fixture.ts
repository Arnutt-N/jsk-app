import fs from 'node:fs'
import path from 'node:path'
import { test, type APIRequestContext, type Page } from '@playwright/test'

const API_PATH = process.env.E2E_API_PATH ?? '/api/v1'
const DEFAULT_MAX_DELETE_ATTEMPTS = 3
const DELETE_RETRY_BASE_MS = 150

export interface FixtureLedgerEntry {
  id: number
  firstname: string
  createdAt: string
}

const csrfTokens = new WeakMap<Page, string>()
const fixtureIds = new WeakMap<Page, Set<number>>()

export function getFixtureLedgerPath(runId = process.env.E2E_RUN_ID ?? 'local'): string {
  const safeRunId = runId.replace(/[^a-zA-Z0-9._-]/g, '_') || 'local'
  return path.resolve(process.cwd(), '.e2e-artifacts', `fixtures-${safeRunId}.json`)
}

export function readFixtureLedger(ledgerPath = getFixtureLedgerPath()): FixtureLedgerEntry[] {
  try {
    if (!fs.existsSync(ledgerPath)) return []
    const parsed: unknown = JSON.parse(fs.readFileSync(ledgerPath, 'utf8'))
    if (!Array.isArray(parsed)) return []
    return parsed.filter(
      (entry): entry is FixtureLedgerEntry =>
        typeof entry === 'object' &&
        entry !== null &&
        typeof (entry as FixtureLedgerEntry).id === 'number',
    )
  } catch {
    return []
  }
}

export function writeFixtureLedger(
  entries: FixtureLedgerEntry[],
  ledgerPath = getFixtureLedgerPath(),
): void {
  const dir = path.dirname(ledgerPath)
  fs.mkdirSync(dir, { recursive: true })
  if (entries.length === 0) {
    if (fs.existsSync(ledgerPath)) fs.rmSync(ledgerPath, { force: true })
    return
  }
  const tmpPath = `${ledgerPath}.${process.pid}.tmp`
  fs.writeFileSync(tmpPath, JSON.stringify(entries, null, 2), 'utf8')
  fs.renameSync(tmpPath, ledgerPath)
}

function recordFixtureCreated(entry: FixtureLedgerEntry, ledgerPath = getFixtureLedgerPath()): void {
  const current = readFixtureLedger(ledgerPath).filter((item) => item.id !== entry.id)
  current.push(entry)
  writeFixtureLedger(current, ledgerPath)
}

function recordFixtureDeleted(idsToRemove: Set<number>, ledgerPath = getFixtureLedgerPath()): void {
  if (idsToRemove.size === 0) return
  const current = readFixtureLedger(ledgerPath)
  if (current.length === 0) return
  writeFixtureLedger(
    current.filter((item) => !idsToRemove.has(item.id)),
    ledgerPath,
  )
}

function sleep(ms: number): Promise<void> {
  return new Promise((resolve) => setTimeout(resolve, ms))
}

async function deleteWithRetry(
  request: APIRequestContext,
  id: number,
  csrf: string,
  maxAttempts = DEFAULT_MAX_DELETE_ATTEMPTS,
  retryBaseMs = DELETE_RETRY_BASE_MS,
): Promise<boolean> {
  for (let attempt = 1; attempt <= maxAttempts; attempt += 1) {
    try {
      const res = await request.delete(`${API_PATH}/admin/requests/${id}`, {
        headers: { 'x-csrf-token': csrf },
      })
      if (res.ok()) {
        return true
      }
      const status = typeof res.status === 'function' ? res.status() : null
      if (status === 404) {
        return true
      }
      if (status === null || status < 500 || attempt === maxAttempts) {
        return false
      }
    } catch {
      if (attempt === maxAttempts) {
        return false
      }
    }
    if (retryBaseMs > 0) await sleep(retryBaseMs * attempt)
  }
  return false
}

export async function cleanupIdsWithContext(
  request: APIRequestContext,
  ids: Iterable<number>,
  csrf: string,
  options: {
    ledgerPath?: string
    maxAttempts?: number
    retryBaseMs?: number
  } = {},
): Promise<number[]> {
  const failed: number[] = []
  const cleaned = new Set<number>()
  for (const id of ids) {
    const ok = await deleteWithRetry(
      request,
      id,
      csrf,
      options.maxAttempts ?? DEFAULT_MAX_DELETE_ATTEMPTS,
      options.retryBaseMs ?? DELETE_RETRY_BASE_MS,
    )
    if (ok) {
      cleaned.add(id)
    } else {
      failed.push(id)
    }
  }
  recordFixtureDeleted(cleaned, options.ledgerPath)
  return failed
}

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
  options: { ledgerPath?: string } = {},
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
  recordFixtureCreated(
    {
      id: body.id,
      firstname,
      createdAt: new Date().toISOString(),
    },
    options.ledgerPath,
  )
  return body.id
}

/** Delete only rows created by this page. Returns ids that could not be deleted.
 *
 * Successful ids are removed from the registry and disk ledger; failures stay so
 * retries or global teardown can purge them after crashes or transient 5xx responses.
 */
export async function cleanupRequestFixtures(
  page: Page,
  options: { ledgerPath?: string; maxAttempts?: number; retryBaseMs?: number } = {},
): Promise<number[]> {
  const ids = fixtureIds.get(page)
  if (!ids || ids.size === 0) {
    fixtureIds.delete(page)
    return []
  }
  const csrf = csrfTokens.get(page)
  if (!csrf) return [...ids]

  const failed = await cleanupIdsWithContext(page.request, [...ids], csrf, options)
  const failedSet = new Set(failed)
  for (const id of [...ids]) {
    if (!failedSet.has(id)) ids.delete(id)
  }
  if (ids.size === 0) fixtureIds.delete(page)
  return failed
}

if (!process.env.VITEST) {
  test.afterEach(async ({ page }, testInfo) => {
    const failed = await cleanupRequestFixtures(page)
    if (testInfo.status !== testInfo.expectedStatus && testInfo.error) {
      const signature = String(testInfo.error.message ?? testInfo.error).split('\n')[0].slice(0, 240)
      testInfo.annotations.push({
        type: 'failure-signature',
        description: signature,
      })
      const revision = process.env.E2E_REVISION ?? process.env.GITHUB_SHA
      if (revision) {
        testInfo.annotations.push({
          type: 'revision',
          description: revision,
        })
      }
    }
    if (failed.length) {
      testInfo.annotations.push({
        type: 'fixture-cleanup-failed',
        description: `count=${failed.length}; request ids: ${failed.join(', ')}`,
      })
    }
  })
}
