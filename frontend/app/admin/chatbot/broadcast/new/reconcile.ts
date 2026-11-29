export interface CampaignState {
  id: number;
  status: string;
  scheduled_at: string | null;
}

export type ReconciledAction =
  | { outcome: 'scheduled'; campaign: CampaignState; reconciled: boolean }
  | { outcome: 'scheduled_and_progressed'; campaign: CampaignState; reconciled: true }
  | { outcome: 'sent_progressed'; campaign: CampaignState; reconciled: boolean };

const STATUS_LABELS: Record<string, string> = {
  draft: 'แบบร่าง',
  scheduled: 'ตั้งเวลาแล้ว',
  sending: 'กำลังส่ง',
  completed: 'ส่งแล้ว',
  failed: 'ล้มเหลว',
  cancelled: 'ยกเลิก',
  unknown: 'ผลส่งไม่แน่นอน',
  invalid: 'ข้อมูลไม่ถูกต้อง',
};

const SEND_PROGRESSED_STATUSES = new Set(['sending', 'completed', 'failed', 'unknown']);

export function statusLabel(status: string): string {
  return STATUS_LABELS[status] ?? status;
}

export function sameInstant(stored: string | null, requested: string): boolean {
  if (stored === null) return false;
  const a = new Date(stored).getTime();
  const b = new Date(requested).getTime();
  return Number.isFinite(a) && Number.isFinite(b) && a === b;
}

function asError(failure: unknown, fallback: string): Error {
  return failure instanceof Error ? failure : new Error(fallback);
}

export function reconcileScheduleResult(
  stored: CampaignState,
  requestedScheduledAt: string,
  failure: unknown,
): ReconciledAction {
  const matchedTime = sameInstant(stored.scheduled_at, requestedScheduledAt);
  if (stored.status === 'scheduled' && matchedTime) {
    return { outcome: 'scheduled', campaign: stored, reconciled: true };
  }
  if (SEND_PROGRESSED_STATUSES.has(stored.status) && matchedTime) {
    return { outcome: 'scheduled_and_progressed', campaign: stored, reconciled: true };
  }
  if (stored.status === 'cancelled' && matchedTime) {
    throw new Error('ตั้งเวลาส่งแล้ว แต่รายการถูกยกเลิกก่อนเริ่มส่ง');
  }
  if (stored.status !== 'draft') {
    throw new Error(`สถานะล่าสุด: ${statusLabel(stored.status)}`);
  }
  throw asError(failure, 'ตั้งเวลาไม่สำเร็จ');
}

export function reconcileSendResult(
  stored: CampaignState,
  failure: unknown,
): ReconciledAction {
  if (SEND_PROGRESSED_STATUSES.has(stored.status)) {
    return { outcome: 'sent_progressed', campaign: stored, reconciled: true };
  }
  if (stored.status === 'scheduled' || stored.status === 'cancelled' || stored.status === 'invalid') {
    throw new Error(
      `ไม่สามารถส่งทันทีได้ (สถานะล่าสุด: ${statusLabel(stored.status)})`,
    );
  }
  throw asError(failure, 'Failed to send');
}

export function buildReconciledToast(action: ReconciledAction): {
  variant: 'success' | 'warning' | 'error';
  title: string;
  description: string;
} {
  const { outcome, campaign } = action;
  const label = statusLabel(campaign.status);

  if (campaign.status === 'failed' || campaign.status === 'invalid') {
    return {
      variant: 'error',
      title: outcome === 'scheduled_and_progressed'
        ? 'ตั้งเวลาส่งแล้ว แต่การส่งไม่สำเร็จ'
        : 'การส่งไม่สำเร็จ',
      description: `สถานะล่าสุด: ${label}`,
    };
  }
  if (campaign.status === 'unknown') {
    return {
      variant: 'warning',
      title: outcome === 'scheduled_and_progressed'
        ? 'ตั้งเวลาส่งแล้ว (ผลส่งไม่แน่นอน)'
        : 'ผลส่งไม่แน่นอน',
      description: `สถานะล่าสุด: ${label}`,
    };
  }
  if (outcome === 'scheduled_and_progressed') {
    return {
      variant: 'success',
      title: 'ตั้งเวลาส่งแล้ว และระบบเริ่มดำเนินการแล้ว',
      description: `ตั้งเวลาส่งตรงตามคำขอ สถานะล่าสุด: ${label}`,
    };
  }
  return {
    variant: 'success',
    title: 'ดำเนินการแล้ว',
    description: `สถานะล่าสุด: ${label}`,
  };
}
