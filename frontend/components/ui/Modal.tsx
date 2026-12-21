'use client';

import React, { useEffect, useRef, useCallback } from 'react';
import { X } from 'lucide-react';
import { createPortal } from 'react-dom';
import { cn } from '@/lib/utils';

// Several modals can be open at once (a warning over a form). The lock is
// reference-counted so the inner one closing cannot unlock the page behind it,
// and the count doubles as the one answer to "is a dialog above the page?"
let bodyLockCount = 0;

export function hasOpenDialog(): boolean {
  return bodyLockCount > 0;
}

interface ModalProps {
  isOpen: boolean;
  onClose: () => void;
  title?: string;
  description?: string;
  children: React.ReactNode;
  maxWidth?: 'sm' | 'md' | 'lg' | 'xl' | '2xl' | '3xl' | '4xl';
  showCloseButton?: boolean;
  closeOnBackdropClick?: boolean;
  /**
   * When true, all dismiss paths (Escape, backdrop click, X button) are
   * blocked. Callers pass their pending state here (e.g. ConfirmDialog
   * passes isLoading) so a slow request cannot be dismissed mid-flight.
   */
  dismissDisabled?: boolean;
  /** Alias for dismissDisabled used by async submit/confirm flows. */
  isPending?: boolean;
  /** Accessible name for dialogs that render their own heading in the body. */
  ariaLabel?: string;
}

