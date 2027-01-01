import { postCase } from './post-case'

export { isValidPhone, normalizePhone } from './validation'

/** Mirrors the backend `DebtMediationCreate` schema. */
export interface DebtMediationPayload {
  submitter_type: 'DEBTOR' | 'CREDITOR'
  prefix: string
  firstname: string
  lastname: string
  full_name: string
  phone_number: string
  province: string
  sub_district: string | null
  debt_amount: string
  debt_type: 'INFORMAL' | 'FORMAL'
  counterparty_name: string
  interest_rate: string | null
  issue_category: string
  issue_other: string | null
  line_user_id: string | null
  consent_version?: string
}

/** Files a debt-mediation registration (ขอแก้หนี้). */
export function submitDebtMediation(
  payload: DebtMediationPayload,
  idToken: string | null,
  submissionId: string
): Promise<Response> {
  return postCase('/api/v1/liff/debt-mediation', payload, idToken, submissionId)
}
