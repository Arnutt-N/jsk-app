"use client"

import { useState, useEffect, useRef } from 'react'
import Head from 'next/head'
import Script from 'next/script'
import type { Province } from '../../../types/location'
import { LoadingSpinner } from '@/components/ui/LoadingSpinner'
import { Select } from '@/components/ui/Select'
import { AGENCIES } from '@/lib/constants/agencies'
import { PREFIX_OPTIONS } from '@/lib/constants/prefixes'
import { isValidPhone } from '@/lib/liff/validation'
import { TOPIC_OPTIONS } from '@/lib/constants/categories'
import { loadTaxonomy, type TaxonomyTable } from '@/lib/booking/service-mapping'
import { logger } from '@/lib/logger';
import { useLiffInit, getWindowLiff } from '@/hooks/useLiffInit'
import { useAutoCloseCountdown } from '@/hooks/useAutoCloseCountdown'
import { useLocationCascade } from '@/hooks/useLocationCascade'
import { submitServiceRequest } from '@/lib/liff/submit-service-request'
import { uploadLiffMedia, attachmentCapMessage, readErrorDetail } from '@/lib/liff/upload-media'
import { SESSION_EXPIRED_MESSAGE, isSessionExpired } from '@/lib/liff/session-expired'
import { nextSubmissionAttempt, parseSubmitError, type SubmissionAttempt } from '@/lib/liff/submission-retry'
import SubmitConflictNotice from '@/components/liff/SubmitConflictNotice'

