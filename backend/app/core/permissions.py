"""Role-based permissions for request workflow actions.

Stage 2 (DB-backed): The policy is loaded from the `permission_settings`
table and cached in-process. SUPER_ADMIN / ADMIN can edit the policy at
/admin/settings/permissions; the cache is invalidated on save so the
new policy takes effect on the next read.

The hardcoded `DEFAULT_POLICY` below remains as a fallback for two
cases:
  1. Bootstrap -- DB row missing for a key (e.g. before migration runs).
  2. Failure -- cache load failed; we degrade gracefully rather than
     locking everyone out.

All call sites import the helper functions (`can_assign`,
`can_self_assign`, `can_edit_permission_settings`,
`get_permission_summary`); the storage swap from Stage 1's hardcoded
frozensets to DB lookup is invisible to them.

Default policy keys (must match `permission_settings.key` rows):
  Key                          Roles
  ---------------------------  -------------------------------------
  assign_request               SUPER_ADMIN, ADMIN, DIRECTOR, HEAD
  self_assign_request          SUPER_ADMIN, ADMIN, DIRECTOR, HEAD
  edit_permission_settings     SUPER_ADMIN, ADMIN
  revert_approval              SUPER_ADMIN, ADMIN, DIRECTOR, HEAD
  complete_request             SUPER_ADMIN, ADMIN, DIRECTOR, HEAD, AGENT
  reject_request               SUPER_ADMIN, ADMIN, DIRECTOR, HEAD, AGENT
  edit_request_details         SUPER_ADMIN, ADMIN
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Iterable, Literal, NamedTuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.user import UserRole

logger = logging.getLogger(__name__)

# Permission keys -- treated as constants so call sites and tests don't
# stringify ad-hoc.
KEY_ASSIGN = "assign_request"
KEY_SELF_ASSIGN = "self_assign_request"
KEY_EDIT_SETTINGS = "edit_permission_settings"
KEY_REVERT = "revert_approval"
KEY_EDIT_REQUEST_DETAILS = "edit_request_details"
# Closing and rejecting. The owner decided on 2027-01-02 that an AGENT does both
# on their own requests; the switches in Settings take AGENT out of a key when
# that step must go through a head or director.
KEY_COMPLETE_REQUEST = "complete_request"
KEY_REJECT_REQUEST = "reject_request"

# Phase 3 -- module-based keys (Chatbot Management).
KEY_MANAGE_BROADCAST = "manage_broadcast"
KEY_MANAGE_AUTO_REPLIES = "manage_auto_replies"
KEY_MANAGE_RICH_MENUS = "manage_rich_menus"
KEY_MANAGE_REPLY_OBJECTS = "manage_reply_objects"
KEY_EXPORT_CHAT = "export_chat"

# Phase 3 -- module-based keys (System & Utilities).
KEY_MANAGE_USERS = "manage_users"
KEY_MANAGE_FILES = "manage_files"
KEY_VIEW_REPORTS = "view_reports"
KEY_VIEW_AUDIT_LOG = "view_audit_log"
KEY_EDIT_SYSTEM_SETTINGS = "edit_settings"
KEY_IMAGE_RESIZE = "image_resize"

# P1.2a -- configurable auth gates (deps.py). Replace the three
# hardcoded role allowlists in get_current_admin/manager/staff with
# DB-configurable permission keys via the existing matrix UI. DEFAULT
# values mirror today's hardcoded sets so the PR ships dark.
KEY_ACCESS_ADMIN_ENDPOINTS = "access_admin_endpoints"
KEY_ACCESS_MANAGER_ENDPOINTS = "access_manager_endpoints"
KEY_ACCESS_STAFF_ENDPOINTS = "access_staff_endpoints"

# NEW-3 -- configurable live-chat WebSocket gate. Replaces the hardcoded
# {ADMIN, SUPER_ADMIN, AGENT} set in ws_live_chat.py:53 (WS auth) +
# sessions.py:236 (transfer target). DEFAULT preserves today's set;
# SUPER_ADMIN opts DIRECTOR/HEAD in via the matrix UI. This is the WS
# gate; access_staff_endpoints is the HTTP gate -- different layers.
KEY_ACCESS_LIVE_CHAT = "access_live_chat"

# D7 -- granular admin gates: credentials management and business-hours
# editing move off the broad edit_settings/admin gates onto their own keys.
KEY_MANAGE_CREDENTIALS = "manage_credentials"
KEY_EDIT_BUSINESS_HOURS = "edit_business_hours"

# Shared taxonomy (Candidate B): admin CRUD over service categories/topics.
# Gated via require_permission (D7 precedent); DEFAULT mirrors other MANAGE keys.
KEY_MANAGE_TAXONOMY = "manage_taxonomy"

# Hardcoded fallback used when the DB row is missing OR the cache hasn't
# loaded yet. Mirrors the migration seed values.
DEFAULT_POLICY: dict[str, frozenset[UserRole]] = {
    KEY_ASSIGN: frozenset({
        UserRole.SUPER_ADMIN,
        UserRole.ADMIN,
        UserRole.DIRECTOR,
        UserRole.HEAD,
    }),
    KEY_SELF_ASSIGN: frozenset({
        UserRole.SUPER_ADMIN,
        UserRole.ADMIN,
        UserRole.DIRECTOR,
        UserRole.HEAD,
    }),
    KEY_EDIT_SETTINGS: frozenset({
        UserRole.SUPER_ADMIN,
        UserRole.ADMIN,
    }),
    KEY_REVERT: frozenset({
        UserRole.SUPER_ADMIN,
        UserRole.ADMIN,
        UserRole.DIRECTOR,
        UserRole.HEAD,
    }),
    KEY_COMPLETE_REQUEST: frozenset({
        UserRole.SUPER_ADMIN,
        UserRole.ADMIN,
        UserRole.DIRECTOR,
        UserRole.HEAD,
        UserRole.AGENT,
    }),
    KEY_REJECT_REQUEST: frozenset({
        UserRole.SUPER_ADMIN,
        UserRole.ADMIN,
        UserRole.DIRECTOR,
        UserRole.HEAD,
        UserRole.AGENT,
    }),
    KEY_EDIT_REQUEST_DETAILS: frozenset({
        UserRole.SUPER_ADMIN,
        UserRole.ADMIN,
    }),
    # --- Phase 3: Chatbot Management ---
    KEY_MANAGE_BROADCAST: frozenset({UserRole.SUPER_ADMIN, UserRole.ADMIN}),
    KEY_MANAGE_AUTO_REPLIES: frozenset({UserRole.SUPER_ADMIN, UserRole.ADMIN}),
    # NOTE: no VIEWER. The sidebar used to list Rich Menus / Reply Objects for
    # VIEWER while these keys excluded the role; the menu now follows the matrix
    # (F-031), so the honest fix is to stop promising a page whose write action
    # the same key forbids. Adding VIEWER here would grant create/update on
    # /admin/reply-objects and /admin/rich-menus — see the view-only routes.
    KEY_MANAGE_RICH_MENUS: frozenset({UserRole.SUPER_ADMIN, UserRole.ADMIN}),
    KEY_MANAGE_REPLY_OBJECTS: frozenset({UserRole.SUPER_ADMIN, UserRole.ADMIN}),
    KEY_EXPORT_CHAT: frozenset({UserRole.SUPER_ADMIN, UserRole.ADMIN}),
    # --- Phase 3: System & Utilities ---
    KEY_MANAGE_USERS: frozenset({UserRole.SUPER_ADMIN, UserRole.ADMIN}),
    KEY_MANAGE_FILES: frozenset({UserRole.SUPER_ADMIN, UserRole.ADMIN}),
    # Managers (DIRECTOR/HEAD) may VIEW reports; writes stay ADMIN+.
    KEY_VIEW_REPORTS: frozenset({
        UserRole.SUPER_ADMIN,
        UserRole.ADMIN,
        UserRole.DIRECTOR,
        UserRole.HEAD,
        UserRole.VIEWER,
    }),
    KEY_VIEW_AUDIT_LOG: frozenset({UserRole.SUPER_ADMIN, UserRole.ADMIN}),
    KEY_EDIT_SYSTEM_SETTINGS: frozenset({UserRole.SUPER_ADMIN, UserRole.ADMIN}),
    KEY_IMAGE_RESIZE: frozenset({UserRole.SUPER_ADMIN, UserRole.ADMIN}),
    KEY_MANAGE_CREDENTIALS: frozenset({UserRole.SUPER_ADMIN, UserRole.ADMIN}),
    KEY_EDIT_BUSINESS_HOURS: frozenset({UserRole.SUPER_ADMIN, UserRole.ADMIN}),
    KEY_MANAGE_TAXONOMY: frozenset({UserRole.SUPER_ADMIN, UserRole.ADMIN}),
    # --- P1.2a: Configurable auth gates (deps.py) ---
    # Mirror the hardcoded role sets in get_current_admin/manager/staff
    # so the PR ships dark (zero behavior change). SUPER_ADMIN stays in
    # every set by default; the lockout safeguard in settings.py
    # prevents removing SUPER_ADMIN only from access_admin_endpoints
    # (the settings-UI gate).
    KEY_ACCESS_ADMIN_ENDPOINTS: frozenset({UserRole.SUPER_ADMIN, UserRole.ADMIN}),
    KEY_ACCESS_MANAGER_ENDPOINTS: frozenset({
        UserRole.SUPER_ADMIN,
        UserRole.ADMIN,
        UserRole.DIRECTOR,
        UserRole.HEAD,
    }),
    KEY_ACCESS_STAFF_ENDPOINTS: frozenset({
        UserRole.SUPER_ADMIN,
        UserRole.ADMIN,
        UserRole.AGENT,
        UserRole.DIRECTOR,
        UserRole.HEAD,
    }),
    # --- NEW-3: Live-chat WebSocket gate ---
    # Mirrors the pre-NEW-3 hardcoded set in ws_live_chat.py:53 and
    # sessions.py:236 so the PR ships dark. SUPER_ADMIN opts DIRECTOR/
    # HEAD in via the matrix UI; under DEFAULT_POLICY they stay out
    # (today's behavior).
    KEY_ACCESS_LIVE_CHAT: frozenset({UserRole.SUPER_ADMIN, UserRole.ADMIN, UserRole.AGENT}),
}

# Legacy aliases kept for any code that still references them.
# Prefer DEFAULT_POLICY[KEY_*] in new code.
VIEWER_READ_KEYS: frozenset[str] = frozenset({KEY_VIEW_REPORTS})

ASSIGN_ALLOWED_ROLES: frozenset[UserRole] = DEFAULT_POLICY[KEY_ASSIGN]
SELF_ASSIGN_ALLOWED_ROLES: frozenset[UserRole] = DEFAULT_POLICY[KEY_SELF_ASSIGN]
PERMISSION_SETTINGS_EDITOR_ROLES: frozenset[UserRole] = DEFAULT_POLICY[KEY_EDIT_SETTINGS]

# In-process cache populated lazily by load_policy(db). When None the
# helpers fall back to DEFAULT_POLICY.
_policy_cache: dict[str, frozenset[UserRole]] | None = None

# Monotonic timestamp of the last successful load. `load_policy` is only called
# at startup and by the PATCH handler, so without a TTL a revocation edited on
# one worker never reaches the others (F-002). `refresh_policy_if_stale` bounds
# that window to POLICY_CACHE_TTL_SECONDS.
_policy_loaded_at: float | None = None

# How long a cached matrix may be served before the next request re-reads it.
# 30s keeps the common-path cost at zero (an in-process dict read) while making
# a revocation reach every worker within half a minute.
POLICY_CACHE_TTL_SECONDS = 30.0

# Ceiling on one refresh round-trip. Without it a DB that accepts the TCP
# connection but never answers would park every `require_permission` request
# (102 call sites) until the client gave up, instead of denying at the TTL.
POLICY_REFRESH_TIMEOUT_SECONDS = 5.0

_policy_session_factory_cache = None


def _policy_session_factory():
    """Session factory for the policy re-read, on a NullPool engine.

    Built lazily and cached per process. NullPool because the refresh can run
    on any event loop — a request served by a TestClient portal, for instance —
    and a pooled connection created on one loop cannot be reused on another
    ("got Future attached to a different loop"). With NullPool every connection
    stays on the caller's loop, and since the refresh runs at most once per TTL
    per worker the extra connect is cheaper than the alternative.
    """
    global _policy_session_factory_cache
    if _policy_session_factory_cache is None:
        # Local imports: engine construction is not needed by unit tests that
        # never refresh.
        from sqlalchemy.ext.asyncio import AsyncSession as _AsyncSession
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
        from sqlalchemy.pool import NullPool

        from app.core.config import settings

        engine = create_async_engine(str(settings.DATABASE_URL), poolclass=NullPool)
        _policy_session_factory_cache = async_sessionmaker(
            engine, class_=_AsyncSession, expire_on_commit=False
        )
    return _policy_session_factory_cache


def _coerce_roles(values: Iterable[str]) -> frozenset[UserRole]:
    """Convert a sequence of stringified role names to UserRole enums.

    Unknown values are dropped with a warning rather than raising, so a
    typo in the DB row doesn't take the auth check offline.
    """
    out: set[UserRole] = set()
    for v in values:
        try:
            out.add(UserRole(v))
        except ValueError:
            logger.warning("Ignoring unknown role %r in permission_settings", v)
    return frozenset(out)


async def load_policy(db: AsyncSession) -> dict[str, frozenset[UserRole]]:
    """Read every row from permission_settings and refresh the cache.

    Defensive: any key missing from the DB falls back to the
    DEFAULT_POLICY entry so a partial table doesn't break checks.
    Returns the merged policy.
    """
    # Local import to avoid a circular ORM/Base import at module load.
    from app.models.permission_setting import PermissionSetting

    global _policy_cache, _policy_loaded_at

    try:
        result = await db.execute(select(PermissionSetting))
        rows = result.scalars().all()
    except Exception as exc:  # noqa: BLE001 -- deny, never widen
        # F-004: this used to fall back to DEFAULT_POLICY, which is the
        # BOOTSTRAP policy and more permissive than a hardened production
        # matrix. A transient read error therefore restored rights an operator
        # had revoked, for the life of the process. Deny every key instead
        # (every value an empty frozenset) and leave the cache marked loaded so
        # the retry is bounded by the TTL rather than by traffic.
        logger.error(
            "Failed to load permission_settings: %s — denying all permission "
            "checks until the next successful refresh",
            exc,
        )
        _policy_cache = {key: frozenset() for key in ALL_PERMISSION_KEYS}
        _policy_loaded_at = time.monotonic()
        return _policy_cache

    db_policy: dict[str, frozenset[UserRole]] = {}
    for row in rows:
        roles = row.allowed_roles or []
        db_policy[row.key] = _coerce_roles(roles)

    # Merge: DB values override defaults, but defaults fill any missing keys.
    merged = {**DEFAULT_POLICY, **db_policy}
    _policy_cache = merged
    _policy_loaded_at = time.monotonic()
    return merged


# Friendly Thai descriptions surfaced in the Settings UI when the
# self-heal hook below has to insert a missing row. They mirror the
# strings seeded by alembic migration n4o5p6q7r8s9 so the UI looks
# identical regardless of which path populated the table.
_SEED_DESCRIPTIONS: dict[str, str] = {
    KEY_ASSIGN: "มอบหมายงานให้ผู้อื่น",
    KEY_SELF_ASSIGN: "รับเรื่องเอง (self-assign)",
    KEY_EDIT_SETTINGS: "แก้ไขการตั้งค่าสิทธิ์",
    KEY_REVERT: "เปิดคำร้องที่ปิดหรือปฏิเสธแล้วขึ้นมาใหม่",
    KEY_COMPLETE_REQUEST: "ปิดคำร้อง (เสร็จสิ้น)",
    KEY_REJECT_REQUEST: "ปฏิเสธคำร้อง",
    KEY_EDIT_REQUEST_DETAILS: "แก้ไขข้อมูลคำร้อง (รายละเอียด/ผู้ติดต่อ)",
    # --- Phase 3: Chatbot Management ---
    KEY_MANAGE_BROADCAST: "จัดการ Broadcast (สร้าง/แก้/ส่ง/ตั้งเวลา)",
    KEY_MANAGE_AUTO_REPLIES: "จัดการข้อความตอบกลับอัตโนมัติ (intents/keywords/responses)",
    KEY_MANAGE_RICH_MENUS: "จัดการ Rich Menu",
    KEY_MANAGE_REPLY_OBJECTS: "จัดการ Reply Objects",
    KEY_EXPORT_CHAT: "ส่งออกประวัติแชต (CSV/PDF)",
    # --- Phase 3: System & Utilities ---
    KEY_MANAGE_USERS: "จัดการผู้ใช้ (สร้าง/แก้/ลบ/รีเซ็ตรหัสผ่าน)",
    KEY_MANAGE_FILES: "จัดการไฟล์ (อัปโหลด/ลบ/ลิงก์สาธารณะ)",
    KEY_VIEW_REPORTS: "ดูรายงานและสถิติ",
    KEY_VIEW_AUDIT_LOG: "ดู Audit Log",
    KEY_EDIT_SYSTEM_SETTINGS: "แก้ไขการตั้งค่าระบบ (credentials/integrations)",
    KEY_IMAGE_RESIZE: "ใช้เครื่องมือ Image Resize",
    KEY_MANAGE_CREDENTIALS: "จัดการรหัสเชื่อมต่อ (credentials/integrations)",
    KEY_EDIT_BUSINESS_HOURS: "แก้เวลาทำการ (business hours)",
    KEY_MANAGE_TAXONOMY: "จัดการหมวดหมู่บริการ (taxonomy)",
    # --- P1.2a: Configurable auth gates (deps.py) ---
    KEY_ACCESS_ADMIN_ENDPOINTS: "เข้าใช้งาน admin endpoints (gate เข้า settings UI)",
    KEY_ACCESS_MANAGER_ENDPOINTS: "เข้าใช้งาน manager-level endpoints (request workflow)",
    KEY_ACCESS_STAFF_ENDPOINTS: "เข้าใช้งาน staff-level endpoints (live-chat HTTP)",
    # --- NEW-3: Live-chat WebSocket gate ---
    KEY_ACCESS_LIVE_CHAT: "เข้าใช้ Live Chat (WebSocket)",
}


async def ensure_seed_rows(db: AsyncSession) -> int:
    """Self-heal: ensure DEFAULT_POLICY keys exist in permission_settings.

    Called from the lifespan hook on startup so a fresh database (CI,
    a freshly-restored backup, or a developer who wiped their dev DB)
    always has the three default rules even if alembic's seed step did
    not run -- e.g. if a previous migration's COMMIT broke the
    transaction wrapping the seed INSERT, which we observed in CI on
    Postgres 16.

    Idempotent: only inserts keys that are missing. Existing rows are
    left untouched, including any role customisations applied through
    the Settings UI.
    """
    from app.models.permission_setting import PermissionSetting

    try:
        existing = await db.execute(select(PermissionSetting.key))
        existing_keys = {row[0] for row in existing.all()}
    except Exception as exc:  # noqa: BLE001
        logger.warning("Could not check permission_settings rows: %s", exc)
        return 0

    inserted = 0
    for key, default_roles in DEFAULT_POLICY.items():
        if key in existing_keys:
            continue
        db.add(
            PermissionSetting(
                key=key,
                allowed_roles=sorted(r.value for r in default_roles),
                description=_SEED_DESCRIPTIONS.get(key),
            )
        )
        inserted += 1

    if inserted:
        try:
            await db.commit()
            logger.info("Seeded %d missing permission_settings row(s).", inserted)
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to seed permission_settings: %s", exc)
            await db.rollback()
            return 0

    return inserted


def invalidate_cache() -> None:
    """Drop the in-process cache. Call after a PATCH writes new rows.

    The next call to a `can_*` helper that triggers a refresh (or the
    next call to `load_policy`) will repopulate from the DB.
    """
    global _policy_cache, _policy_loaded_at
    _policy_cache = None
    _policy_loaded_at = None


async def refresh_policy_if_stale(db: AsyncSession | None = None) -> None:
    """Re-read the DB-backed matrix when the cached copy is older than the TTL.

    F-002: `_policy_cache` is per-process and only the PATCH worker refreshes
    it, so without this a revocation edited on one gunicorn/Koyeb worker never
    reaches the others. Callers awaiting this on each permission-gated request
    get the in-process timestamp read with no I/O inside the TTL, so the fast
    path is unchanged.

    `db` is optional and exists for tests. In production the refresh opens its
    OWN session: reusing the request session would consume statements from a
    caller that owns it (and would break every test that substitutes `get_db`
    with a scripted fake).

    Fails closed: if the re-read raises, a deny-all cache is written. Clearing
    the cache instead would fall back to DEFAULT_POLICY — the bootstrap
    matrix — which is WIDER than any hardened production matrix, so a DB flap
    would restore revoked rights (F-004). The deny-all written here is also
    stamped, so the retry stays bounded by the TTL rather than by traffic.
    """
    global _policy_cache, _policy_loaded_at

    if _policy_cache is not None and _policy_loaded_at is not None:
        if time.monotonic() - _policy_loaded_at < POLICY_CACHE_TTL_SECONDS:
            return

    try:
        if db is not None:
            await load_policy(db)
        else:
            await asyncio.wait_for(_load_on_own_session(), POLICY_REFRESH_TIMEOUT_SECONDS)
    except Exception as exc:  # noqa: BLE001 -- deny rather than serve stale
        logger.error(
            "Permission policy refresh failed: %s — denying all permission "
            "checks until the next successful refresh; not falling back to "
            "DEFAULT_POLICY",
            exc,
        )
        _policy_cache = {key: frozenset() for key in ALL_PERMISSION_KEYS}
        _policy_loaded_at = time.monotonic()


async def _load_on_own_session() -> None:
    """Open the NullPool session and load the matrix into the cache."""
    session_maker = _policy_session_factory()
    async with session_maker() as session:
        await load_policy(session)


def is_policy_unreadable() -> bool:
    """Whether the last read failed, so that every role is denied for now.

    A policy that was read always lets SUPER_ADMIN into the admin endpoints.
    """
    return _policy_cache is not None and not any(_policy_cache.values())


def _allowed_for(key: str) -> frozenset[UserRole]:
    """Resolve the allowed-roles set for a permission key.

    When the cache is populated it is authoritative — including a populated
    cache where this key is absent, which yields an empty set (deny). The
    DEFAULT_POLICY fallback exists only for the window BEFORE the first load
    (bootstrap), never as a substitute for a failed one: `load_policy` writes a
    deny-all cache on failure so a DB outage cannot widen access (F-004).
    """
    if _policy_cache is not None:
        roles = _policy_cache.get(key, frozenset())
    else:
        roles = DEFAULT_POLICY.get(key, frozenset())
    # Other VIEWER reads use the explicit *_or_viewer gates.
    if key in VIEWER_READ_KEYS:
        return roles
    return roles - {UserRole.VIEWER}


def _check(role: UserRole | str | None, key: str) -> bool:
    if role is None:
        return False
    role_enum = role if isinstance(role, UserRole) else UserRole(role)
    return role_enum in _allowed_for(key)


def can_assign(role: UserRole | str | None) -> bool:
    """Whether `role` can assign a request to another user."""
    return _check(role, KEY_ASSIGN)


def can_self_assign(role: UserRole | str | None) -> bool:
    """Whether `role` can claim/self-assign a PENDING request."""
    return _check(role, KEY_SELF_ASSIGN)


def can_work_on_requests(role: UserRole | str | None) -> bool:
    """Whether `role` can be responsible for a request and work on it.

    Managers work on every request. An AGENT works only on requests assigned to
    them (owner decision 2027-01-02); see `works_only_on_own_requests`.
    """
    if can(role, KEY_ACCESS_MANAGER_ENDPOINTS):
        return True
    return role == UserRole.AGENT and can(role, KEY_ACCESS_STAFF_ENDPOINTS)


def works_only_on_own_requests(role: UserRole | str | None) -> bool:
    """Whether `role` reaches a request only when it is assigned to them.

    Names the role instead of asking `can_work_on_requests`: that answers False
    for everybody while the policy cannot be read, which would lift the limit.
    """
    return role == UserRole.AGENT and not can(role, KEY_ACCESS_MANAGER_ENDPOINTS)


def can_edit_permission_settings(role: UserRole | str | None) -> bool:
    """Whether `role` can read/edit the permission_settings table."""
    return _check(role, KEY_EDIT_SETTINGS)


def can_revert_approval(role: UserRole | str | None) -> bool:
    """Whether `role` can reopen a COMPLETED or REJECTED request."""
    return _check(role, KEY_REVERT)


def can_edit_request_details(role: UserRole | str | None) -> bool:
    """Whether `role` can edit a request's details/contact fields."""
    return _check(role, KEY_EDIT_REQUEST_DETAILS)


