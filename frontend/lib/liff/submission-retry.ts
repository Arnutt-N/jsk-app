export const SUBMIT_FAILED_MESSAGE = 'ไม่สามารถส่งคำขอได้ กรุณาตรวจสอบข้อมูลแล้วลองอีกครั้ง'

/** The reply was lost, so the case may or may not be saved. The submission id makes another try safe. */
export const SUBMIT_UNKNOWN_MESSAGE =
  'การเชื่อมต่อขัดข้อง ยังไม่ทราบว่าส่งสำเร็จหรือไม่ กรุณากดส่งอีกครั้ง ระบบจะไม่สร้างเรื่องซ้ำ'

/** Read a FastAPI error body. Never shows a 422 array to the citizen. */
export function parseSubmitError(data: unknown): { message: string; isSubmissionConflict: boolean } {
  const detail = (data as { detail?: unknown } | null)?.detail
  return {
    message: typeof detail === 'string' && detail.trim() ? detail : SUBMIT_FAILED_MESSAGE,
    isSubmissionConflict:
      (detail as { code?: unknown } | null | undefined)?.code === 'SUBMISSION_PAYLOAD_CONFLICT',
  }
}
