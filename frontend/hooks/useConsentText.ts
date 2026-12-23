'use client';

import { useEffect, useState } from 'react';

export interface Consent {
    text: string;
    version: string;
}

/** Mirrors the backend default, shown when the current text cannot be loaded. */
export const DEFAULT_CONSENT: Consent = {
    text: 'ข้อมูลของท่านจะถูกใช้เพื่อการวิเคราะห์และดำเนินการให้ความช่วยเหลือโดยบุคลากรของรัฐที่เกี่ยวข้องเท่านั้น ภายใต้กฎหมายคุ้มครองข้อมูลส่วนบุคคล (PDPA)',
    version: 'liff-pdpa-1',
};

/** The sentence on screen and its version, always as one pair. */
export function useConsentText(): Consent {
    const [consent, setConsent] = useState<Consent>(DEFAULT_CONSENT);

    useEffect(() => {
        let cancelled = false;
        const load = async () => {
            try {
                const res = await fetch('/api/v1/liff/consent');
                if (!res.ok) return;
                const body: Partial<Consent> = await res.json();
                if (!cancelled && body.text && body.version) {
                    setConsent({ text: body.text, version: body.version });
                }
            } catch {
                // The default stays on screen and is what gets recorded.
            }
        };
        void load();
        return () => {
            cancelled = true;
        };
    }, []);

    return consent;
}
