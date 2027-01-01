'use client';

import type { MouseEvent } from 'react';
import { ExternalLink } from 'lucide-react';

/** The ministry's notice. The chat links to the same page: backend chat_intake/cards.py. */
export const PRIVACY_NOTICE_URL = 'https://www.moj.go.th/th/view/qjyfq3tjg63cq4y3niwbxe17';

/** What the data is for, with the link to the full notice. It informs and asks for nothing. */
export function PrivacyNotice({ text }: { text: string }) {
  const openOutsideForm = (event: MouseEvent) => {
    if (!window.liff?.isInClient()) return;
    // Inside LINE a plain link can replace the form the citizen is filling in.
    try {
      window.liff.openWindow({ url: PRIVACY_NOTICE_URL, external: true });
      event.preventDefault();
    } catch {
      // LINE refused: let the plain link open the notice.
    }
  };

  return (
    <div className="mt-4 px-4 text-center text-sm leading-relaxed text-gray-600 dark:text-gray-400">
      <p>{text}</p>
      <a
        href={PRIVACY_NOTICE_URL}
        target="_blank"
        rel="noopener noreferrer"
        onClick={openOutsideForm}
        className="inline-flex min-h-11 items-center gap-1 font-semibold text-brand-700 underline underline-offset-2 dark:text-brand-300"
      >
        ประกาศความเป็นส่วนตัว
        <ExternalLink className="h-3.5 w-3.5" aria-hidden="true" />
      </a>
    </div>
  );
}
