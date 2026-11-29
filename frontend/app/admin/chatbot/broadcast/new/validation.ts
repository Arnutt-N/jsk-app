export const LINE_MAX_TEXT_UTF16_UNITS = 5000;
export const LINE_MAX_ALT_TEXT_UTF16_UNITS = 400;
export const LINE_MAX_IMAGE_URL_LENGTH = 2000;

export type BroadcastMessageType = 'text' | 'image' | 'flex' | 'object_ref';

export interface BroadcastContentInput {
    title: string;
    message_type: BroadcastMessageType;
    textContent: string;
    imageUrl: string;
    imagePreviewUrl: string;
    flexJson: string;
    flexAltText: string;
    objectIdRef: string;
}

export interface BroadcastContentValidationResult {
    valid: boolean;
    error: string | null;
    content: Record<string, unknown> | null;
}

export function isValidHttpsUrl(raw: string): boolean {
    const trimmed = raw.trim();
    if (!trimmed || trimmed.length > LINE_MAX_IMAGE_URL_LENGTH) return false;
    try {
        const parsed = new URL(trimmed);
        return parsed.protocol === 'https:' && parsed.hostname.length > 0;
    } catch {
        return false;
    }
}

export function validateAndBuildBroadcastContent(
    input: BroadcastContentInput,
): BroadcastContentValidationResult {
    if (!input.title.trim()) {
        return { valid: false, error: 'กรุณาระบุชื่อแคมเปญ', content: null };
    }

    switch (input.message_type) {
        case 'text': {
            if (!input.textContent.trim()) {
                return { valid: false, error: 'กรุณาระบุข้อความที่ต้องการส่ง', content: null };
            }
            if (input.textContent.length > LINE_MAX_TEXT_UTF16_UNITS) {
                return {
                    valid: false,
                    error: `ข้อความยาวเกินขีดจำกัด ${LINE_MAX_TEXT_UTF16_UNITS} หน่วยอักขระ (UTF-16) ของ LINE`,
                    content: null,
                };
            }
            return { valid: true, error: null, content: { text: input.textContent } };
        }
        case 'image': {
            const orig = input.imageUrl.trim();
            if (!isValidHttpsUrl(orig)) {
                return {
                    valid: false,
                    error: 'กรุณาระบุ URL รูปภาพแบบ https:// ที่ถูกต้อง (ไม่เกิน 2,000 ตัวอักษร)',
                    content: null,
                };
            }
            const prev = input.imagePreviewUrl.trim();
            if (prev && !isValidHttpsUrl(prev)) {
                return {
                    valid: false,
                    error: 'URL รูปภาพตัวอย่างต้องเป็น https:// ที่ถูกต้อง (ไม่เกิน 2,000 ตัวอักษร)',
                    content: null,
                };
            }
            return {
                valid: true,
                error: null,
                content: { original_url: orig, preview_url: prev || orig },
            };
        }
        case 'flex': {
            const altText = (input.flexAltText || input.title).trim();
            if (!altText) {
                return { valid: false, error: 'กรุณาระบุข้อความสำรอง (Alt Text)', content: null };
            }
            if (altText.length > LINE_MAX_ALT_TEXT_UTF16_UNITS) {
                return {
                    valid: false,
                    error: `Alt Text ต้องไม่เกิน ${LINE_MAX_ALT_TEXT_UTF16_UNITS} หน่วยอักขระ (UTF-16)`,
                    content: null,
                };
            }
            if (!input.flexJson.trim()) {
                return { valid: false, error: 'กรุณาระบุ Flex JSON', content: null };
            }
            let parsed: unknown;
            try {
                parsed = JSON.parse(input.flexJson);
            } catch {
                return { valid: false, error: 'รูปแบบ Flex JSON ไม่ถูกต้อง', content: null };
            }
            if (
                typeof parsed !== 'object'
                || parsed === null
                || Array.isArray(parsed)
                || !['bubble', 'carousel'].includes(String((parsed as { type?: unknown }).type))
            ) {
                return {
                    valid: false,
                    error: "Flex JSON ต้องเป็นอ็อบเจกต์ที่มี type เป็น 'bubble' หรือ 'carousel'",
                    content: null,
                };
            }
            return {
                valid: true,
                error: null,
                content: { alt_text: altText, flex: parsed as Record<string, unknown> },
            };
        }
        case 'object_ref': {
            const objectId = input.objectIdRef.replace(/^\$/, '').trim();
            if (!objectId) {
                return { valid: false, error: 'กรุณาระบุ Reply Object ID', content: null };
            }
            return { valid: true, error: null, content: { object_id: objectId } };
        }
    }
}