def can(role: UserRole | str | None, key: str) -> bool:
    """Public capability check for an arbitrary permission key.

    Thin public wrapper over the internal `_check` so call sites and the
    `require_permission` dependency don't import a private symbol. Unknown
    keys resolve to an empty allowed-set -> False (fail closed).
    """
    return _check(role, key)


# --- Phase 3: module-based capability helpers -----------------------------
# One thin helper per new key, mirroring the request-workflow helpers above.

def can_manage_broadcast(role: UserRole | str | None) -> bool:
    return _check(role, KEY_MANAGE_BROADCAST)


def can_manage_auto_replies(role: UserRole | str | None) -> bool:
    return _check(role, KEY_MANAGE_AUTO_REPLIES)


def can_manage_rich_menus(role: UserRole | str | None) -> bool:
    return _check(role, KEY_MANAGE_RICH_MENUS)


def can_manage_reply_objects(role: UserRole | str | None) -> bool:
    return _check(role, KEY_MANAGE_REPLY_OBJECTS)


def can_export_chat(role: UserRole | str | None) -> bool:
    return _check(role, KEY_EXPORT_CHAT)


def can_manage_users(role: UserRole | str | None) -> bool:
    return _check(role, KEY_MANAGE_USERS)


def can_manage_files(role: UserRole | str | None) -> bool:
    return _check(role, KEY_MANAGE_FILES)


