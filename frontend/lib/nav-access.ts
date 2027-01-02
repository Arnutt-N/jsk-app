import { capabilityOf, type MyPermissions } from './permissions';
import {
  canAccessRoute,
  capabilityAppliesTo,
  capabilityFor,
  isOffLimits,
  routeFor,
} from './route-permissions';

/**
 * Whether `role` holds the right to `pathname`.
 *
 * The role list is the PRE-LOAD fallback, not a second gate; once the served map
 * answers for the page's key it decides. Gating on both made a matrix grant
 * invisible: a DIRECTOR added to `access_live_chat` still matched neither the
 * hardcoded list nor the key check.
 */
export function hasPageRight(
  pathname: string,
  role: string | null | undefined,
  permissions: MyPermissions | null,
): boolean {
  const capability = capabilityFor(pathname);
  if (!capability || !permissions || !capabilityAppliesTo(pathname, role)) {
    return canAccessRoute(pathname, role);
  }
  return capabilityOf(permissions, capability);
}

/**
 * Whether to offer a link or button that leads to `pathname`. Hidden when the
 * page would turn the role away, and when the manifest does not list the page:
 * that link is a bug, not a permission decision.
 */
export function canOpenPage(
  pathname: string,
  role: string | null | undefined,
  permissions: MyPermissions | null,
): boolean {
  return (
    routeFor(pathname) !== undefined &&
    !isOffLimits(pathname, role) &&
    hasPageRight(pathname, role, permissions)
  );
}
