'use client';

import { useEffect } from 'react';
import { usePathname, useRouter } from 'next/navigation';

import { useAuth } from '@/contexts/AuthContext';
import { hasPageRight } from '@/lib/nav-access';
import { usePermissions } from '@/lib/permissions';
import { homePathFor } from '@/lib/route-permissions';

interface PageAccessGuardProps {
  children: React.ReactNode;
}

/**
 * F-033: the guard asks `lib/nav-access` instead of taking a role list. Three
 * declarations of the same rule (sidebar, a prop here, backend key) used to
 * disagree: DIRECTOR/HEAD saw the dashboard in the menu while this guard
 * bounced them back to it.
 */
export default function PageAccessGuard({ children }: PageAccessGuardProps) {
  const router = useRouter();
  const pathname = usePathname();
  const { user, isLoading, isAuthenticated, bootstrapFailed } = useAuth();
  const permissions = usePermissions();

  const isAllowed = hasPageRight(pathname, user?.role, permissions);

  useEffect(() => {
    // bootstrapFailed = auth state unknown (transient backend failure) —
    // AdminAuthGate shows the retry UI; redirecting to /login here would
    // discard a possibly-valid session.
    if (isLoading || bootstrapFailed) {
      return;
    }

    if (!isAuthenticated || !user) {
      router.replace('/login');
      return;
    }

    if (!isAllowed) {
      router.replace(homePathFor(user.role));
    }
  }, [bootstrapFailed, isAllowed, isAuthenticated, isLoading, router, user]);

  if (isLoading || !isAuthenticated || !isAllowed) {
    return (
      <div className="flex min-h-[320px] items-center justify-center">
        <div className="h-8 w-8 animate-spin rounded-full border-4 border-brand-500 border-t-transparent" />
      </div>
    );
  }

  return <>{children}</>;
}
