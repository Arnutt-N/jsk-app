// @vitest-environment jsdom
import { act, renderHook } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import { useSubmitCase } from '../useSubmitCase'
import { SessionExpiredError } from '@/lib/liff/session-expired'
import { SUBMIT_FAILED_MESSAGE, SUBMIT_UNKNOWN_MESSAGE } from '@/lib/liff/submission-retry'

vi.mock('@/lib/logger', () => ({ logger: { info: vi.fn(), error: vi.fn() } }))

type Post = (submissionId: string) => Promise<Response>

function reply(status: number, body: unknown = {}): Post {
  return async () => new Response(JSON.stringify(body), { status })
}
const conflict = reply(409, { detail: { code: 'SUBMISSION_PAYLOAD_CONFLICT', message: 'x' } })

function setup() {
  const { result } = renderHook(() => useSubmitCase())
  const ids: string[] = []
  /** Returns what the hook resolved or threw. An error that escapes act() breaks later renders. */
  const submit = async (post: Post): Promise<unknown> => {
    let outcome: unknown
    await act(async () => {
      outcome = await result.current
        .submitCase((id) => {
          ids.push(id)
          return post(id)
        })
        .catch((err: unknown) => err)
    })
    return outcome
  }
  return { result, ids, submit }
}

describe('useSubmitCase', () => {
  it('keeps one id through lost replies and refusals until a new case starts', async () => {
    const { result, ids, submit } = setup()
    expect(await submit(async () => { throw new TypeError('Failed to fetch') })).toEqual(new Error(SUBMIT_UNKNOWN_MESSAGE))
    expect(await submit(reply(422, { detail: [{ msg: 'Value error' }] }))).toEqual(new Error(SUBMIT_FAILED_MESSAGE))
    expect(await submit(reply(201))).toBe(true)
    act(() => result.current.startNewCase())
    await submit(reply(201))

    expect(new Set(ids.slice(0, 3)).size).toBe(1)
    expect(ids[3]).not.toBe(ids[0])
  })

  it('reports a conflict until the citizen chooses, and clears it on the next try', async () => {
    const { result, ids, submit } = setup()
    expect(await submit(conflict)).toBe(false)
    expect(result.current.hasConflict).toBe(true)

    await submit(reply(201))
    expect(result.current.hasConflict).toBe(false)
    expect(ids[1]).toBe(ids[0])

    await submit(conflict)
    act(() => result.current.startNewCase())
    expect(result.current.hasConflict).toBe(false)
  })

  it.each([
    ['a gateway page', 504, '<html>504 Gateway Timeout</html>'],
    ['a cut-off success reply', 201, '{"id": 9, "sta'],
  ])('treats %s as an unknown result', async (_name, status, body) => {
    const { submit } = setup()
    expect(await submit(async () => new Response(body, { status }))).toEqual(new Error(SUBMIT_UNKNOWN_MESSAGE))
  })

  it('passes on what the server says and an expired LINE session', async () => {
    const { submit } = setup()
    expect(await submit(reply(400, { detail: 'ไม่พบไฟล์แนบ' }))).toEqual(new Error('ไม่พบไฟล์แนบ'))
    expect(await submit(async () => { throw new SessionExpiredError() })).toBeInstanceOf(SessionExpiredError)
  })
})
