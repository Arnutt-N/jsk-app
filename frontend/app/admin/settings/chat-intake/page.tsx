'use client';

import React, { useEffect, useState } from 'react';
import PageHeader from '@/app/admin/components/PageHeader';
import { Alert } from '@/components/ui/Alert';
import { ConfirmDialog } from '@/components/ui/ConfirmDialog';
import { LoadingSpinner } from '@/components/ui/LoadingSpinner';
import { Switch } from '@/components/ui/Switch';
import { useToast } from '@/components/ui/Toast';
import { apiFetch } from '@/lib/api-error';

interface ChatIntakeSettings {
    enabled: boolean;
    test_accounts: number;
}

const PATH = '/admin/settings/chat-intake';

function audience({ enabled, test_accounts }: ChatIntakeSettings): string {
    if (enabled) return 'ทุกคนที่คุยกับบัญชี LINE นี้ใช้ได้';
    if (test_accounts > 0) return `ปิดอยู่ ใช้ได้เฉพาะบัญชีทดสอบ ${test_accounts} บัญชีที่ตั้งไว้ในเซิร์ฟเวอร์`;
    return 'ปิดอยู่ ยังไม่มีใครใช้ได้';
}

export default function ChatIntakeSettingsPage() {
    const { toast } = useToast();
    const [saved, setSaved] = useState<ChatIntakeSettings | null>(null);
    const [error, setError] = useState<string | null>(null);
    const [confirming, setConfirming] = useState(false);
    const [saving, setSaving] = useState(false);

    useEffect(() => {
        void apiFetch<ChatIntakeSettings>(PATH).then((result) => {
            if (result.ok) setSaved(result.data);
            else setError(result.message);
        });
    }, []);

    const save = async (enabled: boolean) => {
        setSaving(true);
        const result = await apiFetch<ChatIntakeSettings>(PATH, {
            method: 'PUT',
            body: JSON.stringify({ enabled }),
        });
        if (result.ok) {
            setSaved(result.data);
            toast({ variant: 'success', title: enabled ? 'เปิดแชทแจ้งเรื่องแล้ว' : 'ปิดแชทแจ้งเรื่องแล้ว' });
        } else {
            toast({ variant: 'error', title: 'บันทึกไม่สำเร็จ', description: result.message });
        }
        setSaving(false);
        setConfirming(false);
    };

    if (!saved) {
        return error ? <Alert variant="danger">{error}</Alert> : <LoadingSpinner label="กำลังโหลด..." />;
    }

    return (
        <div className="thai-text space-y-6">
            <PageHeader title="แชทแจ้งเรื่อง" subtitle="ให้ประชาชนแจ้งเรื่องและติดตามงานในแชท LINE" />
            <div className="bg-surface rounded-2xl border border-border-default shadow-sm p-6 space-y-3">
                <div className="flex items-center justify-between gap-4">
                    <span className="text-sm font-semibold text-text-primary">เปิดให้ทุกคนใช้</span>
                    <Switch
                        aria-label="เปิดให้ทุกคนใช้"
                        checked={saved.enabled}
                        disabled={saving}
                        onCheckedChange={(next) => (next ? setConfirming(true) : void save(false))}
                    />
                </div>
                <p className="text-sm text-text-secondary">{audience(saved)}</p>
                <p className="text-xs text-text-tertiary">
                    มีผลกับข้อความถัดไปทันที เมื่อปิด คนที่กรอกค้างอยู่จะกรอกต่อไม่ได้ ยกเว้นบัญชีทดสอบ
                </p>
            </div>
            <ConfirmDialog
                isOpen={confirming}
                onClose={() => setConfirming(false)}
                onConfirm={() => void save(true)}
                title="เปิดให้ทุกคนใช้?"
                description="ทุกคนที่คุยกับบัญชี LINE นี้จะแจ้งเรื่องในแชทได้ และเรื่องที่ส่งเข้าระบบจริง"
                confirmText="เปิดใช้งาน"
                variant="warning"
                isLoading={saving}
            />
        </div>
    );
}
