'use client';

import React, { useCallback, useEffect, useState } from 'react';
import Link from 'next/link';
import { Card, CardHeader, CardTitle, CardDescription, CardContent } from '@/components/ui/Card';
import { Badge } from '@/components/ui/Badge';
import { LoadingSpinner } from '@/components/ui/LoadingSpinner';
import PageHeader from '@/app/admin/components/PageHeader';
import { StaggerContainer, StaggerItem } from '@/components/ui/PageTransition';
import {
    MessageSquare,
    Send,
    Webhook,
    Puzzle,
    ChevronRight,
    RefreshCw,
    ShieldCheck,
    CalendarCheck,
    Clock,
    BellRing,
    FileCheck,
    MessageSquarePlus,
} from 'lucide-react';
import { Button } from '@/components/ui/Button';
import { logger } from '@/lib/logger';

interface ProviderStatus {
    provider: string;
    name: string;
    is_connected: boolean;
    credential_id: number | null;
}

const providerMeta: Record<string, { icon: React.ElementType; href: string; description: string }> = {
    LINE: {
        icon: MessageSquare,
        href: '/admin/settings/line',
        description: 'LINE Official Account messaging credentials',
    },
    TELEGRAM: {
        icon: Send,
        href: '/admin/settings/telegram',
        description: 'Telegram Bot สำหรับแจ้งเตือนและ notifications',
    },
    N8N: {
        icon: Webhook,
        href: '/admin/settings/n8n',
        description: 'n8n workflow automation webhooks',
    },
    CUSTOM: {
        icon: Puzzle,
        href: '/admin/settings/custom',
        description: 'Custom API / Webhook integrations',
    },
};

