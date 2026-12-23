'use client';

import React, { useCallback, useEffect, useState } from 'react';
import Link from 'next/link';
import { Save, Send } from 'lucide-react';
import PageHeader from '@/app/admin/components/PageHeader';
import { Badge } from '@/components/ui/Badge';
import { Button } from '@/components/ui/Button';
import { Input } from '@/components/ui/Input';
import { LoadingSpinner } from '@/components/ui/LoadingSpinner';
import { Switch } from '@/components/ui/Switch';
import { useToast } from '@/components/ui/Toast';
import { apiFetch } from '@/lib/api-error';

type ChannelId = 'line' | 'telegram' | 'discord';

interface ChannelStatus {
    connected: boolean;
    source: 'saved' | 'env' | null;
    token_masked?: string;
    target_masked?: string;
    webhook_masked?: string;
}

interface StaffAlerts {
    alerts: { type: string; channels: Record<ChannelId, boolean> }[];
    channels: Record<ChannelId, ChannelStatus>;
}

const ALERT_LABELS: Record<string, string> = {
    request_supplement: 'ประชาชนส่งรูปเพิ่มในคำร้อง',
};

const CHANNELS: { id: ChannelId; label: string }[] = [
    { id: 'line', label: 'LINE เจ้าหน้าที่' },
    { id: 'telegram', label: 'Telegram' },
    { id: 'discord', label: 'Discord' },
];

const EMPTY_LINE = { channel_access_token: '', target_id: '' };

function statusText(status: ChannelStatus): string {
    if (!status.connected) return 'ยังไม่เชื่อมต่อ';
    return status.source === 'env' ? 'เชื่อมต่อแล้ว (ค่าจากเซิร์ฟเวอร์)' : 'เชื่อมต่อแล้ว';
}

