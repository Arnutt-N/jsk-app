'use client';

import { useRef, useState } from 'react';
import { useRouter } from 'next/navigation';
import { useToast } from '@/components/ui/Toast';
import { Card, CardContent } from '@/components/ui/Card';
import { Button } from '@/components/ui/Button';
import { Input } from '@/components/ui/Input';
import { Textarea } from '@/components/ui/Textarea';
import {
    ArrowLeft,
    ArrowRight,
    Check,
    FileText,
    Image as ImageIcon,
    Code2,
    Send,
    Clock,
    Users,
    Eye,
    Package,
} from 'lucide-react';
import PageHeader from '@/app/admin/components/PageHeader';
import { DateTimePickerTH } from '@/components/ui/DateTimePickerTH';
import { isoToHM } from '@/lib/utils';
import { logger } from '@/lib/logger';
import { LINE_MAX_TEXT_UTF16_UNITS, validateAndBuildBroadcastContent } from './validation';

type MessageType = 'text' | 'image' | 'flex' | 'object_ref';

interface BroadcastDraft {
    title: string;
    message_type: MessageType;
    content: Record<string, unknown>;
    target_audience: 'all' | 'specific';
}

const STEPS = [
    { label: 'เลือกประเภท', icon: <FileText className="w-4 h-4" /> },
    { label: 'เขียนข้อความ', icon: <Code2 className="w-4 h-4" /> },
    { label: 'เลือกกลุ่มเป้าหมาย', icon: <Users className="w-4 h-4" /> },
    { label: 'ตรวจสอบและส่ง', icon: <Eye className="w-4 h-4" /> },
];

const TYPE_OPTIONS: { type: MessageType; label: string; desc: string; icon: React.ReactNode }[] = [
    { type: 'text', label: 'ข้อความ', desc: 'ส่งข้อความตัวอักษรธรรมดา', icon: <FileText className="w-8 h-8" /> },
    { type: 'image', label: 'รูปภาพ', desc: 'ส่งรูปภาพพร้อม URL', icon: <ImageIcon className="w-8 h-8" /> },
    { type: 'flex', label: 'Flex Message', desc: 'ส่ง Flex Message ด้วย JSON', icon: <Code2 className="w-8 h-8" /> },
    { type: 'object_ref', label: 'Reply Object', desc: 'ใช้ template ที่มีอยู่แล้ว', icon: <Package className="w-8 h-8" /> },
];

interface CampaignState {
    id: number;
    status: string;
    scheduled_at: string | null;
}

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

const statusLabel = (status: string) => STATUS_LABELS[status] ?? status;

const sameInstant = (stored: string | null, requested: string) =>
    stored !== null && new Date(stored).getTime() === new Date(requested).getTime();

async function readErrorDetail(res: Response, fallback: string): Promise<string> {
    const body = await res.json().catch(() => ({}));
    return (body as { detail?: string }).detail || fallback;
}