export const Modal: React.FC<ModalProps> = ({
  isOpen,
  onClose,
  title,
  description,
  children,
  maxWidth = 'md',
  showCloseButton = true,
  closeOnBackdropClick = true,
  dismissDisabled = false,
  isPending = false,
  ariaLabel,
}) => {
  const isDismissLocked = dismissDisabled || isPending;
  useEffect(() => {
    if (!isOpen) return;
    bodyLockCount += 1;
    document.body.style.overflow = 'hidden';
    const scrollbarWidth = window.innerWidth - document.documentElement.clientWidth;
    document.body.style.paddingRight = `${scrollbarWidth}px`;
    return () => {
      bodyLockCount -= 1;
      if (bodyLockCount > 0) return;
      document.body.style.overflow = '';
      document.body.style.paddingRight = '';
    };
  }, [isOpen]);

  const modalRef = useRef<HTMLDivElement>(null);
  // Unique per instance so two titled modals mounted at once never share an id
  // (a11y-8 — duplicate `id="modal-title"` broke aria-labelledby resolution).
  const titleId = React.useId();
  const descriptionId = React.useId();

  const handleKeyDown = useCallback((e: KeyboardEvent) => {
    if (e.key === 'Escape') {
      // While a request is pending the dialog must not be dismissible, but the
      // Tab trap below still has to hold or focus escapes to the page behind.
      if (isDismissLocked) return;
      // Claim the key so a drawer or other window listener does not also act.
      e.preventDefault();
      onClose();
      return;
    }

    if (e.key === 'Tab' && modalRef.current) {
      const focusable = modalRef.current.querySelectorAll<HTMLElement>(
        'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
      );
      if (focusable.length === 0) {
        // A pending dialog disables every control. Without this the browser
        // moves focus to the page behind the modal.
        e.preventDefault();
        modalRef.current.focus();
        return;
      }

      const first = focusable[0];
      const last = focusable[focusable.length - 1];

      if (e.shiftKey) {
        if (document.activeElement === first) {
          e.preventDefault();
          last.focus();
        }
      } else {
        if (document.activeElement === last) {
          e.preventDefault();
          first.focus();
        }
      }
    }
  }, [onClose, isDismissLocked]);

  // Keydown listener only — re-running this effect (e.g. when a parent passes
  // an inline onClose whose identity changes every render) has no side effect
  // beyond re-attaching the listener.
  useEffect(() => {
    if (!isOpen) return;
    window.addEventListener('keydown', handleKeyDown);
    return () => window.removeEventListener('keydown', handleKeyDown);
  }, [isOpen, handleKeyDown]);

  // Focus capture/restore keyed on isOpen ONLY. This must never depend on
  // callback identity: typing in a controlled input re-renders the parent,
  // recreates inline callbacks, and a cleanup here would then yank focus out
  // of the input after every keystroke (the "type one character, click the
  // field again" bug on the create-category modal).
  useEffect(() => {
    if (!isOpen) return;
    // Capture the element that had focus before the modal opened so we can
    // restore it on close (WCAG 2.4.3). Mirrors MobileDrawer/TransferDialog.
    const previouslyFocused = document.activeElement as HTMLElement | null;
    const timer = setTimeout(() => {
      // Never override focus that already lives inside the modal. On slower
      // machines an imperative focus (e.g. a form error handler focusing an
      // invalid field) can land before this deferred timer fires; without this
      // guard the timer would yank focus back to the first focusable element
      // (the Close button) — the CI-red auto-replies create-category race.
      if (modalRef.current?.contains(document.activeElement)) return;
      const firstFocusable = modalRef.current?.querySelector<HTMLElement>(
        'button:not([disabled]), [href], input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])'
      );
      firstFocusable?.focus();
    }, 50);
    return () => {
      clearTimeout(timer);
      previouslyFocused?.focus();
    };
  }, [isOpen]);

  const maxWidthClasses = {
    sm: 'max-w-sm',
    md: 'max-w-md',
    lg: 'max-w-lg',
    xl: 'max-w-xl',
    '2xl': 'max-w-2xl',
    '3xl': 'max-w-3xl',
    '4xl': 'max-w-4xl',
  };

  if (typeof document === 'undefined' || !isOpen) return null;

  return createPortal(
    <div className="fixed inset-0 z-50 flex items-center justify-center p-4 animate-fade-in">
      {/* Backdrop */}
      <div
        data-testid="modal-backdrop"
        className="absolute inset-0 bg-black/50 backdrop-blur-sm transition-opacity"
        onClick={closeOnBackdropClick && !isDismissLocked ? onClose : undefined}
      />

      {/* Modal Content */}
      <div
        ref={modalRef}
        role="dialog"
        aria-modal="true"
        tabIndex={-1}
        {...(title
          ? { 'aria-labelledby': titleId }
          : { 'aria-label': ariaLabel ?? 'Dialog' })}
        {...(description ? { 'aria-describedby': descriptionId } : {})}
        className={cn(
          'relative bg-surface dark:bg-surface-dark rounded-2xl w-full',
          'shadow-2xl shadow-black/20 dark:shadow-black/60',
          'flex flex-col max-h-[90vh]',
          'animate-scale-in',
          maxWidthClasses[maxWidth]
        )}
      >
        {/* Header */}
        {(title || showCloseButton) && (
          <div className="flex items-center justify-between px-6 py-4 border-b border-border-default">
            {title ? (
              <div>
                <h3 id={titleId} className="text-lg font-semibold text-text-primary tracking-tight">
                  {title}
                </h3>
                {description && (
                  <p id={descriptionId} className="text-sm text-text-tertiary mt-0.5">{description}</p>
                )}
              </div>
            ) : (
              <div />
            )}
            {showCloseButton && (
              <button
                onClick={onClose}
                disabled={isDismissLocked}
                className="p-1.5 rounded-lg hover:bg-muted text-text-tertiary hover:text-text-primary transition-colors cursor-pointer disabled:cursor-not-allowed disabled:opacity-40 disabled:hover:bg-transparent"
                aria-label="Close modal"
              >
                <X className="w-5 h-5" />
              </button>
            )}
          </div>
        )}

        {/* Body */}
        <div className="p-6 overflow-y-auto scrollbar-thin">
          {children}
        </div>
      </div>
    </div>,
    document.body
  );
};

export default Modal;