def can_view_reports(role: UserRole | str | None) -> bool:
    return _check(role, KEY_VIEW_REPORTS)


def can_view_audit_log(role: UserRole | str | None) -> bool:
    return _check(role, KEY_VIEW_AUDIT_LOG)


def can_edit_system_settings(role: UserRole | str | None) -> bool:
    return _check(role, KEY_EDIT_SYSTEM_SETTINGS)


def can_image_resize(role: UserRole | str | None) -> bool:
    return _check(role, KEY_IMAGE_RESIZE)


# --- Phase 3: module / level registry -------------------------------------
# The registry is the single source of truth the Settings UI groups by, and
# it powers the per-module level presets (None/View/Edit/Manage). Storage and
# enforcement stay per-key (DEFAULT_POLICY + permission_settings); levels are
# a presentation projection only -- no ordinal column is stored.

Module = Literal["service_requests", "chatbot", "system"]

# Level ordinals: 1=View, 2=Edit, 3=Manage. (0=None means "no key granted".)
LEVEL_VIEW = 1
LEVEL_EDIT = 2
LEVEL_MANAGE = 3


class PermissionMeta(NamedTuple):
    key: str
    module: Module
    level: int  # LEVEL_VIEW | LEVEL_EDIT | LEVEL_MANAGE
    label_th: str


