import Link from 'next/link';
import type { LucideIcon } from 'lucide-react';

import { useAuth } from '@/contexts/AuthContext';
import { canOpenPage } from '@/lib/nav-access';
import { usePermissions } from '@/lib/permissions';

export interface ProfileMenuLink {
  href: string;
  label: string;
  icon: LucideIcon;
  onlyFor?: 'AGENT';
}

interface ProfileMenuLinksProps {
  links: readonly ProfileMenuLink[];
  onNavigate: () => void;
}

/** The links of a profile menu, without the pages this role cannot open. */
export function ProfileMenuLinks({ links, onNavigate }: ProfileMenuLinksProps) {
  const role = useAuth().user?.role;
  const permissions = usePermissions();
  const offered = links.filter(
    ({ href, onlyFor }) => (!onlyFor || onlyFor === role) && canOpenPage(href, role, permissions),
  );

  return (
    <div className="py-1.5">
      {offered.map(({ href, label, icon: Icon }) => (
        <Link
          key={href}
          href={href}
          onClick={onNavigate}
          className="flex items-center gap-3 px-4 py-2.5 text-sm text-text-secondary hover:bg-muted transition-colors cursor-pointer"
          role="menuitem"
        >
          <Icon className="w-4 h-4 text-text-tertiary" />
          {label}
        </Link>
      ))}
    </div>
  );
}
