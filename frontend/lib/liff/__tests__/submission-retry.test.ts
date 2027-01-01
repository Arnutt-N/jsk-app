import { describe, expect, it } from 'vitest'

import { parseSubmitError, SUBMIT_FAILED_MESSAGE } from '../submission-retry'

describe('parseSubmitError', () => {
  it('recognizes the machine-readable submission conflict code', () => {
    const body = { detail: { code: 'SUBMISSION_PAYLOAD_CONFLICT', message: 'ข้อมูลไม่ตรง' } }
    expect(parseSubmitError(body).isSubmissionConflict).toBe(true)
  })

  it('does not flag other 409 details as submission conflicts', () => {
    expect(parseSubmitError({ detail: 'รหัสการส่งล้มเหลว' })).toEqual({
      isSubmissionConflict: false,
      message: 'รหัสการส่งล้มเหลว',
    })
    expect(parseSubmitError({ detail: { code: 'OTHER' } }).isSubmissionConflict).toBe(false)
  })

  it.each([
    ['a FastAPI 422 array', { detail: [{ loc: ['body', 'phone_number'], msg: 'Value error', type: 'value_error' }] }],
    ['an empty detail', { detail: ' ' }],
    ['no detail', {}],
    ['a null body', null],
  ])('falls back to a Thai sentence for %s', (_name, body) => {
    expect(parseSubmitError(body).message).toBe(SUBMIT_FAILED_MESSAGE)
  })
})
