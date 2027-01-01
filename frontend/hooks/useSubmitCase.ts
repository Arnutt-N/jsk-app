import { useRef, useState } from 'react'

import { isSessionExpired } from '@/lib/liff/session-expired'
import { parseSubmitError, SUBMIT_UNKNOWN_MESSAGE } from '@/lib/liff/submission-retry'
import { logger } from '@/lib/logger'

interface SubmitCase {
  /** An earlier try was saved with other details. The citizen must choose which case to keep. */
  hasConflict: boolean
  /** Resolves true once the case is saved and false on a conflict. Throws an error fit to show. */
  submitCase: (post: (submissionId: string) => Promise<Response>) => Promise<boolean>
  startNewCase: () => void
}

/**
 * Files one LIFF case at most once. The id stays the same through edits and
 * lost replies, so the server can tell a retry from a new case.
 */
export function useSubmitCase(): SubmitCase {
  const submissionIdRef = useRef<string | null>(null)
  const [hasConflict, setHasConflict] = useState(false)

  const submitCase: SubmitCase['submitCase'] = async (post) => {
    setHasConflict(false)
    submissionIdRef.current ??= crypto.randomUUID()
    let res: Response
    let data: unknown
    try {
      res = await post(submissionIdRef.current)
      data = await res.json()
    } catch (err: unknown) {
      logger.error('Submit reply lost:', err)
      throw isSessionExpired(err) ? err : new Error(SUBMIT_UNKNOWN_MESSAGE)
    }
    if (res.ok) return true
    const { message, isSubmissionConflict } = parseSubmitError(data)
    if (!isSubmissionConflict) {
      logger.error('Submit refused:', message)
      throw new Error(message)
    }
    setHasConflict(true)
    return false
  }

  const startNewCase = () => {
    submissionIdRef.current = null
    setHasConflict(false)
  }

  return { hasConflict, submitCase, startNewCase }
}