export default function StaffAlertSettingsPage() {
    const { toast } = useToast();
    const [data, setData] = useState<StaffAlerts | null>(null);
    const [error, setError] = useState<string | null>(null);
    const [busy, setBusy] = useState<string | null>(null);
    const [lineForm, setLineForm] = useState(EMPTY_LINE);
    const [webhookUrl, setWebhookUrl] = useState('');

    const load = useCallback(async () => {
        const result = await apiFetch<StaffAlerts>('/admin/settings/staff-alerts');
        if (result.ok) {
            setData(result.data);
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

    const save = async (key: string, path: string, body: object, onSaved?: () => void) => {
        setBusy(key);
        const result = await apiFetch(path, { method: 'PUT', body: JSON.stringify(body) });
        if (result.ok) {
            onSaved?.();
            await load();
            toast({ variant: 'success', title: 'บันทึกแล้ว' });
        } else {
            toast({ variant: 'error', title: 'บันทึกไม่สำเร็จ', description: result.message });
        }
        setBusy(null);
    };

    const sendTest = async (channel: ChannelId) => {
        setBusy(`test-${channel}`);
        const result = await apiFetch<{ success: boolean; message: string }>(
            `/admin/settings/staff-alerts/test/${channel}`,
            { method: 'POST' },
        );
        const sent = result.ok && result.data.success;
        toast({
            variant: sent ? 'success' : 'error',
            title: sent ? 'ส่งข้อความทดสอบแล้ว' : 'ส่งข้อความทดสอบไม่สำเร็จ',
            description: result.ok ? result.data.message : result.message,
        });
        setBusy(null);
    };

    const channelHeader = (id: ChannelId, label: string) => {
        const status = data!.channels[id];
        return (
            <div className="flex flex-wrap items-center justify-between gap-3">
                <div className="flex items-center gap-3">
                    <h2 className="font-bold text-text-primary">{label}</h2>
                    <Badge variant={status.connected ? 'success' : 'gray'} size="sm">
                        {statusText(status)}
                    </Badge>
                </div>
                <Button
                    variant="ghost"
                    size="sm"
                    leftIcon={<Send className="w-4 h-4" />}
                    disabled={!status.connected || busy !== null}
                    isLoading={busy === `test-${id}`}
                    onClick={() => sendTest(id)}
                >
                    ส่งข้อความทดสอบ
                </Button>
            </div>
        );
    };

    if (!data) {
        return error ? (
            <div role="alert" className="p-4 bg-red-50 dark:bg-red-900/20 text-red-700 dark:text-red-300 rounded-xl text-sm">
                {error}
            </div>
        ) : (
            <LoadingSpinner label="กำลังโหลด..." />
        );
    }

    const card = 'bg-surface rounded-2xl border border-border-default shadow-sm p-6 space-y-4';
    const { line, discord } = data.channels;

    return (
        <div className="thai-text space-y-6">
            <PageHeader title="การแจ้งเตือนเจ้าหน้าที่" subtitle="เลือกช่องทางแจ้งเตือนและตั้งค่าการเชื่อมต่อ" />

            {data.alerts.map((alert) => (
                <section key={alert.type} className={card}>
                    <h2 className="font-bold text-text-primary">{ALERT_LABELS[alert.type] ?? alert.type}</h2>
                    <p className="text-sm text-text-secondary">ข้อความแจ้งเตือนมีเฉพาะเลขคำร้องและจำนวนรูป</p>
                    {CHANNELS.map(({ id, label }) => (
                        <div key={id} className="flex items-center justify-between gap-3">
                            <span className="text-sm text-text-primary">
                                {label}
                                {!data.channels[id].connected && (
                                    <span className="text-text-tertiary"> (ยังไม่เชื่อมต่อ)</span>
                                )}
                            </span>
                            <Switch
                                aria-label={`${ALERT_LABELS[alert.type] ?? alert.type}: ${label}`}
                                checked={alert.channels[id]}
                                disabled={busy !== null}
                                onCheckedChange={(checked) =>
                                    save(alert.type, `/admin/settings/staff-alerts/${alert.type}`, {
                                        ...alert.channels,
                                        [id]: checked,
                                    })
                                }
                            />
                        </div>
                    ))}
                </section>
            ))}

            <form
                className={card}
                onSubmit={(event) => {
                    event.preventDefault();
                    void save('line', '/admin/settings/staff-line', lineForm, () => setLineForm(EMPTY_LINE));
                }}
            >
                {channelHeader('line', 'LINE เจ้าหน้าที่')}
                {line.connected && (
                    <p className="text-sm text-text-secondary font-mono break-all">
                        Token {line.token_masked} · ปลายทาง {line.target_masked}
                    </p>
                )}
                <label className="block text-sm font-semibold text-text-secondary">
                    Channel access token
                    <Input
                        type="password"
                        autoComplete="new-password"
                        value={lineForm.channel_access_token}
                        onChange={(event) => setLineForm({ ...lineForm, channel_access_token: event.target.value })}
                    />
                </label>
                <label className="block text-sm font-semibold text-text-secondary">
                    Target ID (ผู้ใช้หรือกลุ่ม)
                    <Input
                        autoComplete="off"
                        value={lineForm.target_id}
                        onChange={(event) => setLineForm({ ...lineForm, target_id: event.target.value })}
                    />
                </label>
                <Button
                    type="submit"
                    leftIcon={<Save className="w-4 h-4" />}
                    disabled={!lineForm.channel_access_token || !lineForm.target_id || busy !== null}
                    isLoading={busy === 'line'}
                >
                    บันทึก LINE
                </Button>
            </form>

            <form
                className={card}
                onSubmit={(event) => {
                    event.preventDefault();
                    void save('discord', '/admin/settings/discord', { webhook_url: webhookUrl }, () => setWebhookUrl(''));
                }}
            >
                {channelHeader('discord', 'Discord')}
                {discord.connected && (
                    <p className="text-sm text-text-secondary font-mono break-all">Webhook {discord.webhook_masked}</p>
                )}
                <label className="block text-sm font-semibold text-text-secondary">
                    Webhook URL
                    <Input
                        type="password"
                        autoComplete="new-password"
                        placeholder="https://discord.com/api/webhooks/..."
                        value={webhookUrl}
                        onChange={(event) => setWebhookUrl(event.target.value)}
                    />
                </label>
                <Button
                    type="submit"
                    leftIcon={<Save className="w-4 h-4" />}
                    disabled={!webhookUrl || busy !== null}
                    isLoading={busy === 'discord'}
                >
                    บันทึก Discord
                </Button>
            </form>

            <section className={card}>
                {channelHeader('telegram', 'Telegram')}
                <Link href="/admin/settings/telegram" className="text-sm font-medium text-brand-600 dark:text-brand-400 hover:underline">
                    ตั้งค่า Telegram
                </Link>
            </section>
        </div>
    );
}
