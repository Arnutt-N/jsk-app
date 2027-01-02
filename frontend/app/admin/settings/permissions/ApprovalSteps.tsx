import { Card, CardContent } from '@/components/ui/Card'
import { Switch } from '@/components/ui/Switch'
import { ROLE_META, STAFF_ROLES } from '@/lib/constants/roles'
import type { PermissionRule } from '@/lib/permissions'

interface ApprovalStep {
  key: string
  title: string
  /** What an agent does while the switch is on, and while it is off. */
  on: string
  off: string
}

const APPROVAL_STEPS: readonly ApprovalStep[] = [
  {
    key: 'complete_request',
    title: 'ปิดเรื่อง',
    on: 'เจ้าหน้าที่ส่งอนุมัติ แล้วหัวหน้าหรือผู้อำนวยการเป็นคนปิดเรื่อง',
    off: 'เจ้าหน้าที่ปิดเรื่องที่ได้รับมอบหมายได้เอง',
  },
  {
    key: 'reject_request',
    title: 'ปฏิเสธเรื่อง',
    on: 'หัวหน้าหรือผู้อำนวยการเป็นคนปฏิเสธ เจ้าหน้าที่ต้องแจ้งให้ดำเนินการ',
    off: 'เจ้าหน้าที่ปฏิเสธเรื่องที่ได้รับมอบหมายได้เอง โดยต้องระบุเหตุผล',
  },
  {
    key: 'revert_approval',
    title: 'เปิดเรื่องที่จบแล้วขึ้นมาใหม่',
    on: 'หัวหน้าหรือผู้อำนวยการเป็นคนเปิดเรื่องที่ปิดหรือปฏิเสธไปแล้ว',
    off: 'เจ้าหน้าที่เปิดเรื่องของตัวเองที่ปิดหรือปฏิเสธไปแล้วได้เอง',
  },
]

/**
 * One switch per step that can need a head or director.
 *
 * A switch is the AGENT box of the same key in the matrix below, so the two
 * cannot disagree: on means AGENT is not in the key's roles.
 */
export function ApprovalSteps({
  rules,
  canEdit,
  onToggleAgent,
}: {
  rules: PermissionRule[]
  canEdit: boolean
  onToggleAgent: (key: string) => void
}) {
  return (
    <Card glass className="border-none shadow-sm">
      <CardContent className="p-0">
        <div className="px-6 py-4">
          <h2 className="font-bold text-text-primary text-base">ขั้นตอนที่ต้องผ่านหัวหน้าหรือผู้อำนวยการ</h2>
          <p className="text-xs text-text-tertiary mt-0.5">
            เปิด = ต้องผ่าน ปิด = เจ้าหน้าที่ทำได้เอง มีผลหลังกดบันทึกไม่เกินครึ่งนาที คนที่เปิดหน้าค้างไว้ต้องรีเฟรช
          </p>
        </div>
        <ul>
          {APPROVAL_STEPS.map((step) => {
            const roles = rules.find((rule) => rule.key === step.key)?.allowed_roles
            if (!roles) return null // a server older than this page
            const needsSupervisor = !roles.includes('AGENT')
            const able = STAFF_ROLES.filter((role) => roles.includes(role)).map((role) => ROLE_META[role].labelTh)
            return (
              <li
                key={step.key}
                className="flex items-start justify-between gap-4 px-6 py-4 border-t border-border-default"
              >
                <div>
                  <p className="font-medium text-text-primary">{step.title}</p>
                  <p className="text-sm text-text-secondary mt-0.5">{needsSupervisor ? step.on : step.off}</p>
                  <p className="text-xs text-text-tertiary mt-1">ทำได้ตอนนี้: {able.join(', ')}</p>
                </div>
                <Switch
                  role="switch"
                  aria-label={step.title}
                  checked={needsSupervisor}
                  disabled={!canEdit}
                  onCheckedChange={() => onToggleAgent(step.key)}
                  className={canEdit ? 'shrink-0' : 'shrink-0 opacity-60 cursor-not-allowed'}
                />
              </li>
            )
          })}
        </ul>
      </CardContent>
    </Card>
  )
}
