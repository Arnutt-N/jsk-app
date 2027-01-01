'use client'

import { Alert } from '@/components/ui/Alert'
import { Button } from '@/components/ui/Button'

interface SubmitConflictNoticeProps {
  onRecover: () => void
  onNewCase: () => void
}

export default function SubmitConflictNotice({
  onRecover,
  onNewCase,
}: SubmitConflictNoticeProps) {
  return (
    <Alert variant="warning" title="พบคำร้องที่ส่งไปแล้ว">
      <p>
        เรื่องที่ท่านส่งก่อนหน้านี้บันทึกแล้ว แต่ข้อมูลที่แก้หลังจากนั้นยังไม่ได้บันทึก หากใช้ข้อมูลเดิม
        กดตรวจสอบคำร้องเดิม หากต้องการส่งข้อมูลที่แก้เป็นอีกเรื่อง กดส่งคำร้องใหม่ แล้วกดส่งอีกครั้ง
      </p>
      <div className="mt-3 flex flex-wrap gap-2">
        <Button type="button" size="sm" variant="soft" onClick={onRecover}>
          ตรวจสอบคำร้องเดิม
        </Button>
        <Button type="button" size="sm" variant="outline" onClick={onNewCase}>
          ส่งคำร้องใหม่
        </Button>
      </div>
    </Alert>
  )
}
