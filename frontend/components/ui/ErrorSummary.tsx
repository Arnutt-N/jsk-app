'use client';

import React, { useEffect } from 'react';
import { AlertCircle } from 'lucide-react';
import { cn } from '@/lib/utils';

export interface ErrorSummaryItem {
  fieldId: string;
  message: string;
}

export interface ErrorSummaryProps {
  errors: ErrorSummaryItem[];
  title?: string;
  autoFocusFirst?: boolean;
  className?: string;
}

function focusField(fieldId: string) {
  const el = document.getElementById(fieldId);
  if (!el) return;
  const prefersReduced =
    typeof window !== 'undefined' &&
    typeof window.matchMedia === 'function' &&
    window.matchMedia('(prefers-reduced-motion: reduce)').matches;
  el.scrollIntoView?.({
    behavior: prefersReduced ? 'auto' : 'smooth',
    block: 'center',
  });
  el.focus({ preventScroll: true });
}

export function ErrorSummary({
  errors,
  title = 'กรุณาตรวจสอบข้อมูลที่ยังไม่ถูกต้อง',
  autoFocusFirst = false,
  className,
}: ErrorSummaryProps) {
  const firstFieldId = errors[0]?.fieldId;

  useEffect(() => {
    if (!autoFocusFirst || !firstFieldId) return;
    focusField(firstFieldId);
  }, [autoFocusFirst, firstFieldId]);

  if (errors.length === 0) return null;

  return (
    <div
      role="alert"
      aria-live="assertive"
      className={cn(
        'rounded-xl border border-danger/40 bg-danger-light/20 p-4 text-danger-text',
        className,
      )}
    >
      <div className="flex items-start gap-2.5">
        <AlertCircle className="mt-0.5 h-5 w-5 shrink-0 text-danger" aria-hidden="true" />
        <div className="min-w-0 flex-1">
          <h2 className="text-sm font-semibold text-danger-text">{title}</h2>
          <ul className="mt-2 space-y-1">
            {errors.map((error) => (
              <li key={`${error.fieldId}-${error.message}`}>
                <button
                  type="button"
                  onClick={() => focusField(error.fieldId)}
                  className="text-left text-sm underline underline-offset-2 hover:opacity-80 focus:outline-none focus-visible:ring-2 focus-visible:ring-danger focus-visible:ring-offset-2 rounded-sm cursor-pointer"
                >
                  {error.message}
                </button>
              </li>
            ))}
          </ul>
        </div>
      </div>
    </div>
  );
}

export default ErrorSummary;
