"use client"

import { useState, useEffect, useRef } from 'react'
import Head from 'next/head'
import Script from 'next/script'
import type { Province } from '../../../types/location'
import { Button } from '@/components/ui/Button'
import { Card, CardContent, CardHeader, CardTitle } from '@/components/ui/Card'
import { Badge } from '@/components/ui/Badge'
import { Alert } from '@/components/ui/Alert'
import { LoadingSpinner } from '@/components/ui/LoadingSpinner'
import { Select } from '@/components/ui/Select'
import {
    User,
    MessageSquare,
    Paperclip,
    CheckCircle2,
    Upload,
    X,
    Shield,
    Building2,
    Loader2
} from 'lucide-react'
import { logger } from '@/lib/logger';
import { TOPIC_OPTIONS } from '@/lib/constants/categories'
import { PREFIX_OPTIONS } from '@/lib/constants/prefixes'
import { isValidPhone } from '@/lib/liff/validation'
import { loadTaxonomy, type TaxonomyTable } from '@/lib/booking/service-mapping'
import { useLiffInit, getWindowLiff } from '@/hooks/useLiffInit'
import { useLiffLeave } from '@/hooks/useLiffLeave'
import { LeaveConfirmDialog } from '@/components/liff/LeaveConfirmDialog'
import { useAutoCloseCountdown } from '@/hooks/useAutoCloseCountdown'
import { useLocationCascade } from '@/hooks/useLocationCascade'
import { submitServiceRequest } from '@/lib/liff/submit-service-request'
import { uploadLiffMedia, attachmentCapMessage, readErrorDetail } from '@/lib/liff/upload-media'
import { SESSION_EXPIRED_MESSAGE, isSessionExpired } from '@/lib/liff/session-expired'
import { nextSubmissionAttempt, parseSubmitError, type SubmissionAttempt } from '@/lib/liff/submission-retry'
import SubmitConflictNotice from '@/components/liff/SubmitConflictNotice'

// --- CONSTANTS ---

