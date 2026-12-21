'use client';

import React, { useState } from 'react';
import { Copy, Check, ShieldAlert } from 'lucide-react';
import { Modal } from '@/components/ui/Modal';
import { Button } from '@/components/ui/Button';

export interface RecoveryQrDialogProps {
  isOpen: boolean;
  onClose: () => void;
  staffName: string;
  recoveryUrl: string;
  expiresAt: string;
}

export function RecoveryQrDialog({
  isOpen,
  onClose,
  staffName,
  recoveryUrl,
  expiresAt,
}: RecoveryQrDialogProps) {
  const [copied, setCopied] = useState(false);

  const handleCopy = async () => {
    try {
      await navigator.clipboard.writeText(recoveryUrl);
      setCopied(true);
      window.setTimeout(() => setCopied(false), 2000);
    } catch {
      setCopied(false);
    }
  };

  return (
    <Modal
      isOpen={isOpen}
      onClose={onClose}
      title="ลิงก์กู้คืนรหัสผ่านเจ้าหน้าที่"
      description={`สำหรับบัญชี: ${staffName}`}
      maxWidth="md"
    >
      <div className="space-y-4">
        <div
          role="note"
          className="flex items-start gap-2.5 rounded-lg border border-warning/40 bg-warning-light/20 p-3 text-sm text-warning-text"
        >
          <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0 text-warning-dark" aria-hidden="true" />
          <span>
            ลิงก์นี้ใช้งานได้เพียงครั้งเดียวและจะหมดอายุภายใน 15 นาที ({new Date(expiresAt).toLocaleString('th-TH')}) กรุณาไม่ส่งรหัสนี้ผ่านห้องแชทสาธารณะ
          </span>
        </div>

        <div className="rounded-lg border border-border-default bg-muted/40 p-3 break-all text-xs text-text-primary font-mono">
          {recoveryUrl}
        </div>

        <div className="flex justify-end gap-2">
          <Button type="button" variant="outline" onClick={handleCopy}>
            {copied ? <Check className="h-4 w-4" aria-hidden="true" /> : <Copy className="h-4 w-4" aria-hidden="true" />}
            <span>{copied ? 'คัดลอกแล้ว' : 'คัดลอกลิงก์'}</span>
          </Button>
          <Button type="button" variant="primary" onClick={onClose}>
            ปิดหน้าต่าง
          </Button>
        </div>
      </div>
    </Modal>
  );
}

export default RecoveryQrDialog;