# Ordered Service Requests -> Chatbot -> System so UI rows are deterministic.
PERMISSION_REGISTRY: tuple[PermissionMeta, ...] = (
    # Service Requests (enforcement unchanged; surfaced for completeness).
    PermissionMeta(KEY_EDIT_REQUEST_DETAILS, "service_requests", LEVEL_EDIT, _SEED_DESCRIPTIONS[KEY_EDIT_REQUEST_DETAILS]),
    PermissionMeta(KEY_COMPLETE_REQUEST, "service_requests", LEVEL_EDIT, _SEED_DESCRIPTIONS[KEY_COMPLETE_REQUEST]),
    PermissionMeta(KEY_REJECT_REQUEST, "service_requests", LEVEL_EDIT, _SEED_DESCRIPTIONS[KEY_REJECT_REQUEST]),
    PermissionMeta(KEY_REVERT, "service_requests", LEVEL_EDIT, _SEED_DESCRIPTIONS[KEY_REVERT]),
    PermissionMeta(KEY_ASSIGN, "service_requests", LEVEL_MANAGE, _SEED_DESCRIPTIONS[KEY_ASSIGN]),
    PermissionMeta(KEY_SELF_ASSIGN, "service_requests", LEVEL_MANAGE, _SEED_DESCRIPTIONS[KEY_SELF_ASSIGN]),
    # Chatbot Management.
    PermissionMeta(KEY_EXPORT_CHAT, "chatbot", LEVEL_EDIT, _SEED_DESCRIPTIONS[KEY_EXPORT_CHAT]),
    PermissionMeta(KEY_MANAGE_BROADCAST, "chatbot", LEVEL_MANAGE, _SEED_DESCRIPTIONS[KEY_MANAGE_BROADCAST]),
    PermissionMeta(KEY_MANAGE_AUTO_REPLIES, "chatbot", LEVEL_MANAGE, _SEED_DESCRIPTIONS[KEY_MANAGE_AUTO_REPLIES]),
    PermissionMeta(KEY_MANAGE_RICH_MENUS, "chatbot", LEVEL_MANAGE, _SEED_DESCRIPTIONS[KEY_MANAGE_RICH_MENUS]),
    PermissionMeta(KEY_MANAGE_REPLY_OBJECTS, "chatbot", LEVEL_MANAGE, _SEED_DESCRIPTIONS[KEY_MANAGE_REPLY_OBJECTS]),
    # System & Utilities.
    PermissionMeta(KEY_VIEW_REPORTS, "system", LEVEL_VIEW, _SEED_DESCRIPTIONS[KEY_VIEW_REPORTS]),
    PermissionMeta(KEY_VIEW_AUDIT_LOG, "system", LEVEL_VIEW, _SEED_DESCRIPTIONS[KEY_VIEW_AUDIT_LOG]),
    PermissionMeta(KEY_EDIT_SYSTEM_SETTINGS, "system", LEVEL_EDIT, _SEED_DESCRIPTIONS[KEY_EDIT_SYSTEM_SETTINGS]),
    PermissionMeta(KEY_IMAGE_RESIZE, "system", LEVEL_EDIT, _SEED_DESCRIPTIONS[KEY_IMAGE_RESIZE]),
    # D7: granular admin gates — credentials + business hours.
    PermissionMeta(KEY_MANAGE_CREDENTIALS, "system", LEVEL_MANAGE, _SEED_DESCRIPTIONS[KEY_MANAGE_CREDENTIALS]),
    PermissionMeta(KEY_EDIT_BUSINESS_HOURS, "system", LEVEL_EDIT, _SEED_DESCRIPTIONS[KEY_EDIT_BUSINESS_HOURS]),
    PermissionMeta(KEY_MANAGE_USERS, "system", LEVEL_MANAGE, _SEED_DESCRIPTIONS[KEY_MANAGE_USERS]),
    PermissionMeta(KEY_MANAGE_FILES, "system", LEVEL_MANAGE, _SEED_DESCRIPTIONS[KEY_MANAGE_FILES]),
    PermissionMeta(KEY_EDIT_SETTINGS, "system", LEVEL_MANAGE, _SEED_DESCRIPTIONS[KEY_EDIT_SETTINGS]),
    # P1.2a: Configurable auth gates (deps.py). admin/manager gates are
    # MANAGE-level (escalation-sensitive); staff is VIEW-level (front-line
    # access surface). Grouped under "system" alongside other access keys.
    PermissionMeta(KEY_ACCESS_ADMIN_ENDPOINTS, "system", LEVEL_MANAGE, _SEED_DESCRIPTIONS[KEY_ACCESS_ADMIN_ENDPOINTS]),
    PermissionMeta(KEY_ACCESS_MANAGER_ENDPOINTS, "system", LEVEL_MANAGE, _SEED_DESCRIPTIONS[KEY_ACCESS_MANAGER_ENDPOINTS]),
    PermissionMeta(KEY_ACCESS_STAFF_ENDPOINTS, "system", LEVEL_VIEW, _SEED_DESCRIPTIONS[KEY_ACCESS_STAFF_ENDPOINTS]),
    # NEW-3: Live-chat WebSocket gate. VIEW-level (access gate, not edit);
    # grouped under "system" alongside the other access keys.
    PermissionMeta(KEY_ACCESS_LIVE_CHAT, "system", LEVEL_VIEW, _SEED_DESCRIPTIONS[KEY_ACCESS_LIVE_CHAT]),
    PermissionMeta(KEY_MANAGE_TAXONOMY, "system", LEVEL_MANAGE, _SEED_DESCRIPTIONS[KEY_MANAGE_TAXONOMY]),
)