export default function LiffServiceRequestSingle() {
    // --- STATE ---
    const [submitting, setSubmitting] = useState(false)
    const [error, setError] = useState<string | null>(null)
    const [submitConflict, setSubmitConflict] = useState(false)
    const [success, setSuccess] = useState(false)
    const [showConfirm, setShowConfirm] = useState(false)
    const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({})

    // LIFF init (script-injected window.liff; skip silently when absent)
    const { profile, idToken, isInLineApp, initDone } = useLiffInit({
        getLiff: getWindowLiff,
        requireLiffId: false,
        redirectLogin: false,
        trackInLineApp: true
    })
    const loading = !initDone
    const { leaveOpen, requestLeave, cancelLeave, confirmLeave, closeWindow } = useLiffLeave()

    // Uploads started but not yet resolved — counted toward the attachment
    // cap so rapid file picks cannot exceed the shared rate-limit budget.
    const inflightUploadsRef = useRef(0)
    const submissionRef = useRef<SubmissionAttempt<Record<string, unknown>> | null>(null)

    // Location Data State
    const [provinces, setProvinces] = useState<Province[]>([])

    // Form Data
    const [formData, setFormData] = useState({
        // Personal
        prefix: '',
        firstname: '',
        lastname: '',
        phone: '',
        email: '',

        // Location
        agency: '',
        province: '',     // Store Thai Name
        district: '',     // Store Thai Name
        sub_district: '', // Store Thai Name

        // Topic
        topic_category: '',
        topic_subcategory: '',
        description: '',

        // Attachments
        attachments: [] as Array<{ id: string, url: string, name: string }>
    })


    // Cascading selects live in the shared hook; this page only maps ids
    // to Thai names in its own form data.
    const cascade = useLocationCascade((patch) => {
        setFormData((prev) => ({ ...prev, ...patch }))
        setFieldErrors((prev) => {
            const next = { ...prev }
            for (const key of Object.keys(patch)) delete next[key]
            return next
        })
    })
    const {
        districts,
        subDistricts,
        loadingDistricts,
        loadingSubDistricts,
        districtError,
        subDistrictError,
        selectedProvinceId,
        selectedDistrictId,
        retryDistricts,
        retrySubDistricts,
    } = cascade

    // Pristine form: nothing to lose, leave at once without the confirm dialog.
    const isPristine =
        Object.values(formData).every((v) => (Array.isArray(v) ? v.length === 0 : !v)) &&
        !selectedProvinceId

    const [taxonomy, setTaxonomy] = useState<TaxonomyTable | null>(null)
    useEffect(() => {
        let cancelled = false
        void loadTaxonomy().then((table) => {
            if (!cancelled) setTaxonomy(table)
        })
        return () => {
            cancelled = true
        }
    }, [])

    // --- PROVINCES (initial load) ---
    useEffect(() => {
        const fetchProvinces = async () => {
            try {
                const API_BASE = process.env.NEXT_PUBLIC_API_URL || '/api/v1'
                const res = await fetch(`${API_BASE}/locations/provinces`)
                if (!res.ok) throw new Error('Failed to load provinces')
                const data = await res.json()
                setProvinces(data)
            } catch (err) {
                logger.error("Provinces fetch error:", err)
            }
        }

        fetchProvinces()
    }, [])

    // --- HANDLERS ---
    const handleChange = (e: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement | HTMLSelectElement>) => {
        const { name, value } = e.target
        // Digit-only, with +66 international prefix normalized to 0 so a
        // pasted +66 number is not corrupted into a wrong digit string (F12).
        const next = name === 'phone' ? value.replace(/^\+66/, '0').replace(/\D/g, '') : value
        setFormData(prev => ({ ...prev, [name]: next }))
        if (fieldErrors[name]) {
            setFieldErrors(prev => {
                const newErrors = { ...prev }
                delete newErrors[name]
                return newErrors
            })
        }
    }

    // Location changes delegate to the shared cascade hook.
    const handleProvinceChange = (e: React.ChangeEvent<HTMLSelectElement>) =>
        cascade.selectProvince(e.target.value, provinces)

    const handleDistrictChange = (e: React.ChangeEvent<HTMLSelectElement>) =>
        cascade.selectDistrict(e.target.value, cascade.districts)

    const handleSubDistrictChange = (e: React.ChangeEvent<HTMLSelectElement>) =>
        cascade.selectSubDistrict(e.target.value, cascade.subDistricts)

    const handleFileUpload = async (e: React.ChangeEvent<HTMLInputElement>) => {
        const input = e.target
        if (!input.files?.length) return

        const capMessage = attachmentCapMessage(formData.attachments.length, inflightUploadsRef.current)
        if (capMessage) {
            alert(capMessage)
            return
        }

        const file = input.files[0]
        let failureMessage = 'อัพโหลดไฟล์ไม่สำเร็จ'
        inflightUploadsRef.current += 1

        try {
            const res = await uploadLiffMedia(file, idToken)
            if (!res.ok) {
                const detail = await readErrorDetail(res)
                if (detail) failureMessage = detail
                throw new Error('Upload failed')
            }
            const data = await res.json()
            setFormData(prev => ({
                ...prev,
                attachments: [...prev.attachments, { id: data.id, url: `/api/v1/media/${data.id}`, name: data.filename }]
            }))
        } catch (err) {
            alert(isSessionExpired(err) ? SESSION_EXPIRED_MESSAGE : failureMessage)
            logger.error(err)
        } finally {
            input.value = ''
            inflightUploadsRef.current -= 1
        }
    }

    const removeAttachment = (index: number) => {
        setFormData(prev => ({
            ...prev,
            attachments: prev.attachments.filter((_, i) => i !== index)
        }))
    }

    const validateForm = (): boolean => {
        const errors: Record<string, string> = {}
        if (!formData.prefix.trim()) errors.prefix = 'กรุณาระบุ'
        if (!formData.firstname.trim()) errors.firstname = 'กรุณาระบุชื่อ'
        if (!formData.lastname.trim()) errors.lastname = 'กรุณาระบุนามสกุล'
        if (!formData.phone) errors.phone = 'กรุณาระบุหมายเลขโทรศัพท์'
        else if (!isValidPhone(formData.phone)) errors.phone = 'หมายเลขโทรศัพท์ไม่ถูกต้อง'
        if (!formData.agency) errors.agency = 'กรุณาเลือกหน่วยงาน'
        if (!selectedProvinceId) errors.province = 'กรุณาเลือกจังหวัด'
        if (!selectedDistrictId) errors.district = 'กรุณาเลือกอำเภอ/เขต'
        if (!formData.sub_district) errors.sub_district = 'กรุณาเลือกตำบล/แขวง'
        if (!formData.topic_category) errors.topic_category = 'กรุณาเลือกหัวข้อ'
        if (!formData.topic_subcategory) errors.topic_subcategory = 'กรุณาเลือกรายละเอียด'
        if (!formData.description.trim()) errors.description = 'กรุณาระบุรายละเอียด'

        if (Object.keys(errors).length > 0) {
            setFieldErrors(errors)
            setError('กรุณากรอกข้อมูลในช่องขอบสีแดงให้ครบถ้วน')
            return false
        }
        setFieldErrors({})
        setError(null)
        return true
    }

    const handleSubmit = async (e: React.FormEvent) => {
        e.preventDefault()
        if (inflightUploadsRef.current > 0) {
            setError('รอให้ไฟล์แนบอัปโหลดเสร็จก่อนส่งคำร้อง')
            return
        }
        if (!validateForm()) return
        setShowConfirm(true)
    }

    const submitData = async () => {
        if (inflightUploadsRef.current > 0) {
            setError('รอให้ไฟล์แนบอัปโหลดเสร็จก่อนส่งคำร้อง')
            setShowConfirm(false)
            return
        }
        setSubmitting(true)
        setError(null)
        setSubmitConflict(false)

        try {
            const { phone, ...formFields } = formData
            const payload: Record<string, unknown> = {
                ...formFields,
                phone_number: phone,
                line_user_id: profile?.userId || 'GUEST'
            }

            // Bind the id to the exact payload sent, not to the live form.
            const attempt = nextSubmissionAttempt(submissionRef.current, payload)
            submissionRef.current = attempt
            const res = await submitServiceRequest(payload, idToken, attempt.submissionId)

            const resText = await res.text()
            let data
            try {
                data = JSON.parse(resText)
            } catch {
                throw new Error(resText || `Server Error: ${res.status}`)
            }

            if (!res.ok) {
                const parsed = parseSubmitError(data)
                if (parsed.isSubmissionConflict) setSubmitConflict(true)
                throw new Error(parsed.message)
            }

            setSuccess(true)
            setShowConfirm(false)
            window.scrollTo(0, 0)
        } catch (err: unknown) {
            setError(err instanceof Error ? err.message : 'Failed to submit')
            setShowConfirm(false)
            window.scrollTo(0, 0)
        } finally {
            setSubmitting(false)
        }
    }

    // Auto-close countdown on the success screen.
    const { timeLeft } = useAutoCloseCountdown(success && isInLineApp, () => closeWindow())

    if (loading) {
        return (
            <div className="min-h-screen flex items-center justify-center bg-bg">
                <LoadingSpinner label="กำลังโหลด..." />
            </div>
        )
    }

    if (success) {
        return (
            <div className="min-h-screen p-6 bg-bg flex items-center justify-center">
                <Card glass className="max-w-sm w-full text-center py-8">
                    <CardContent>
                        <div className="w-20 h-20 bg-green-100 rounded-full flex items-center justify-center mx-auto mb-6">
                            <CheckCircle2 className="w-10 h-10 text-green-600" />
                        </div>
                        <h2 className="text-2xl font-bold text-gray-900 mb-2">บันทึกข้อมูลสำเร็จ</h2>
                        <p className="text-gray-500 mb-8">
                            เจ้าหน้าที่ได้รับเรื่องของท่านแล้ว<br />
                            เราจะดำเนินการตรวจสอบโดยเร็วที่สุด<br />
                            <span className="text-xs text-gray-400 mt-2 block">(ปิดหน้าต่างอัตโนมัติใน {timeLeft} วินาที)</span>
                        </p>
                        <Button variant="primary" className="w-full py-4 text-lg" onClick={() => closeWindow()}>
                            ปิดหน้าต่าง
                        </Button>
                    </CardContent>
                </Card>
            </div>
        )
    }

    return (
        <div className="min-h-screen bg-bg pb-24 font-sans text-gray-900">
            <Head>
                <title>ยื่นคำร้อง - JSK 4.0</title>
                <meta name="viewport" content="width=device-width, initial-scale=1" />
            </Head>
            <Script src="https://static.line-scdn.net/liff/edge/2/sdk.js" strategy="beforeInteractive" />

            {/* Header */}
            <div className="sticky top-0 z-50 bg-white/70 backdrop-blur-md border-b border-gray-200/50 px-4 py-4 mb-6">
                <div className="max-w-lg mx-auto flex items-center justify-between">
                    <div>
                        <div className="flex items-center gap-2 mb-0.5">
                            <Shield className="w-5 h-5 text-primary" />
                            <h1 className="text-lg font-bold text-gray-900 tracking-tight">ยื่นคำขอรับบริการ</h1>
                        </div>
                        <p className="text-[10px] text-gray-500 font-medium uppercase tracking-wider">
                            JSK 4.0 Platform • ยุติธรรมจังหวัดสกลนคร
                        </p>
                    </div>
                    <Badge variant={provinces.length > 0 ? "success" : "warning"} className="h-6">
                        {provinces.length > 0 ? "Online" : "Connecting..."}
                    </Badge>
                </div>
            </div>

            <main className="px-4 max-w-lg mx-auto">
                <form onSubmit={handleSubmit} className="space-y-6">
                    {error && <Alert variant="danger" title="เกิดข้อผิดพลาด">{error}</Alert>}
                    {submitConflict && (
                        <SubmitConflictNotice
                            message="ข้อมูลที่ส่งไม่ตรงกับคำร้องที่บันทึกไว้ กดตรวจสอบคำร้องเดิมเพื่อดูผลการส่ง หรือส่งคำร้องใหม่หากต้องการสร้างเรื่องใหม่"
                            onRecover={() => {
                                submissionRef.current = null
                                setSubmitConflict(false)
                                setError(null)
                                setSuccess(true)
                                window.scrollTo(0, 0)
                            }}
                            onNewCase={() => {
                                submissionRef.current = null
                                setSubmitConflict(false)
                                setError(null)
                            }}
                        />
                    )}

                    {/* Section 1: Personal Info */}
                    <Card glass>
                        <CardHeader className="bg-gray-50/50 border-b border-gray-100 py-3">
                            <CardTitle className="text-sm flex items-center gap-2 text-gray-700 font-bold uppercase tracking-wider">
                                <User className="w-4 h-4 text-primary" /> ข้อมูลส่วนตัว
                            </CardTitle>
                        </CardHeader>
                        <CardContent className="p-4 space-y-4 pt-6">
                            <div className="grid grid-cols-3 gap-3">
                                <div className="col-span-1">
                                    <label htmlFor="prefix" className="label-text">คำนำหน้า <span className="text-red-500">*</span></label>
                                    <Select
                                        id="prefix"
                                        name="prefix"
                                        value={formData.prefix}
                                        onChange={handleChange}
                                        options={PREFIX_OPTIONS}
                                        placeholder="เลือก"
                                        state={fieldErrors.prefix ? 'error' : 'default'}
                                        required
                                    />
                                    {fieldErrors.prefix && <p className="text-red-500 text-[10px] mt-1">{fieldErrors.prefix}</p>}
                                </div>
                                <div className="col-span-2">
                                    <label htmlFor="firstname" className="label-text">ชื่อ <span className="text-red-500">*</span></label>
                                    <input
                                        id="firstname"
                                        type="text"
                                        name="firstname"
                                        value={formData.firstname}
                                        onChange={handleChange}
                                        className={`input-field ${fieldErrors.firstname ? 'border-red-500 ring-1 ring-red-500' : ''}`}
                                        placeholder="ระบุชื่อจริง"
                                        required
                                    />
                                    {fieldErrors.firstname && <p className="text-red-500 text-[10px] mt-1">{fieldErrors.firstname}</p>}
                                </div>
                            </div>
                            <div>
                                <label htmlFor="lastname" className="label-text">นามสกุล <span className="text-red-500">*</span></label>
                                <input
                                    id="lastname"
                                    type="text"
                                    name="lastname"
                                    value={formData.lastname}
                                    onChange={handleChange}
                                    className={`input-field ${fieldErrors.lastname ? 'border-red-500 ring-1 ring-red-500' : ''}`}
                                    placeholder="ระบุนามสกุล"
                                    required
                                />
                                {fieldErrors.lastname && <p className="text-red-500 text-[10px] mt-1">{fieldErrors.lastname}</p>}
                            </div>
                            <div className="grid grid-cols-2 gap-3">
                                <div>
                                    <label htmlFor="phone" className="label-text">หมายเลขโทรศัพท์ <span className="text-red-500">*</span></label>
                                    <input
                                        id="phone"
                                        type="tel"
                                        name="phone"
                                        value={formData.phone}
                                        onChange={handleChange}
                                        className={`input-field ${fieldErrors.phone ? 'border-red-500 ring-1 ring-red-500' : ''}`}
                                        placeholder="08xxxxxxxx"
                                        maxLength={12}
                                        required
                                    />
                                    {fieldErrors.phone && <p className="text-red-500 text-[10px] mt-1">{fieldErrors.phone}</p>}
                                </div>
                                <div>
                                    <label htmlFor="email" className="label-text">อีเมล (ถ้ามี)</label>
                                    <input
                                        id="email"
                                        type="email"
                                        name="email"
                                        value={formData.email}
                                        onChange={handleChange}
                                        className="input-field"
                                        placeholder="name@example.com"
                                    />
                                </div>
                            </div>
                        </CardContent>
                    </Card>

                    {/* Section 2: Location */}
                    <Card glass>
                        <CardHeader className="bg-gray-50/50 border-b border-gray-100 py-3">
                            <CardTitle className="text-sm flex items-center gap-2 text-gray-700 font-bold uppercase tracking-wider">
                                <Building2 className="w-4 h-4 text-primary" /> สถานที่ / หน่วยงาน
                            </CardTitle>
                        </CardHeader>
                        <CardContent className="p-4 space-y-4 pt-6">
                            <div>
                                <label htmlFor="agency" className="label-text">หน่วยงาน <span className="text-red-500">*</span></label>
                                <Select
                                    id="agency"
                                    name="agency"
                                    value={formData.agency}
                                    onChange={handleChange}
                                    options={[
                                        { value: 'ศูนย์ยุติธรรมชุมชน', label: 'ศูนย์ยุติธรรมชุมชน' },
                                        { value: 'ศูนย์ดำรงธรรม', label: 'ศูนย์ดำรงธรรม' },
                                        { value: 'สถานีตำรวจภูธร', label: 'สถานีตำรวจภูธร' },
                                    ]}
                                    placeholder="-- เลือกหน่วยงานของท่าน --"
                                    state={fieldErrors.agency ? 'error' : 'default'}
                                    required
                                />
                                {fieldErrors.agency && <p className="text-red-500 text-[10px] mt-1">{fieldErrors.agency}</p>}
                            </div>
                            <div>
                                <label htmlFor="province" className="label-text">จังหวัด <span className="text-red-500">*</span></label>
                                <Select
                                    id="province"
                                    value={selectedProvinceId || ''}
                                    onChange={handleProvinceChange}
                                    options={provinces.map((p) => ({
                                        value: String(p.PROVINCE_ID),
                                        label: p.PROVINCE_THAI,
                                    }))}
                                    placeholder="-- เลือกจังหวัด --"
                                    state={fieldErrors.province ? 'error' : 'default'}
                                    required
                                />
                                {fieldErrors.province && <p className="text-red-500 text-[10px] mt-1">{fieldErrors.province}</p>}
                            </div>
                            <div className="grid grid-cols-2 gap-3">
                                <div>
                                    <label htmlFor="district" className="label-text flex items-center gap-1">
                                        อำเภอ/เขต <span className="text-red-500">*</span> {loadingDistricts && <Loader2 className="h-4 w-4 animate-spin text-brand-500" />}
                                    </label>
                                    <Select
                                        id="district"
                                        value={selectedDistrictId || ''}
                                        onChange={handleDistrictChange}
                                        disabled={!selectedProvinceId}
                                        options={districts.map((d) => ({
                                            value: String(d.DISTRICT_ID),
                                            label: d.DISTRICT_THAI,
                                        }))}
                                        placeholder="-- เลือก --"
                                        state={districtError || fieldErrors.district ? 'error' : 'default'}
                                        required
                                    />
                                    {districtError && (
                                        <p className="text-red-500 text-[10px] mt-1">
                                            {districtError}{' '}
                                            <button type="button" onClick={retryDistricts} className="font-medium underline" aria-label="ลองโหลดรายชื่ออำเภออีกครั้ง">ลองใหม่</button>
                                        </p>
                                    )}
                                    {fieldErrors.district && <p className="text-red-500 text-[10px] mt-1">{fieldErrors.district}</p>}
                                </div>
                                <div>
                                    <label htmlFor="sub_district" className="label-text flex items-center gap-1">
                                        ตำบล/แขวง <span className="text-red-500">*</span> {loadingSubDistricts && <Loader2 className="h-4 w-4 animate-spin text-brand-500" />}
                                    </label>
                                    <Select
                                        id="sub_district"
                                        name="sub_district"
                                        onChange={handleSubDistrictChange}
                                        value={subDistricts.find(s => s.SUB_DISTRICT_THAI === formData.sub_district)?.SUB_DISTRICT_ID || ''}
                                        disabled={!selectedDistrictId}
                                        options={subDistricts.map((s) => ({
                                            value: String(s.SUB_DISTRICT_ID),
                                            label: s.SUB_DISTRICT_THAI,
                                        }))}
                                        placeholder="-- เลือก --"
                                        state={subDistrictError || fieldErrors.sub_district ? 'error' : 'default'}
                                        required
                                    />
                                    {subDistrictError && (
                                        <p className="text-red-500 text-[10px] mt-1">
                                            {subDistrictError}{' '}
                                            <button type="button" onClick={retrySubDistricts} className="font-medium underline" aria-label="ลองโหลดรายชื่อตำบลอีกครั้ง">ลองใหม่</button>
                                        </p>
                                    )}
                                    {fieldErrors.sub_district && <p className="text-red-500 text-[10px] mt-1">{fieldErrors.sub_district}</p>}
                                </div>
                            </div>
                        </CardContent>
                    </Card>

                    {/* Section 3: Details */}
                    <Card glass>
                        <CardHeader className="bg-gray-50/50 border-b border-gray-100 py-3">
                            <CardTitle className="text-sm flex items-center gap-2 text-gray-700 font-bold uppercase tracking-wider">
                                <MessageSquare className="w-4 h-4 text-primary" /> รายละเอียดคำร้อง
                            </CardTitle>
                        </CardHeader>
                        <CardContent className="p-4 space-y-4 pt-6">
                            <div>
                                <label htmlFor="topic_category" className="label-text">เรื่องที่ขอรับความช่วยเหลือ <span className="text-red-500">*</span></label>
                                <Select
                                    id="topic_category"
                                    name="topic_category"
                                    value={formData.topic_category}
                                    onChange={handleChange}
                                    options={Object.keys(taxonomy ?? TOPIC_OPTIONS).map((t) => ({
                                        value: t,
                                        label: t,
                                    }))}
                                    placeholder="-- เลือกหัวข้อ --"
                                    state={fieldErrors.topic_category ? 'error' : 'default'}
                                    required
                                />
                                {fieldErrors.topic_category && <p className="text-red-500 text-[10px] mt-1">{fieldErrors.topic_category}</p>}
                            </div>
                            {formData.topic_category && (
                                <div className="animate-in slide-in-from-top-2 duration-300">
                                    <label htmlFor="topic_subcategory" className="label-text">รายละเอียดเรื่อง <span className="text-red-500">*</span></label>
                                    <Select
                                        id="topic_subcategory"
                                        name="topic_subcategory"
                                        value={formData.topic_subcategory}
                                        onChange={handleChange}
                                        options={(taxonomy ?? TOPIC_OPTIONS)[formData.topic_category].map((s) => ({
                                            value: s,
                                            label: s,
                                        }))}
                                        placeholder="-- เลือกรายละเอียด --"
                                        state={fieldErrors.topic_subcategory ? 'error' : 'default'}
                                        required
                                    />
                                    {fieldErrors.topic_subcategory && <p className="text-red-500 text-[10px] mt-1">{fieldErrors.topic_subcategory}</p>}
                                </div>
                            )}
                            <div>
                                <label htmlFor="description" className="label-text">รายละเอียดเพิ่มเติม <span className="text-red-500">*</span></label>
                                <textarea
                                    id="description"
                                    name="description"
                                    value={formData.description}
                                    onChange={handleChange}
                                    rows={4}
                                    className={`input-field resize-none ${fieldErrors.description ? 'border-red-500 ring-1 ring-red-500' : ''}`}
                                    placeholder="ระบุรายละเอียดเหตุการณ์ หรือความประสงค์..."
                                    required
                                />
                                {fieldErrors.description && <p className="text-red-500 text-[10px] mt-1">{fieldErrors.description}</p>}
                            </div>
                        </CardContent>
                    </Card>

                    {/* Section 4: Attachments */}
                    <Card glass>
                        <CardHeader className="bg-gray-50/50 border-b border-gray-100 py-3">
                            <CardTitle className="text-sm flex items-center gap-2 text-gray-700 font-bold uppercase tracking-wider">
                                <Paperclip className="w-4 h-4 text-primary" /> เอกสารแนบ
                            </CardTitle>
                        </CardHeader>
                        <CardContent className="p-4 space-y-4 pt-6">
                            <div className="flex flex-wrap gap-4 py-8 px-2 border-2 border-dashed border-gray-200 rounded-xl bg-gray-50/50 justify-center">
                                {formData.attachments.length === 0 && (
                                    <div className="text-center w-full py-2">
                                        <p className="text-xs text-gray-400">ยังไม่มีไฟล์แนบ (ถ้ามี)</p>
                                    </div>
                                )}
                                {formData.attachments.map((file, idx) => (
                                    <div key={idx} className="relative group w-16 h-16 bg-white border border-gray-200 rounded-lg flex items-center justify-center shadow-sm">
                                        <button
                                            type="button"
                                            onClick={() => removeAttachment(idx)}
                                            className="absolute -top-2 -right-2 bg-red-500 text-white rounded-full p-0.5 shadow-md active:scale-95 transition-transform"
                                        >
                                            <X className="w-3 h-3" />
                                        </button>
                                        <Paperclip className="w-5 h-5 text-gray-400" />
                                    </div>
                                ))}
                                <label className="w-16 h-16 border-2 border-dashed border-primary/30 rounded-lg flex flex-col items-center justify-center text-primary cursor-pointer hover:bg-primary/5 transition-all active:scale-95">
                                    <Upload className="w-5 h-5" />
                                    <span className="text-[8px] font-bold mt-1 uppercase">เพิ่มไฟล์</span>
                                    <input type="file" className="hidden" onChange={handleFileUpload} accept="image/*,.pdf" />
                                </label>
                            </div>
                        </CardContent>
                    </Card>

                    {/* Actions */}
                    <div className="flex gap-4 pt-4 pb-12">
                        <Button
                            type="button"
                            variant="outline"
                            className="flex-1 py-6 text-lg font-medium border-2"
                            onClick={() => (isPristine ? confirmLeave() : requestLeave())}
                        >
                            ยกเลิก
                        </Button>
                        <Button
                            type="submit"
                            variant="primary"
                            className="flex-[2] py-6 text-lg font-bold shadow-lg shadow-primary/20"
                            isLoading={submitting}
                        >
                            {submitting ? 'กำลังส่งข้อมูล...' : 'ยืนยันข้อมูล'}
                        </Button>
                    </div>
                </form>
            <LeaveConfirmDialog
                isOpen={leaveOpen}
                isInLineApp={isInLineApp}
                onClose={cancelLeave}
                onConfirm={confirmLeave}
            />
            </main>

            {/* Confirmation Dialog */}
            {showConfirm && (
                <div className="fixed inset-0 z-[100] bg-black/60 backdrop-blur-sm flex items-end sm:items-center justify-center p-4 animate-in fade-in duration-300" role="dialog" aria-modal="true" aria-labelledby="confirm-dialog-title">
                    <Card glass className="w-full max-w-sm mb-4 sm:mb-0 shadow-2xl animate-in slide-in-from-bottom-4 duration-500 overflow-hidden">
                        <CardHeader className="text-center pb-2 bg-gray-50/50 pt-8">
                            <div className="w-16 h-16 bg-primary/10 rounded-full flex items-center justify-center mx-auto mb-4">
                                <Shield className="w-8 h-8 text-primary" />
                            </div>
                            <CardTitle id="confirm-dialog-title" className="text-xl">ยืนยันการส่งข้อมูล</CardTitle>
                        </CardHeader>
                        <CardContent className="space-y-4 pt-4">
                            <p className="text-center text-gray-500 text-sm">
                                กรุณาตรวจสอบข้อมูลให้ถูกต้อง<br />ก่อนทำการส่งคำร้องขอรับบริการ
                            </p>
                            <div className="flex flex-col gap-2 pt-2 pb-4">
                                <Button
                                    variant="primary"
                                    className="w-full py-4 font-bold text-lg"
                                    onClick={submitData}
                                    isLoading={submitting}
                                >
                                    ยืนยันและส่งข้อมูล
                                </Button>
                                <Button
                                    variant="ghost"
                                    className="w-full py-4 text-gray-500"
                                    onClick={() => setShowConfirm(false)}
                                    disabled={submitting}
                                >
                                    กลับไปแก้ไข
                                </Button>
                            </div>
                        </CardContent>
                    </Card>
                </div>
            )}

            <style jsx global>{`
                .label-text {
                    @apply block text-xs font-bold text-gray-600 mb-1.5 uppercase tracking-wide;
                }
                .input-field {
                    @apply w-full bg-white border border-gray-200 text-gray-900 text-sm rounded-lg focus:ring-primary focus:border-primary block p-2.5 outline-none transition-all;
                }
                .shadow-up {
                    box-shadow: 0 -4px 6px -1px rgba(0, 0, 0, 0.05);
                }
            `}</style>
        </div>
    )
}