export default function SettingsOverviewPage() {
    const [statuses, setStatuses] = useState<ProviderStatus[]>([]);
    const [loading, setLoading] = useState(true);
    const [error, setError] = useState<string | null>(null);

    const API_BASE = '/api/v1';

    const fetchOverview = useCallback(async () => {
        setLoading(true);
        setError(null);
        try {
            const res = await fetch(`${API_BASE}/admin/settings/overview`);
            if (res.ok) {
                setStatuses(await res.json());
            } else {
                setError('ไม่สามารถโหลดข้อมูลได้');
            }
        } catch (err: unknown) {
            logger.error('[settings] โหลด overview ล้มเหลว:', err);
            setError('ไม่สามารถโหลดข้อมูลได้');
        } finally {
            setLoading(false);
        }
    }, [API_BASE]);

    useEffect(() => {
        let cancelled = false;
        const run = async () => {
            await fetchOverview();
            if (cancelled) return;
        };
        void run();
        return () => {
            cancelled = true;
        };
    }, [fetchOverview]);

    if (loading) {
        return <LoadingSpinner label="Loading integrations..." />;
    }

    return (
        <div className="thai-text space-y-6">
            {error && <div className="p-4 bg-red-50 dark:bg-red-900/20 text-red-700 dark:text-red-300 rounded-xl text-sm mb-4">{error}</div>}

            <PageHeader
                title="Settings Overview"
                subtitle="ภาพรวมของ Integrations ทั้งหมดในระบบ"
            >
                <Button
                    variant="ghost"
                    size="sm"
                    leftIcon={<RefreshCw className="w-4 h-4" />}
                    onClick={fetchOverview}
                >
                    รีเฟรช
                </Button>
            </PageHeader>

            <StaggerContainer className="grid grid-cols-1 sm:grid-cols-2 gap-4">
                {statuses.map((s) => {
                    const meta = providerMeta[s.provider] ?? providerMeta.CUSTOM;
                    const Icon = meta.icon;

                    return (
                        <StaggerItem key={s.provider}>
                            <Link href={meta.href}>
                                <Card hover="border" className="h-full">
                                    <CardHeader>
                                        <div className="flex items-center justify-between">
                                            <div className="flex items-center gap-3">
                                                <div className="w-10 h-10 rounded-xl bg-brand-50 dark:bg-brand-900/30 flex items-center justify-center">
                                                    <Icon className="w-5 h-5 text-brand-500" />
                                                </div>
                                                <div>
                                                    <CardTitle>{s.name}</CardTitle>
                                                    <CardDescription>{meta.description}</CardDescription>
                                                </div>
                                            </div>
                                            <ChevronRight className="w-5 h-5 text-text-tertiary" />
                                        </div>
                                    </CardHeader>
                                    <CardContent>
                                        <Badge variant={s.is_connected ? 'success' : 'gray'} size="sm">
                                            {s.is_connected ? 'Connected' : 'Not configured'}
                                        </Badge>
                                    </CardContent>
                                </Card>
                            </Link>
                        </StaggerItem>
                    );
                })}
            </StaggerContainer>

            {/* การจัดการระบบ -- non-integration settings (permissions, etc.) */}
            <div className="mt-10">
                <h2 className="text-sm font-bold text-text-tertiary uppercase tracking-wider mb-3">
                    การจัดการระบบ
                </h2>
                <StaggerContainer className="grid grid-cols-1 sm:grid-cols-2 gap-4">
                    <StaggerItem>
                        <Link href="/admin/settings/permissions">
                            <Card hover="border" className="h-full">
                                <CardHeader>
                                    <div className="flex items-center justify-between">
                                        <div className="flex items-center gap-3">
                                            <div className="w-10 h-10 rounded-xl bg-brand-50 dark:bg-brand-900/30 flex items-center justify-center">
                                                <ShieldCheck className="w-5 h-5 text-brand-500" />
                                            </div>
                                            <div>
                                                <CardTitle>การกำหนดสิทธิ์</CardTitle>
                                                <CardDescription>
                                                    กำหนดว่า role ใดสามารถมอบหมายงาน รับเรื่องเอง และแก้ไขการตั้งค่าได้
                                                </CardDescription>
                                            </div>
                                        </div>
                                        <ChevronRight className="w-5 h-5 text-text-tertiary" />
                                    </div>
                                </CardHeader>
                            </Card>
                        </Link>
                    </StaggerItem>
                    <StaggerItem>
                        <Link href="/admin/settings/booking">
                            <Card hover="border" className="h-full">
                                <CardHeader>
                                    <div className="flex items-center justify-between">
                                        <div className="flex items-center gap-3">
                                            <div className="w-10 h-10 rounded-xl bg-brand-50 dark:bg-brand-900/30 flex items-center justify-center">
                                                <CalendarCheck className="w-5 h-5 text-brand-500" />
                                            </div>
                                            <div>
                                                <CardTitle>การจองคิวนัดหมาย</CardTitle>
                                                <CardDescription>
                                                    บริการที่เปิดจอง ช่วงเวลา วันหยุดพิเศษ และการแจ้งเตือนล่วงหน้า
                                                </CardDescription>
                                            </div>
                                        </div>
                                        <ChevronRight className="w-5 h-5 text-text-tertiary" />
                                    </div>
                                </CardHeader>
                            </Card>
                        </Link>
                    </StaggerItem>
                    <StaggerItem>
                        <Link href="/admin/settings/business-hours">
                            <Card hover="border" className="h-full">
                                <CardHeader>
                                    <div className="flex items-center justify-between">
                                        <div className="flex items-center gap-3">
                                            <div className="w-10 h-10 rounded-xl bg-brand-50 dark:bg-brand-900/30 flex items-center justify-center">
                                                <Clock className="w-5 h-5 text-brand-500" />
                                            </div>
                                            <div>
                                                <CardTitle>เวลาทำการ</CardTitle>
                                                <CardDescription>
                                                    เวลาเปิด-ปิดรายสัปดาห์ สำหรับช่วงจองคิวและการโอนแชทเข้าเจ้าหน้าที่
                                                </CardDescription>
                                            </div>
                                        </div>
                                        <ChevronRight className="w-5 h-5 text-text-tertiary" />
                                    </div>
                                </CardHeader>
                            </Card>
                        </Link>
                    </StaggerItem>
                    <StaggerItem>
                        <Link href="/admin/settings/alerts">
                            <Card hover="border" className="h-full">
                                <CardHeader>
                                    <div className="flex items-center justify-between">
                                        <div className="flex items-center gap-3">
                                            <div className="w-10 h-10 rounded-xl bg-brand-50 dark:bg-brand-900/30 flex items-center justify-center">
                                                <BellRing className="w-5 h-5 text-brand-500" />
                                            </div>
                                            <div>
                                                <CardTitle>การแจ้งเตือนเจ้าหน้าที่</CardTitle>
                                                <CardDescription>
                                                    เลือกช่องทาง LINE, Telegram และ Discord สำหรับแจ้งเตือนเจ้าหน้าที่
                                                </CardDescription>
                                            </div>
                                        </div>
                                        <ChevronRight className="w-5 h-5 text-text-tertiary" />
                                    </div>
                                </CardHeader>
                            </Card>
                        </Link>
                    </StaggerItem>
                    <StaggerItem>
                        <Link href="/admin/settings/consent">
                            <Card hover="border" className="h-full">
                                <CardHeader>
                                    <div className="flex items-center justify-between">
                                        <div className="flex items-center gap-3">
                                            <div className="w-10 h-10 rounded-xl bg-brand-50 dark:bg-brand-900/30 flex items-center justify-center">
                                                <FileCheck className="w-5 h-5 text-brand-500" />
                                            </div>
                                            <div>
                                                <CardTitle>ข้อความแจ้งให้ทราบ PDPA</CardTitle>
                                                <CardDescription>
                                                    แก้ข้อความที่ประชาชนเห็นเมื่อยื่นเรื่องหรือจองคิว
                                                </CardDescription>
                                            </div>
                                        </div>
                                        <ChevronRight className="w-5 h-5 text-text-tertiary" />
                                    </div>
                                </CardHeader>
                            </Card>
                        </Link>
                    </StaggerItem>
                    <StaggerItem>
                        <Link href="/admin/settings/chat-intake">
                            <Card hover="border" className="h-full">
                                <CardHeader>
                                    <div className="flex items-center justify-between">
                                        <div className="flex items-center gap-3">
                                            <div className="w-10 h-10 rounded-xl bg-brand-50 dark:bg-brand-900/30 flex items-center justify-center">
                                                <MessageSquarePlus className="w-5 h-5 text-brand-500" />
                                            </div>
                                            <div>
                                                <CardTitle>แชทแจ้งเรื่อง</CardTitle>
                                                <CardDescription>
                                                    เปิดหรือปิดการแจ้งเรื่องในแชท LINE
                                                </CardDescription>
                                            </div>
                                        </div>
                                        <ChevronRight className="w-5 h-5 text-text-tertiary" />
                                    </div>
                                </CardHeader>
                            </Card>
                        </Link>
                    </StaggerItem>
                </StaggerContainer>
            </div>
        </div>
    );
}
