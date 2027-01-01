import { Alert } from '@/components/ui/Alert'
import { Button } from '@/components/ui/Button'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/Card'
import { topicLabel } from '@/lib/taxonomy'
import { formatThaiDate, formatTime, type Booking } from '@/lib/booking'
import type { MyBookingsViewStatus } from '@/lib/booking/use-my-bookings'
import { SESSION_EXPIRED_MESSAGE } from '@/lib/liff/session-expired'

interface MyQueuesCardProps {
  bookings: Booking[]
  status: MyBookingsViewStatus
  cap: number
  cancelling: boolean
  onRefresh: () => void
  onClose: () => void
  onRequestCancel: (booking: Booking) => void
}

export default function MyQueuesCard({
  bookings,
  status,
  cap,
  cancelling,
  onRefresh,
  onClose,
  onRequestCancel,
}: MyQueuesCardProps) {
  const atCap = status === 'ready' && bookings.length >= cap

  return (
    <Card className="mb-5">
      <CardHeader className="pb-2">
        <CardTitle className="text-base">คิวล่วงหน้าของฉัน</CardTitle>
      </CardHeader>
      <CardContent className="space-y-3">
        {status === 'loading' && bookings.length === 0 && (
          <p className="text-sm text-text-secondary" role="status">
            กำลังโหลดคิวของคุณ...
          </p>
        )}
        {status === 'offline' && (
          <Alert variant="warning" className="text-sm">
            <div className="space-y-2">
              <p>โหลดคิวของคุณไม่สำเร็จ กรุณาตรวจสอบการเชื่อมต่อแล้วลองใหม่อีกครั้ง</p>
              <Button size="sm" variant="secondary" onClick={onRefresh}>
                ลองโหลดคิวอีกครั้ง
              </Button>
            </div>
          </Alert>
        )}
        {status === 'expired' && (
          <Alert variant="warning" className="text-sm">
            <div className="space-y-2">
              {/* Asking again from here would send the same expired token. */}
              <p>{SESSION_EXPIRED_MESSAGE}</p>
              <Button size="sm" variant="secondary" onClick={onClose}>
                ปิดหน้าต่าง
              </Button>
            </div>
          </Alert>
        )}
        {atCap && (
          <Alert variant="warning" className="text-sm">
            ท่านมีคิวล่วงหน้าครบ {cap} คิวแล้ว จึงจองเพิ่มไม่ได้ หากต้องการยกเลิกคิวเดิม
            กรุณายกเลิกจากรายการด้านล่าง หรือติดต่อเจ้าหน้าที่ในแชท LINE
          </Alert>
        )}
        {status === 'ready' && bookings.length === 0 && (
          <p className="text-sm text-text-secondary">คุณยังไม่มีคิวล่วงหน้า</p>
        )}
        {bookings.length > 0 && (
          <ul aria-label="คิวล่วงหน้าของฉัน" className="space-y-2">
            {bookings.map((b) => (
              <li
                key={b.id}
                className="flex items-start justify-between gap-3 rounded-lg border border-border-subtle p-3 text-sm"
              >
                <div className="space-y-0.5">
                  <p className="font-bold text-text-primary">{b.queue_number ?? '-'}</p>
                  <p className="text-text-secondary">
                    {formatThaiDate(b.booking_date)} เวลา {formatTime(b.booking_time)} น.
                  </p>
                  <p className="text-xs text-text-tertiary">
                    {topicLabel(b.service_type, b.service_topic)}
                  </p>
                </div>
                <Button
                  size="sm"
                  variant="ghost"
                  aria-label={`ยกเลิกคิว ${b.queue_number ?? b.id}`}
                  disabled={cancelling}
                  onClick={() => onRequestCancel(b)}
                >
                  ยกเลิก
                </Button>
              </li>
            ))}
          </ul>
        )}
      </CardContent>
    </Card>
  )
}