# Every key (existing + new) must appear in the registry exactly once.
ALL_PERMISSION_KEYS: tuple[str, ...] = tuple(m.key for m in PERMISSION_REGISTRY)


def keys_for_level(module: Module, level: int) -> list[str]:
    """Keys in `module` whose level is <= `level` (the level-preset math).

    Used by the UI to project a chosen module level (None/View/Edit/Manage)
    onto the concrete per-key set. `level=0` -> empty list.
    """
    if level <= 0:
        return []
    return [m.key for m in PERMISSION_REGISTRY if m.module == module and m.level <= level]


def get_effective_capabilities(role: UserRole | str | None) -> dict[str, bool]:
    """Return {key: bool} for every registered key, for the given role.

    Backs GET /admin/settings/permissions/me so the frontend can resolve
    `hasPermission(key)` without enumerating keys client-side.
    """
    return {m.key: _check(role, m.key) for m in PERMISSION_REGISTRY}


def get_permission_summary() -> dict[str, list[str]]:
    """Return current permission map as plain JSON-serialisable dict.

    Used by GET /admin/settings/permissions so the frontend can render
    the policy table. Reads from the cache when populated, defaults
    otherwise.
    """
    return {
        "assign_allowed_roles": sorted(r.value for r in _allowed_for(KEY_ASSIGN)),
        "self_assign_allowed_roles": sorted(r.value for r in _allowed_for(KEY_SELF_ASSIGN)),
        "permission_settings_editor_roles": sorted(r.value for r in _allowed_for(KEY_EDIT_SETTINGS)),
        "revert_approval_allowed_roles": sorted(r.value for r in _allowed_for(KEY_REVERT)),
        "edit_request_details_allowed_roles": sorted(r.value for r in _allowed_for(KEY_EDIT_REQUEST_DETAILS)),
    }
