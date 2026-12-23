import { Badge } from '@/components/ui/Badge';

/** Marks a request the citizen filed in the LINE chat rather than through a form. */
export function ChatSourceBadge({ source }: { source?: string | null }) {
    if (source !== 'LINE_CHAT') return null;
    return <Badge variant="info">แจ้งผ่านแชท LINE</Badge>;
}
