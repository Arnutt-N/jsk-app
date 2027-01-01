import { SessionExpiredError } from './session-expired'

/**
 * Posts one LIFF case, with the LIFF ID token attached when present. Send the
 * same submission id for every try of one case: the server returns the saved
 * case instead of a second one. Throws SessionExpiredError on 401; otherwise
 * returns the raw Response.
 */
export async function postCase(
  endpoint: string,
  payload: object,
  idToken: string | null,
  submissionId: string
): Promise<Response> {
  const res = await fetch(endpoint, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/json',
      'x-submission-id': submissionId,
      ...(idToken ? { 'x-liff-id-token': idToken } : {})
    },
    body: JSON.stringify(payload)
  })

  if (res.status === 401) {
    throw new SessionExpiredError()
  }

  return res
}