export default function LiffServiceRequestV2() {
    // --- STATE ---
    const [submitting, setSubmitting] = useState(false)
    const [error, setError] = useState<string | null>(null)
    const [submitConflict, setSubmitConflict] = useState(false)
    const [success, setSuccess] = useState(false)
    const [fieldErrors, setFieldErrors] = useState<Record<string, string>>({})

    // LIFF init (script-injected window.liff)
    const { profile, idToken, isInLineApp, initDone } = useLiffInit({
        getLiff: getWindowLiff,
        requireLiffId: true,
        redirectLogin: true,
        warnWhenSdkMissing: true,
        trackInLineApp: true,
        onError: () => setError('Failed to initialize LIFF. You might be opening this outside LINE.')
    })
    const loading = !initDone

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
                const res = await fetch('/api/v1/locations/provinces')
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

    // Handle Input Change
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

    // Handle Location Changes
    // Location changes delegate to the shared cascade hook.
    const handleProvinceChange = (e: React.ChangeEvent<HTMLSelectElement>) =>
        cascade.selectProvince(e.target.value, provinces)

    const handleDistrictChange = (e: React.ChangeEvent<HTMLSelectElement>) =>
        cascade.selectDistrict(e.target.value, cascade.districts)

    const handleSubDistrictChange = (e: React.ChangeEvent<HTMLSelectElement>) =>
        cascade.selectSubDistrict(e.target.value, cascade.subDistricts)

    // Handle File Upload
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
            window.scrollTo(0, 0)
            return
        }
        if (!validateForm()) {
            window.scrollTo(0, 0)
            return
        }
        setSubmitting(true)
        setError(null)
        setSubmitConflict(false)

        try {
            // Backend reads `phone_number` only — map the form's `phone` and
            // strip the raw key so the payload carries no dead field (D4).
            const { phone, ...rest } = formData
            const payload: Record<string, unknown> = {
                ...rest,
                phone_number: phone,
                line_user_id: profile?.userId || 'GUEST'
            }

            // Bind the id to the exact payload sent, not to the live form.
            // An edit after a lost reply gets a new id; an unchanged retry
            // replays the original case.
            const attempt = nextSubmissionAttempt(submissionRef.current, payload)
            submissionRef.current = attempt
            const res = await submitServiceRequest(payload, idToken, attempt.submissionId)

            if (!res.ok) {
                const parsed = parseSubmitError(await res.json())
                if (parsed.isSubmissionConflict) setSubmitConflict(true)
                throw new Error(parsed.message)
            }

            setSuccess(true)
            window.scrollTo(0, 0)
        } catch (err: unknown) {
            setError(err instanceof Error ? err.message : 'Failed to submit')
            window.scrollTo(0, 0)
        } finally {
            setSubmitting(false)
        }
    }

    const handleClose = () => {
        try {
            window.liff?.closeWindow()
        } catch {
            window.close()
        }
    }

    // Auto-close countdown on the success screen.
    const { timeLeft } = useAutoCloseCountdown(success && isInLineApp, handleClose)

    if (loading) {
        return (
            <div className="min-h-screen flex items-center justify-center bg-gray-50">
                <LoadingSpinner label="กำลังโหลด..." />
            </div>
        )
    }

    if (success) {
        return (
            <div className="min-h-screen p-4 bg-gray-50 flex items-center justify-center">
                <div className="bg-white rounded-2xl p-8 shadow-sm text-center max-w-sm w-full">
                    <div className="w-16 h-16 bg-green-100 rounded-full flex items-center justify-center mx-auto mb-4">
                        <svg className="w-8 h-8 text-green-600" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                            <path strokeLinecap="round" strokeLinejoin="round" strokeWidth="2" d="M5 13l4 4L19 7" />
                        </svg>
                    </div>
                    <h2 className="text-xl font-bold text-gray-900 mb-2">บันทึกข้อมูลสำเร็จ</h2>
                    <p className="text-gray-500 mb-2">เจ้าหน้าที่ได้รับเรื่องของท่านแล้ว<br />เราจะดำเนินการตรวจสอบโดยเร็วที่สุด</p>
                    <p className="text-xs text-gray-400 mb-6">(ปิดหน้าต่างอัตโนมัติใน {timeLeft} วินาที)</p>
                    <button
                        onClick={handleClose}
                        className="w-full bg-gray-900 text-white py-3 rounded-xl font-medium"
                    >
                        ปิดหน้าต่าง
                    </button>
                </div>
            </div>
        )
    }

    return (
        <div className="min-h-screen bg-gray-50 pb-safe">
            <Head>
                <title>ยื่นคำร้องขอรับความช่วยเหลือ</title>
                <meta name="viewport" content="width=device-width, initial-scale=1" />
            </Head>
            <Script src="https://static.line-scdn.net/liff/edge/2/sdk.js" strategy="beforeInteractive" />

            <div className="bg-brand-600 border-b sticky top-0 z-50 px-4 py-3 text-white shadow-lg">
                <h1 className="text-lg font-bold">ยื่นคำร้อง (V2-Nationwide)</h1>
                <p className="text-xs opacity-80">ยุติธรรมจังหวัดสกลนคร | API: {provinces.length > 0 ? 'Connected' : 'Connecting...'}</p>
            </div>

            <form onSubmit={handleSubmit} className="liff-form p-4 space-y-6 max-w-lg mx-auto">
                {error && (
                    <div className="p-3 bg-red-50 text-red-600 text-sm rounded-xl border border-red-100">
                        {error}
                    </div>
                )}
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

                {/* --- 1. ข้อมูลส่วนตัว --- */}
                <section className="space-y-4">
                    <div className="flex items-center gap-2 mb-2">
                        <div className="w-1 h-6 bg-primary rounded-full"></div>
                        <h2 className="text-sm font-semibold text-gray-900">ข้อมูลผู้ยื่นคำร้อง</h2>
                    </div>

                    <div className="grid grid-cols-3 gap-3">
                        <div className="col-span-1">
                            <label htmlFor="prefix" className="block text-xs font-medium text-gray-700 mb-1">คำนำหน้า</label>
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
                            <label htmlFor="firstname" className="block text-xs font-medium text-gray-700 mb-1">ชื่อ</label>
                            <input
                                id="firstname"
                                type="text"
                                name="firstname"
                                value={formData.firstname}
                                onChange={handleChange}
                                className={`w-full p-2.5 rounded-xl border-gray-200 bg-white text-sm ${fieldErrors.firstname ? 'border-red-500 ring-1 ring-red-500' : ''}`}
                                placeholder="ชื่อจริง"
                                required
                            />
                            {fieldErrors.firstname && <p className="text-red-500 text-[10px] mt-1">{fieldErrors.firstname}</p>}
                        </div>
                    </div>

                    <div>
                        <label htmlFor="lastname" className="block text-xs font-medium text-gray-700 mb-1">นามสกุล</label>
                        <input
                            id="lastname"
                            type="text"
                            name="lastname"
                            value={formData.lastname}
                            onChange={handleChange}
                            className={`w-full p-2.5 rounded-xl border-gray-200 bg-white text-sm ${fieldErrors.lastname ? 'border-red-500 ring-1 ring-red-500' : ''}`}
                            placeholder="นามสกุล"
                            required
                        />
                        {fieldErrors.lastname && <p className="text-red-500 text-[10px] mt-1">{fieldErrors.lastname}</p>}
                    </div>

                    <div className="grid grid-cols-2 gap-3">
                        <div>
                            <label htmlFor="phone" className="block text-xs font-medium text-gray-700 mb-1">เบอร์โทรศัพท์</label>
                            <input
                                id="phone"
                                type="tel"
                                name="phone"
                                value={formData.phone}
                                onChange={handleChange}
                                className={`w-full p-2.5 rounded-xl border-gray-200 bg-white text-sm ${fieldErrors.phone ? 'border-red-500 ring-1 ring-red-500' : ''}`}
                                placeholder="08xxxxxxxx"
                                maxLength={12}
                                required
                            />
                            {fieldErrors.phone && <p className="text-red-500 text-[10px] mt-1">{fieldErrors.phone}</p>}
                        </div>
                        <div>
                            <label htmlFor="email" className="block text-xs font-medium text-gray-700 mb-1">อีเมล (ถ้ามี)</label>
                            <input
                                id="email"
                                type="email"
                                name="email"
                                value={formData.email}
                                onChange={handleChange}
                                className="w-full p-2.5 rounded-xl border-gray-200 bg-white text-sm"
                                placeholder="name@example.com"
                            />
                        </div>
                    </div>
                </section>

                <hr className="border-dashed border-gray-200" />

                {/* --- 2. ข้อมูลสถานที่/หน่วยงาน --- */}
                <section className="space-y-4">
                    <div className="flex items-center gap-2 mb-2">
                        <div className="w-1 h-6 bg-primary rounded-full"></div>
                        <h2 className="text-sm font-semibold text-gray-900">สถานที่ / หน่วยงาน</h2>
                    </div>

                    <div>
                        <label htmlFor="agency" className="block text-xs font-medium text-gray-700 mb-1">หน่วยงานเจ้าของเรื่อง</label>
                        <Select
                            id="agency"
                            name="agency"
                            value={formData.agency}
                            onChange={handleChange}
                            options={AGENCIES.map((agency) => ({
                                value: agency.value,
                                label: agency.label,
                            }))}
                            placeholder="-- เลือกหน่วยงาน --"
                            state={fieldErrors.agency ? 'error' : 'default'}
                            required
                        />
                        {fieldErrors.agency && <p className="text-red-500 text-[10px] mt-1">{fieldErrors.agency}</p>}
                    </div>

                    {/* Cascading Location: Province -> District -> SubDistrict */}
                    <div>
                        <label htmlFor="province" className="block text-xs font-medium text-gray-700 mb-1">จังหวัด</label>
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
                            <label htmlFor="district" className="block text-xs font-medium text-gray-700 mb-1">
                                อำเภอ/เขต {loadingDistricts && "..."}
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
                            <label htmlFor="sub_district" className="block text-xs font-medium text-gray-700 mb-1">
                                ตำบล/แขวง {loadingSubDistricts && "..."}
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
                </section>

                <hr className="border-dashed border-gray-200" />

                {/* --- 3. รายละเอียดการขอรับบริการ --- */}
                <section className="space-y-4">
                    <div className="flex items-center gap-2 mb-2">
                        <div className="w-1 h-6 bg-primary rounded-full"></div>
                        <h2 className="text-sm font-semibold text-gray-900">รายละเอียดคำร้อง</h2>
                    </div>

                    <div>
                        <label htmlFor="topic_category" className="block text-xs font-medium text-gray-700 mb-1">เรื่องที่ขอรับความช่วยเหลือ</label>
                        <Select
                            id="topic_category"
                            name="topic_category"
                            value={formData.topic_category}
                            onChange={handleChange}
                            options={Object.keys(taxonomy ?? TOPIC_OPTIONS).map((topic) => ({
                                value: topic,
                                label: topic,
                            }))}
                            placeholder="-- เลือกหัวข้อ --"
                            state={fieldErrors.topic_category ? 'error' : 'default'}
                            required
                        />
                        {fieldErrors.topic_category && <p className="text-red-500 text-[10px] mt-1">{fieldErrors.topic_category}</p>}
                    </div>

                    {formData.topic_category && (taxonomy ?? TOPIC_OPTIONS)[formData.topic_category] && (
                        <div className="animate-fade-in-up">
                            <label htmlFor="topic_subcategory" className="block text-xs font-medium text-gray-700 mb-1">รายละเอียดเรื่อง</label>
                            <Select
                                id="topic_subcategory"
                                name="topic_subcategory"
                                value={formData.topic_subcategory}
                                onChange={handleChange}
                                options={(taxonomy ?? TOPIC_OPTIONS)[formData.topic_category].map((sub) => ({
                                    value: sub,
                                    label: sub,
                                }))}
                                placeholder="-- เลือกรายละเอียด --"
                                state={fieldErrors.topic_subcategory ? 'error' : 'default'}
                                required
                            />
                            {fieldErrors.topic_subcategory && <p className="text-red-500 text-[10px] mt-1">{fieldErrors.topic_subcategory}</p>}
                        </div>
                    )}

                    <div>
                        <label htmlFor="description" className="block text-xs font-medium text-gray-700 mb-1">รายละเอียดเพิ่มเติม</label>
                        <textarea
                            id="description"
                            name="description"
                            value={formData.description}
                            onChange={handleChange}
                            rows={4}
                            className={`w-full p-3 rounded-xl border-gray-200 bg-white text-sm resize-none ${fieldErrors.description ? 'border-red-500 ring-1 ring-red-500' : ''}`}
                            placeholder="ระบุรายละเอียดเหตุการณ์ หรือความประสงค์..."
                        />
                        {fieldErrors.description && <p className="text-red-500 text-[10px] mt-1">{fieldErrors.description}</p>}
                    </div>

                    {/* File Upload */}
                    <div>
                        <label className="block text-xs font-medium text-gray-700 mb-2">เอกสารแนบ (รูปภาพ/PDF) - ถ้ามี</label>
                        <div className="flex gap-2 mb-2 overflow-x-auto pb-2">
                            {formData.attachments.map((file, idx) => (
                                <div key={file.id} className="relative flex-shrink-0 bg-gray-100 border rounded-lg p-2 w-24 h-24 flex flex-col items-center justify-center text-center">
                                    <button
                                        type="button"
                                        onClick={() => removeAttachment(idx)}
                                        className="absolute -top-2 -right-2 bg-red-500 text-white rounded-full p-1 shadow-sm"
                                    >
                                        <svg className="w-3 h-3" fill="none" stroke="currentColor" viewBox="0 0 24 24"><path strokeLinecap="round" strokeLinejoin="round" strokeWidth="2" d="M6 18L18 6M6 6l12 12" /></svg>
                                    </button>
                                    <div className="text-xs text-gray-500 truncate w-full px-1">{file.name}</div>
                                </div>
                            ))}

                            <label className="flex-shrink-0 w-24 h-24 border-2 border-dashed border-gray-300 rounded-lg flex flex-col items-center justify-center text-gray-400 cursor-pointer hover:bg-gray-50 active:bg-gray-100">
                                <svg className="w-8 h-8 mb-1" fill="none" stroke="currentColor" viewBox="0 0 24 24">
                                    <path strokeLinecap="round" strokeLinejoin="round" strokeWidth="2" d="M12 4v16m8-8H4" />
                                </svg>
                                <span className="text-xs">เพิ่มไฟล์</span>
                                <input type="file" className="hidden" onChange={handleFileUpload} accept="image/*,.pdf" />
                            </label>
                        </div>
                    </div>
                </section>

                <button
                    type="submit"
                    disabled={submitting}
                    className="w-full bg-primary text-white font-bold py-3.5 rounded-xl shadow-lg shadow-primary/30 active:scale-[0.98] transition-all disabled:opacity-70 disabled:cursor-not-allowed"
                >
                    {submitting ? 'กำลังบันทึก...' : 'บันทึกข้อมูล'}
                </button>

                <p className="text-center text-xs text-gray-400 pb-8">
                    ข้อมูลของท่านจะถูกเก็บเป็นความลับ <br />
                    และใช้เพื่อการดำเนินการให้ความช่วยเหลือเท่านั้น
                </p>
            </form>
        </div>
    )
}