export default function BroadcastCreatePage() {
    const { toast } = useToast();
    const router = useRouter();
    const API_BASE = '/api/v1';

    const [step, setStep] = useState(0);
    const [saving, setSaving] = useState(false);
    const [draft, setDraft] = useState<BroadcastDraft>({
        title: '',
        message_type: 'text',
        content: {},
        target_audience: 'all',
    });

    // Separate state for form fields to avoid re-render issues
    const [textContent, setTextContent] = useState('');
    const [imageUrl, setImageUrl] = useState('');
    const [imagePreviewUrl, setImagePreviewUrl] = useState('');
    const [flexJson, setFlexJson] = useState('');
    const [flexAltText, setFlexAltText] = useState('');
    const [objectIdRef, setObjectIdRef] = useState('');
    // The shared DateTimePickerTH owns the Thai (พ.ศ.) date + time composition
    // (native datetime-local renders ค.ศ. only) and emits a complete ISO only
    // once both parts are chosen. `scheduleIntent` tracks "a date was picked"
    // (even with the time still pending) to switch the Send-now/Schedule button.
    const [scheduledAtIso, setScheduledAtIso] = useState<string | null>(null);
    const [scheduleIntent, setScheduleIntent] = useState(false);
    const operationIdRef = useRef(crypto.randomUUID());
    const createPayloadRef = useRef('');

    const contentCheck = validateAndBuildBroadcastContent({
        title: draft.title,
        message_type: draft.message_type,
        textContent,
        imageUrl,
        imagePreviewUrl,
        flexJson,
        flexAltText,
        objectIdRef,
    });

    const canProceed = (): boolean => {
        switch (step) {
            case 0: return !!draft.message_type;
            case 1: return contentCheck.valid;
            case 2: return true;
            case 3: return contentCheck.valid;
            default: return false;
        }
    };

    const buildContent = (): Record<string, unknown> => {
        if (!contentCheck.valid || !contentCheck.content) {
            throw new Error(contentCheck.error || 'ข้อมูลข้อความไม่ถูกต้อง');
        }
        return contentCheck.content;
    };

    const buildCreateBody = () => {
        const body = {
            title: draft.title,
            message_type: draft.message_type,
            content: buildContent(),
            target_audience: draft.target_audience,
        };
        const serialized = JSON.stringify(body);
        if (createPayloadRef.current && createPayloadRef.current !== serialized) {
            operationIdRef.current = crypto.randomUUID();
        }
        createPayloadRef.current = serialized;
        return { ...body, operation_id: operationIdRef.current };
    };

    const [preview, setPreview] = useState<{
        dry_run: boolean;
        estimated_recipients: number | null;
        messages_valid: boolean;
        validation_error?: string | null;
    } | null>(null);
    const [dryRunning, setDryRunning] = useState(false);

    const loadCampaign = async (id: number): Promise<CampaignState> => {
        const res = await fetch(`${API_BASE}/admin/broadcasts/${id}`);
        if (!res.ok) throw new Error('ไม่สามารถตรวจสอบสถานะ Broadcast ได้');
        return await res.json();
    };

    // The create body carries operation_id, so a replay returns the campaign
    // the server already stored when only the response was lost.
    const createCampaign = async (body: ReturnType<typeof buildCreateBody>): Promise<CampaignState> => {
        const post = () => fetch(`${API_BASE}/admin/broadcasts`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify(body),
        });
        let failure: unknown;
        let res: Response | null = null;
        try {
            res = await post();
        } catch (err) {
            failure = err;
        }
        if (res) {
            if (res.ok) {
                try {
                    return await res.json();
                } catch (err) {
                    failure = err;
                }
            } else {
                const detail = await readErrorDetail(res, 'Failed to create');
                if (res.status < 500) throw new Error(detail);
                failure = new Error(detail);
            }
        }
        const retry = await post();
        if (!retry.ok) throw failure;
        return await retry.json();
    };

    const scheduleCampaign = async (
        id: number,
        scheduledAt: string,
    ): Promise<{ campaign: CampaignState; reconciled: boolean }> => {
        let failure: unknown;
        try {
            const res = await fetch(`${API_BASE}/admin/broadcasts/${id}/schedule`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ scheduled_at: scheduledAt }),
            });
            if (res.ok) {
                try {
                    return { campaign: await res.json(), reconciled: false };
                } catch (err) {
                    failure = err;
                }
            } else {
                failure = new Error(await readErrorDetail(res, 'ตั้งเวลาไม่สำเร็จ'));
            }
        } catch (err) {
            failure = err;
        }
        // A lost response and a rejection after the server already scheduled
        // both end here: read the stored campaign instead of guessing.
        const stored = await loadCampaign(id);
        if (stored.status === 'scheduled' && sameInstant(stored.scheduled_at, scheduledAt)) {
            return { campaign: stored, reconciled: true };
        }
        if (stored.status !== 'draft') {
            throw new Error(`สถานะล่าสุด: ${statusLabel(stored.status)}`);
        }
        throw failure instanceof Error ? failure : new Error('ตั้งเวลาไม่สำเร็จ');
    };

    const sendCampaign = async (
        id: number,
    ): Promise<{ campaign: CampaignState; reconciled: boolean }> => {
        let failure: unknown;
        try {
            const res = await fetch(`${API_BASE}/admin/broadcasts/${id}/send`, { method: 'POST' });
            if (res.ok) {
                try {
                    return { campaign: await res.json(), reconciled: false };
                } catch (err) {
                    failure = err;
                }
            } else {
                failure = new Error(await readErrorDetail(res, 'Failed to send'));
            }
        } catch (err) {
            failure = err;
        }
        // Any status past draft means a send was already accepted.
        const stored = await loadCampaign(id);
        if (stored.status !== 'draft') return { campaign: stored, reconciled: true };
        throw failure instanceof Error ? failure : new Error('Failed to send');
    };

    const notifyStoredStatus = (status: string) => {
        const variant = status === 'failed' || status === 'invalid'
            ? 'error'
            : status === 'unknown'
                ? 'warning'
                : 'success';
        toast({ variant, title: 'ดำเนินการแล้ว', description: `สถานะล่าสุด: ${statusLabel(status)}` });
    };

    const handleDryRun = async () => {
        if (!contentCheck.valid || !contentCheck.content) {
            const msg = contentCheck.error || 'กรุณาตรวจสอบเนื้อหาแล้วลองใหม่';
            setPreview({
                dry_run: true,
                estimated_recipients: null,
                messages_valid: false,
                validation_error: msg,
            });
            toast({ variant: 'error', title: 'ข้อมูลข้อความไม่ถูกต้อง', description: msg });
            return;
        }
        setDryRunning(true);
        try {
            const body = {
                title: draft.title,
                message_type: draft.message_type,
                content: contentCheck.content,
                target_audience: draft.target_audience,
                dry_run: true,
            };
            const res = await fetch(`${API_BASE}/admin/broadcasts`, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(body),
            });
            if (!res.ok) throw new Error('dry-run failed');
            const data = await res.json();
            setPreview(data);
            if (!data.messages_valid) {
                toast({
                    variant: 'error',
                    title: 'ข้อความไม่ผ่านเกณฑ์ของ LINE',
                    description: data.validation_error || 'กรุณาตรวจสอบเนื้อหาแล้วลองใหม่',
                });
                return;
            }
            toast({ variant: 'success', title: 'ทดลองส่งสำเร็จ', description: 'ข้อความถูกต้อง ไม่มีการสร้างงานจริง' });
        } catch (err) {
            logger.error(err);
            toast({ variant: 'error', title: 'ทดลองส่งไม่สำเร็จ', description: 'กรุณาตรวจสอบเนื้อหาแล้วลองใหม่' });
        } finally {
            setDryRunning(false);
        }
    };

    const handleSaveDraft = async () => {
        if (!contentCheck.valid || preview?.messages_valid === false) {
            toast({ variant: 'error', title: 'ข้อมูลข้อความไม่ถูกต้อง', description: preview?.validation_error || contentCheck.error || 'กรุณาตรวจสอบเนื้อหา' });
            return;
        }
        setSaving(true);
        try {
            const created = await createCampaign(buildCreateBody());
            router.push(`/admin/chatbot/broadcast/${created.id}`);
        } catch (err) {
            logger.error(err);
            toast({ variant: 'error', title: 'บันทึกไม่สำเร็จ', description: err instanceof Error ? err.message : 'กรุณาลองใหม่' });
        } finally {
            setSaving(false);
        }
    };

    const handleSaveAndSend = async () => {
        if (!contentCheck.valid || preview?.messages_valid === false) {
            toast({ variant: 'error', title: 'ข้อมูลข้อความไม่ถูกต้อง', description: preview?.validation_error || contentCheck.error || 'กรุณาตรวจสอบเนื้อหา' });
            return;
        }
        setSaving(true);
        try {
            const created = await createCampaign(buildCreateBody());
            const { campaign, reconciled } = await sendCampaign(created.id);
            if (reconciled) notifyStoredStatus(campaign.status);
            router.push('/admin/chatbot/broadcast');
        } catch (err: unknown) {
            logger.error(err);
            toast({ variant: 'error', title: 'ส่งไม่สำเร็จ', description: err instanceof Error ? err.message : 'กรุณาลองใหม่' });
        } finally {
            setSaving(false);
        }
    };

    const handleSaveAndSchedule = async () => {
        if (!contentCheck.valid || preview?.messages_valid === false) {
            toast({ variant: 'error', title: 'ข้อมูลข้อความไม่ถูกต้อง', description: preview?.validation_error || contentCheck.error || 'กรุณาตรวจสอบเนื้อหา' });
            return;
        }
        if (!scheduledAtIso) { toast({ variant: 'warning', title: 'กรุณาเลือกวันและเวลาที่ต้องการส่ง' }); return; }
        setSaving(true);
        try {
            const created = await createCampaign(buildCreateBody());
            const { campaign, reconciled } = await scheduleCampaign(created.id, scheduledAtIso);
            if (reconciled) notifyStoredStatus(campaign.status);
            router.push('/admin/chatbot/broadcast');
        } catch (err) {
            logger.error(err);
            toast({ variant: 'error', title: 'ตั้งเวลาไม่สำเร็จ', description: err instanceof Error ? err.message : 'กรุณาลองใหม่' });
        } finally {
            setSaving(false);
        }
    };

    return (
        <div className="space-y-6 animate-in fade-in duration-500 thai-text">
            <PageHeader title="สร้างข้อความ Broadcast" subtitle="สร้างข้อความใหม่เพื่อส่งถึงผู้ติดตาม LINE OA">
                <Button variant="outline" size="sm" onClick={() => router.push('/admin/chatbot/broadcast')} className="gap-2">
                    <ArrowLeft className="w-4 h-4" />
                    กลับ
                </Button>
            </PageHeader>

            {/* Stepper */}
            <Card glass className="border-none shadow-sm">
                <CardContent className="p-4">
                    <div className="flex items-center justify-between">
                        {STEPS.map((s, i) => (
                            <div key={i} className="flex items-center flex-1">
                                <button
                                    onClick={() => { if (i < step) setStep(i); }}
                                    className={`flex items-center gap-2 px-3 py-2 rounded-xl text-xs font-medium transition-all ${
                                        i === step
                                            ? 'bg-brand-500 text-white shadow-md'
                                            : i < step
                                                ? 'bg-green-100 text-green-700 dark:bg-green-900/50 dark:text-green-300 cursor-pointer hover:bg-green-200'
                                                : 'bg-gray-100 text-gray-400 dark:bg-gray-700 dark:text-gray-500'
                                    }`}
                                >
                                    {i < step ? <Check className="w-4 h-4" /> : s.icon}
                                    <span className="hidden sm:inline">{s.label}</span>
                                </button>
                                {i < STEPS.length - 1 && (
                                    <div className={`flex-1 h-0.5 mx-2 rounded ${i < step ? 'bg-green-300 dark:bg-green-700' : 'bg-gray-200 dark:bg-gray-700'}`} />
                                )}
                            </div>
                        ))}
                    </div>
                </CardContent>
            </Card>

            {/* Step content */}
            <Card glass className="border-none shadow-sm">
                <CardContent className="p-6">
                    {/* Step 0: Choose type */}
                    {step === 0 && (
                        <div className="space-y-6">
                            <h2 className="text-lg font-bold text-text-primary">เลือกประเภทข้อความ</h2>
                            <div className="grid grid-cols-1 md:grid-cols-3 gap-4">
                                {TYPE_OPTIONS.map(opt => (
                                    <button
                                        key={opt.type}
                                        onClick={() => setDraft(d => ({ ...d, message_type: opt.type }))}
                                        className={`p-6 rounded-2xl border-2 transition-all text-left ${
                                            draft.message_type === opt.type
                                                ? 'border-brand-500 bg-brand-50 dark:bg-brand-900/20 shadow-md'
                                                : 'border-gray-200 dark:border-gray-700 hover:border-gray-300 dark:hover:border-gray-600'
                                        }`}
                                    >
                                        <div className={`mb-3 ${draft.message_type === opt.type ? 'text-brand-600 dark:text-brand-400' : 'text-gray-400'}`}>
                                            {opt.icon}
                                        </div>
                                        <div className="text-sm font-bold text-text-primary">{opt.label}</div>
                                        <div className="text-xs text-text-tertiary mt-1">{opt.desc}</div>
                                    </button>
                                ))}
                            </div>
                        </div>
                    )}

                    {/* Step 1: Compose message */}
                    {step === 1 && (
                        <div className="space-y-6">
                            <h2 className="text-lg font-bold text-text-primary">เขียนข้อความ</h2>

                            <div>
                                <label className="block text-sm font-medium text-text-secondary mb-1.5">ชื่อแคมเปญ *</label>
                                <Input
                                    value={draft.title}
                                    onChange={(e) => { setDraft(d => ({ ...d, title: e.target.value })); setPreview(null); }}
                                    placeholder="เช่น แจ้งข่าวสารประจำเดือน"
                                />
                            </div>

                            {draft.message_type === 'text' && (
                                <div>
                                    <label className="block text-sm font-medium text-text-secondary mb-1.5">เนื้อหาข้อความ *</label>
                                    <Textarea
                                        value={textContent}
                                        onChange={(e) => { setTextContent(e.target.value); setPreview(null); }}
                                        placeholder="พิมพ์ข้อความที่ต้องการส่ง..."
                                        size="lg"
                                    />
                                    <p className={`text-xs mt-1 ${textContent.length > LINE_MAX_TEXT_UTF16_UNITS ? 'text-red-500' : 'text-text-tertiary'}`}>
                                        {textContent.length} / {LINE_MAX_TEXT_UTF16_UNITS} หน่วยอักขระ (UTF-16)
                                    </p>
                                    {textContent.length > LINE_MAX_TEXT_UTF16_UNITS && contentCheck.error && (
                                        <p className="text-xs text-red-500 mt-1">{contentCheck.error}</p>
                                    )}
                                </div>
                            )}

                            {draft.message_type === 'image' && (
                                <div className="space-y-4">
                                    <div>
                                        <label className="block text-sm font-medium text-text-secondary mb-1.5">URL รูปภาพ (HTTPS) *</label>
                                        <Input
                                            value={imageUrl}
                                            onChange={(e) => { setImageUrl(e.target.value); setPreview(null); }}
                                            placeholder="https://example.com/image.jpg"
                                        />
                                    </div>
                                    <div>
                                        <label className="block text-sm font-medium text-text-secondary mb-1.5">URL รูปภาพตัวอย่าง (ไม่บังคับ)</label>
                                        <Input
                                            value={imagePreviewUrl}
                                            onChange={(e) => { setImagePreviewUrl(e.target.value); setPreview(null); }}
                                            placeholder="https://example.com/preview.jpg"
                                        />
                                    </div>
                                    {(imageUrl || imagePreviewUrl) && !contentCheck.valid && contentCheck.error && (
                                        <p className="text-xs text-red-500">{contentCheck.error}</p>
                                    )}
                                    {imageUrl && (
                                        <div className="mt-4">
                                            <p className="text-xs text-text-tertiary mb-2">ตัวอย่าง:</p>
                                            {/* eslint-disable-next-line @next/next/no-img-element */}
                                            <img src={imageUrl} alt="Preview" className="max-w-xs rounded-xl border border-gray-200 dark:border-gray-700" onError={(e) => { (e.target as HTMLImageElement).style.display = 'none'; }} />
                                        </div>
                                    )}
                                </div>
                            )}

                            {draft.message_type === 'object_ref' && (
                                <div className="space-y-4">
                                    <div>
                                        <label className="block text-sm font-medium text-text-secondary mb-1.5">Reply Object ID *</label>
                                        <Input
                                            value={objectIdRef}
                                            onChange={(e) => { setObjectIdRef(e.target.value); setPreview(null); }}
                                            placeholder="flex_welcome (ไม่ต้องใส่ $)"
                                        />
                                        <p className="text-xs text-text-tertiary mt-1">ใส่ object_id ของ reply object ที่ต้องการใช้</p>
                                    </div>
                                </div>
                            )}

                            {draft.message_type === 'flex' && (
                                <div className="space-y-4">
                                    <div>
                                        <label className="block text-sm font-medium text-text-secondary mb-1.5">Alt Text</label>
                                        <Input
                                            value={flexAltText}
                                            onChange={(e) => { setFlexAltText(e.target.value); setPreview(null); }}
                                            placeholder="ข้อความสำรอง (แสดงเมื่อเปิดดูไม่ได้)"
                                        />
                                    </div>
                                    <div>
                                        <label className="block text-sm font-medium text-text-secondary mb-1.5">Flex JSON *</label>
                                        <Textarea
                                            value={flexJson}
                                            onChange={(e) => { setFlexJson(e.target.value); setPreview(null); }}
                                            placeholder='{"type": "bubble", "body": { ... }}'
                                            size="lg"
                                            className="font-mono text-xs"
                                        />
                                        {(flexJson || flexAltText) && (
                                            contentCheck.valid
                                                ? <p className="text-xs text-green-600 mt-1">Flex Payload ถูกต้อง</p>
                                                : contentCheck.error && <p className="text-xs text-red-500 mt-1">{contentCheck.error}</p>
                                        )}
                                    </div>
                                </div>
                            )}
                        </div>
                    )}

                    {/* Step 2: Target audience */}
                    {step === 2 && (
                        <div className="space-y-6">
                            <h2 className="text-lg font-bold text-text-primary">เลือกกลุ่มเป้าหมาย</h2>
                            <div className="grid grid-cols-1 md:grid-cols-2 gap-4">
                                <button
                                    onClick={() => setDraft(d => ({ ...d, target_audience: 'all' }))}
                                    className={`p-6 rounded-2xl border-2 transition-all text-left ${
                                        draft.target_audience === 'all'
                                            ? 'border-brand-500 bg-brand-50 dark:bg-brand-900/20 shadow-md'
                                            : 'border-gray-200 dark:border-gray-700 hover:border-gray-300'
                                    }`}
                                >
                                    <Users className={`w-8 h-8 mb-3 ${draft.target_audience === 'all' ? 'text-brand-600 dark:text-brand-400' : 'text-gray-400'}`} />
                                    <div className="text-sm font-bold text-text-primary">ผู้ติดตามทั้งหมด</div>
                                    <div className="text-xs text-text-tertiary mt-1">ส่งถึงผู้ติดตาม LINE OA ทุกคน (Broadcast API)</div>
                                </button>
                                <div
                                    className="p-6 rounded-2xl border-2 border-gray-200 dark:border-gray-700 opacity-50 cursor-not-allowed text-left"
                                >
                                    <Users className="w-8 h-8 mb-3 text-gray-300" />
                                    <div className="text-sm font-bold text-text-primary">เฉพาะกลุ่ม</div>
                                    <div className="text-xs text-text-tertiary mt-1">เลือกส่งเฉพาะผู้ใช้ที่ระบุ (เร็วๆ นี้)</div>
                                </div>
                            </div>
                        </div>
                    )}

                    {/* Step 3: Review & Send */}
                    {step === 3 && (
                        <div className="space-y-6">
                            <h2 className="text-lg font-bold text-text-primary">ตรวจสอบและส่ง</h2>

                            <div className="grid grid-cols-1 md:grid-cols-2 gap-6">
                                {/* Summary */}
                                <div className="space-y-4">
                                    <div>
                                        <label className="text-xs text-text-tertiary">ชื่อแคมเปญ</label>
                                        <p className="text-sm font-bold text-text-primary">{draft.title}</p>
                                    </div>
                                    <div>
                                        <label className="text-xs text-text-tertiary">ประเภทข้อความ</label>
                                        <p className="text-sm font-medium text-text-primary">
                                            {draft.message_type === 'text' ? 'ข้อความ' : draft.message_type === 'image' ? 'รูปภาพ' : draft.message_type === 'object_ref' ? 'Reply Object' : 'Flex Message'}
                                        </p>
                                    </div>
                                    <div>
                                        <label className="text-xs text-text-tertiary">กลุ่มเป้าหมาย</label>
                                        <p className="text-sm font-medium text-text-primary">
                                            {draft.target_audience === 'all' ? 'ผู้ติดตามทั้งหมด' : 'เฉพาะกลุ่ม'}
                                        </p>
                                    </div>
                                </div>

                                {/* Content Preview */}
                                <div className="bg-gray-50 dark:bg-gray-800 rounded-2xl p-4">
                                    <label className="text-xs text-text-tertiary mb-2 block">ตัวอย่างเนื้อหา</label>
                                    {draft.message_type === 'text' && (
                                        <div className="bg-white dark:bg-gray-700 rounded-xl p-4 shadow-sm">
                                            <p className="text-sm text-text-primary whitespace-pre-wrap">{textContent}</p>
                                        </div>
                                    )}
                                    {draft.message_type === 'image' && imageUrl && (
                                        <div className="bg-white dark:bg-gray-700 rounded-xl p-2 shadow-sm">
                                            {/* eslint-disable-next-line @next/next/no-img-element */}
                                            <img src={imageUrl} alt="Preview" className="rounded-lg max-w-full" onError={(e) => { (e.target as HTMLImageElement).style.display = 'none'; }} />
                                        </div>
                                    )}
                                    {draft.message_type === 'object_ref' && objectIdRef && (
                                        <div className="bg-white dark:bg-gray-700 rounded-xl p-4 shadow-sm">
                                            <p className="text-sm font-mono text-text-secondary">${objectIdRef.replace(/^\$/, '')}</p>
                                        </div>
                                    )}
                                    {draft.message_type === 'flex' && (
                                        <div className="bg-white dark:bg-gray-700 rounded-xl p-4 shadow-sm">
                                            <pre className="text-xs font-mono text-text-secondary overflow-auto max-h-48">{flexJson}</pre>
                                        </div>
                                    )}
                                </div>
                            </div>

                            <div className="border-t border-gray-100 dark:border-gray-700 pt-6 space-y-4">
                                <label className="text-xs text-text-tertiary">ตั้งเวลาส่ง (ไม่บังคับ)</label>
                                <DateTimePickerTH
                                    value={scheduledAtIso}
                                    onChange={setScheduledAtIso}
                                    onDateChange={(ymd) => setScheduleIntent(!!ymd)}
                                    dateLabel="วันที่ตั้งเวลาส่ง"
                                    timeLabel="เวลาที่ต้องการส่ง"
                                />
                                {scheduledAtIso && (
                                    <p className="text-xs text-text-tertiary">
                                        จะส่งเมื่อ:{' '}
                                        {new Date(scheduledAtIso).toLocaleDateString('th-TH', { day: 'numeric', month: 'long', year: 'numeric' })}
                                        {' '}เวลา {isoToHM(scheduledAtIso)} น.
                                    </p>
                                )}
                            </div>

                            {/* Dry-run preview */}
                            {preview && (
                                <div className={`rounded-lg border p-4 text-sm ${
                                    preview.messages_valid
                                        ? 'border-brand-200 dark:border-brand-800 bg-brand-50 dark:bg-brand-950/30'
                                        : 'border-red-300 dark:border-red-800 bg-red-50 dark:bg-red-950/30'
                                }`}>
                                    <p className={`font-medium ${
                                        preview.messages_valid
                                            ? 'text-brand-700 dark:text-brand-300'
                                            : 'text-red-700 dark:text-red-300'
                                    }`}>
                                        ผลทดลองส่ง (dry-run)
                                    </p>
                                    <ul className="mt-2 space-y-1 text-text-secondary">
                                        <li>สถานะข้อความ: {preview.messages_valid ? 'ผ่านการตรวจสอบ' : 'ไม่ผ่านการตรวจสอบ'}</li>
                                        {preview.validation_error && (
                                            <li className="text-red-600 dark:text-red-400">{preview.validation_error}</li>
                                        )}
                                        <li>ผู้รับโดยประมาณ: {preview.estimated_recipients ?? 'ผู้ติดตามทั้งหมด'}</li>
                                        <li className="text-text-tertiary">ไม่มีการสร้างงานจริง หากต้องการส่งจริงกรุณากดปุ่มด้านล่าง</li>
                                    </ul>
                                </div>
                            )}

                            {/* Action buttons */}
                            <div className="flex flex-wrap gap-3 pt-4">
                                <Button variant="outline" onClick={handleDryRun} disabled={dryRunning || saving} className="gap-2">
                                    {dryRunning ? 'กำลังตรวจสอบ...' : 'ทดลองส่ง'}
                                </Button>
                                <Button variant="outline" onClick={handleSaveDraft} disabled={saving || !contentCheck.valid || preview?.messages_valid === false} className="gap-2">
                                    <FileText className="w-4 h-4" />
                                    {saving ? 'กำลังบันทึก...' : 'บันทึกแบบร่าง'}
                                </Button>
                                {scheduleIntent ? (
                                    <Button onClick={handleSaveAndSchedule} disabled={saving || !contentCheck.valid || preview?.messages_valid === false} className="gap-2">
                                        <Clock className="w-4 h-4" />
                                        {saving ? 'กำลังตั้งเวลา...' : 'ตั้งเวลาส่ง'}
                                    </Button>
                                ) : (
                                    <Button onClick={handleSaveAndSend} disabled={saving || !contentCheck.valid || preview?.messages_valid === false} className="gap-2">
                                        <Send className="w-4 h-4" />
                                        {saving ? 'กำลังส่ง...' : 'ส่งเลย'}
                                    </Button>
                                )}
                            </div>
                        </div>
                    )}
                </CardContent>
            </Card>

            {/* Navigation buttons */}
            {step < 3 && (
                <div className="flex justify-between">
                    <Button variant="outline" onClick={() => setStep(s => s - 1)} disabled={step === 0} className="gap-2">
                        <ArrowLeft className="w-4 h-4" />
                        ย้อนกลับ
                    </Button>
                    <Button onClick={() => setStep(s => s + 1)} disabled={!canProceed()} className="gap-2">
                        ถัดไป
                        <ArrowRight className="w-4 h-4" />
                    </Button>
                </div>
            )}
        </div>
    );
}
