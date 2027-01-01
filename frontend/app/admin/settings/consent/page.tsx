'use client';

import React, { useCallback, useEffect, useState } from 'react';
import { RotateCcw, Save } from 'lucide-react';
import PageHeader from '@/app/admin/components/PageHeader';
import { Button } from '@/components/ui/Button';
import { LoadingSpinner } from '@/components/ui/LoadingSpinner';
import { Textarea } from '@/components/ui/Textarea';
import { useToast } from '@/components/ui/Toast';
import { apiFetch } from '@/lib/api-error';

interface ConsentSettings {
    text: string;
    version: string;
    default_text: string;
}

const MAX_LENGTH = 1000;

export default function ConsentSettingsPage() {
    const { toast } = useToast();
    const [saved, setSaved] = useState<ConsentSettings | null>(null);
    const [draft, setDraft] = useState('');
    const [error, setError] = useState<string | null>(null);
    const [saving, setSaving] = useState(false);

    const load = useCallback(async () => {
        const result = await apiFetch<ConsentSettings>('/admin/settings/pdpa-consent');
        if (result.ok) {
            setSaved(result.data);
            setDraft(result.data.text);
            setError(null);
        } else {
            setError(result.message);
        }
    }, []);

    useEffect(() => {
        const run = async () => {
            await load();
        };
        void run();
    }, [load]);

    const save = async (event: React.FormEvent) => {
        event.preventDefault();
        setSaving(true);
        const result = await apiFetch('/admin/settings/pdpa-consent', {
            method: 'PUT',
            body: JSON.stringify({ text: draft }),
        });
        if (result.ok) {
            await load();
            toast({ variant: 'success', title: 'บันทึกแล้ว' });
        } else {
            toast({ variant: 'error', title: 'บันทึกไม่สำเร็จ', description: result.message });
        }
        setSaving(false);
    };

    if (!saved) {
        return error ? (
            <div role="alert" className="p-4 bg-red-50 dark:bg-red-900/20 text-red-700 dark:text-red-300 rounded-xl text-sm">
                {error}
            </div>
        ) : (
            <LoadingSpinner label="กำลังโหลด..." />
        );
    }

    return (
        <div className="thai-text space-y-6">
            <PageHeader
                title="ข้อความแจ้งให้ทราบ PDPA"
                subtitle="ข้อความที่ประชาชนเห็นเมื่อยื่นเรื่องหรือจองคิว ระบบแสดงลิงก์ประกาศความเป็นส่วนตัวต่อท้ายให้เอง"
            />
            <form onSubmit={save} className="bg-surface rounded-2xl border border-border-default shadow-sm p-6 space-y-4">
                <label className="block text-sm font-semibold text-text-secondary">
                    ข้อความแจ้งให้ทราบ
                    <Textarea
                        rows={5}
                        maxLength={MAX_LENGTH}
                        value={draft}
                        onChange={(event) => setDraft(event.target.value)}
                    />
                </label>
                <p className="text-xs text-text-tertiary">
                    เวอร์ชันที่ใช้อยู่ {saved.version} · {draft.length}/{MAX_LENGTH} ตัวอักษร
                </p>
                <div className="flex flex-wrap justify-end gap-3">
                    <Button
                        type="button"
                        variant="ghost"
                        leftIcon={<RotateCcw className="w-4 h-4" />}
                        disabled={saving || draft === saved.default_text}
                        onClick={() => setDraft(saved.default_text)}
                    >
                        ใช้ข้อความเริ่มต้น
                    </Button>
                    <Button
                        type="submit"
                        leftIcon={<Save className="w-4 h-4" />}
                        disabled={!draft.trim() || draft.trim() === saved.text}
                        isLoading={saving}
                    >
                        บันทึก
                    </Button>
                </div>
            </form>
        </div>
    );
}
