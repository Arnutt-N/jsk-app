import { postCase } from './post-case'

export function submitServiceRequest(
  payload: object,
  idToken: string | null,
  submissionId: string
): Promise<Response> {
  return postCase('/api/v1/liff/service-requests', payload, idToken, submissionId)
}
