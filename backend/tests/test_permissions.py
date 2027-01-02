"""Unit tests for the permission core helpers.

These tests exercise the DEFAULT_POLICY fallback path (no DB needed)
because _policy_cache starts as None in a fresh process.
"""
import pytest

from app.core.permissions import (
    ALL_PERMISSION_KEYS,
    DEFAULT_POLICY,
    KEY_ACCESS_ADMIN_ENDPOINTS,
    KEY_ACCESS_LIVE_CHAT,
    KEY_ACCESS_MANAGER_ENDPOINTS,
    KEY_ACCESS_STAFF_ENDPOINTS,
    KEY_EDIT_REQUEST_DETAILS,
    KEY_EDIT_SYSTEM_SETTINGS,
    KEY_EXPORT_CHAT,
    KEY_IMAGE_RESIZE,
    KEY_MANAGE_AUTO_REPLIES,
    KEY_MANAGE_BROADCAST,
    KEY_MANAGE_FILES,
    KEY_MANAGE_USERS,
    KEY_REVERT,
    KEY_VIEW_AUDIT_LOG,
    KEY_VIEW_REPORTS,
    PERMISSION_REGISTRY,
    can,
    can_edit_request_details,
    can_manage_users,
    can_revert_approval,
    get_effective_capabilities,
    get_permission_summary,
    invalidate_cache,
    keys_for_level,
)
from app.models.user import UserRole


@pytest.mark.parametrize(
    "role,expected",
    [
        (UserRole.SUPER_ADMIN, True),
        (UserRole.ADMIN, True),
        (UserRole.DIRECTOR, True),
        (UserRole.HEAD, True),
        (UserRole.AGENT, False),
        (UserRole.USER, False),
        (None, False),
    ],
)
def test_can_revert_approval(role, expected):
    assert can_revert_approval(role) is expected


def test_can_revert_approval_string_input():
    """String role values are accepted for JSON round-trip safety."""
    assert can_revert_approval("ADMIN") is True
    assert can_revert_approval("AGENT") is False
    with pytest.raises(ValueError):
        can_revert_approval("UNKNOWN_ROLE")


def test_get_permission_summary_includes_revert():
    summary = get_permission_summary()
    assert "revert_approval_allowed_roles" in summary
    assert summary["revert_approval_allowed_roles"] == ["ADMIN", "DIRECTOR", "HEAD", "SUPER_ADMIN"]


def test_default_policy_has_revert_key():
    assert KEY_REVERT in DEFAULT_POLICY
    assert DEFAULT_POLICY[KEY_REVERT] == frozenset(
        {UserRole.SUPER_ADMIN, UserRole.ADMIN, UserRole.DIRECTOR, UserRole.HEAD}
    )


@pytest.mark.parametrize(
    "role,expected",
    [
        (UserRole.SUPER_ADMIN, True),
        (UserRole.ADMIN, True),
        (UserRole.DIRECTOR, False),  # default policy excludes
        (UserRole.HEAD, False),
        (UserRole.AGENT, False),
        (UserRole.USER, False),
        (None, False),
    ],
)
def test_can_edit_request_details(role, expected):
    assert can_edit_request_details(role) is expected


def test_can_edit_request_details_string_input():
    """String role values are accepted for JSON round-trip safety."""
    assert can_edit_request_details("ADMIN") is True
    assert can_edit_request_details("AGENT") is False
    with pytest.raises(ValueError):
        can_edit_request_details("UNKNOWN_ROLE")


def test_get_permission_summary_includes_edit_request_details():
    summary = get_permission_summary()
    assert "edit_request_details_allowed_roles" in summary
    assert summary["edit_request_details_allowed_roles"] == ["ADMIN", "SUPER_ADMIN"]


def test_default_policy_has_edit_request_details_key():
    assert KEY_EDIT_REQUEST_DETAILS in DEFAULT_POLICY
    assert DEFAULT_POLICY[KEY_EDIT_REQUEST_DETAILS] == frozenset(
        {UserRole.SUPER_ADMIN, UserRole.ADMIN}
    )


# ---------------------------------------------------------------------------
# Phase 3 — module-based permission keys.
# Every new key defaults to {SUPER_ADMIN, ADMIN} except view_reports which
# also grants the two manager tiers (DIRECTOR/HEAD) read access.
# ---------------------------------------------------------------------------

# The 10 module keys whose default policy is exactly {SUPER_ADMIN, ADMIN}.
_ADMIN_ONLY_MODULE_KEYS = [
    KEY_MANAGE_BROADCAST,
    KEY_MANAGE_AUTO_REPLIES,
    KEY_EXPORT_CHAT,
    KEY_MANAGE_USERS,
    KEY_MANAGE_FILES,
    KEY_VIEW_AUDIT_LOG,
    KEY_EDIT_SYSTEM_SETTINGS,
    KEY_IMAGE_RESIZE,
]


@pytest.mark.parametrize("key", _ADMIN_ONLY_MODULE_KEYS)
def test_new_module_key_defaults_to_admin_and_super_admin(key):
    assert key in DEFAULT_POLICY
    assert DEFAULT_POLICY[key] == frozenset(
        {UserRole.SUPER_ADMIN, UserRole.ADMIN}
    )


def test_view_reports_includes_director_and_head():
    assert KEY_VIEW_REPORTS in DEFAULT_POLICY
    assert DEFAULT_POLICY[KEY_VIEW_REPORTS] == frozenset(
        {
            UserRole.SUPER_ADMIN,
            UserRole.ADMIN,
            UserRole.DIRECTOR,
            UserRole.HEAD,
            UserRole.VIEWER,
        }
    )


def test_can_manage_users_admin_true_agent_false():
    assert can_manage_users(UserRole.ADMIN) is True
    assert can_manage_users(UserRole.SUPER_ADMIN) is True
    assert can_manage_users(UserRole.AGENT) is False
    assert can_manage_users(UserRole.USER) is False


def test_effective_capabilities_public_user_all_false():
    caps = get_effective_capabilities(UserRole.USER)
    # The public USER role holds no module capabilities at all.
    assert caps  # non-empty registry projection
    assert all(value is False for value in caps.values())


def test_stored_policy_cannot_grant_viewer_write_capabilities():
    """A persisted matrix that adds VIEWER to a write key must not widen it."""
    import app.core.permissions as permissions

    synthetic = {
        key: frozenset({UserRole.SUPER_ADMIN, UserRole.VIEWER})
        for key in ALL_PERMISSION_KEYS
    }
    try:
        permissions._policy_cache = synthetic
        permissions._policy_loaded_at = 1.0
        for key in ALL_PERMISSION_KEYS:
            expected = key == KEY_VIEW_REPORTS
            assert can(UserRole.VIEWER, key) is expected, key
        assert can(UserRole.SUPER_ADMIN, KEY_MANAGE_USERS) is True
    finally:
        invalidate_cache()


def test_registry_parity_with_default_policy():
    """Every registered key must exist in DEFAULT_POLICY and vice versa."""
    assert set(ALL_PERMISSION_KEYS) == set(DEFAULT_POLICY)


def test_keys_for_level_manage_superset_of_view():
    """Higher level presets must include everything lower levels grant."""
    view_keys = keys_for_level("system", 1)
    manage_keys = keys_for_level("system", 3)
    assert set(view_keys).issubset(set(manage_keys))


# ---------------------------------------------------------------------------
# P1.2a -- configurable auth gates (deps.py).
# Three new keys replace the hardcoded role allowlists in
# get_current_admin/manager/staff. DEFAULT_POLICY mirrors the pre-P1.2a
# sets so the PR ships dark (zero behavior change).
# ---------------------------------------------------------------------------


def test_access_admin_endpoints_default_mirrors_hardcoded():
    """DEFAULT_POLICY for access_admin_endpoints = {SUPER_ADMIN, ADMIN}.

    Mirrors the pre-P1.2a hardcoded check in get_current_admin.
    """
    assert DEFAULT_POLICY[KEY_ACCESS_ADMIN_ENDPOINTS] == frozenset(
        {UserRole.SUPER_ADMIN, UserRole.ADMIN}
    )


def test_access_manager_endpoints_default_mirrors_hardcoded():
    """DEFAULT_POLICY for access_manager_endpoints = {SUPER_ADMIN, ADMIN,
    DIRECTOR, HEAD}. Mirrors the pre-P1.2a hardcoded check in
    the manager gate."""
    assert DEFAULT_POLICY[KEY_ACCESS_MANAGER_ENDPOINTS] == frozenset(
        {
            UserRole.SUPER_ADMIN,
            UserRole.ADMIN,
            UserRole.DIRECTOR,
            UserRole.HEAD,
        }
    )


def test_access_staff_endpoints_default_mirrors_hardcoded():
    """DEFAULT_POLICY for access_staff_endpoints = {SUPER_ADMIN, ADMIN,
    AGENT, DIRECTOR, HEAD}. Mirrors the pre-P1.2a hardcoded check in
    get_current_staff."""
    assert DEFAULT_POLICY[KEY_ACCESS_STAFF_ENDPOINTS] == frozenset(
        {
            UserRole.SUPER_ADMIN,
            UserRole.ADMIN,
            UserRole.AGENT,
            UserRole.DIRECTOR,
            UserRole.HEAD,
        }
    )


@pytest.mark.parametrize(
    "key,role,expected",
    [
        # access_admin_endpoints: ADMIN/SUPER_ADMIN only (DIRECTOR/HEAD/AGENT excluded)
        (KEY_ACCESS_ADMIN_ENDPOINTS, UserRole.SUPER_ADMIN, True),
        (KEY_ACCESS_ADMIN_ENDPOINTS, UserRole.ADMIN, True),
        (KEY_ACCESS_ADMIN_ENDPOINTS, UserRole.DIRECTOR, False),
        (KEY_ACCESS_ADMIN_ENDPOINTS, UserRole.HEAD, False),
        (KEY_ACCESS_ADMIN_ENDPOINTS, UserRole.AGENT, False),
        (KEY_ACCESS_ADMIN_ENDPOINTS, UserRole.USER, False),
        # access_manager_endpoints: SUPER_ADMIN/ADMIN/DIRECTOR/HEAD (AGENT excluded)
        (KEY_ACCESS_MANAGER_ENDPOINTS, UserRole.SUPER_ADMIN, True),
        (KEY_ACCESS_MANAGER_ENDPOINTS, UserRole.ADMIN, True),
        (KEY_ACCESS_MANAGER_ENDPOINTS, UserRole.DIRECTOR, True),
        (KEY_ACCESS_MANAGER_ENDPOINTS, UserRole.HEAD, True),
        (KEY_ACCESS_MANAGER_ENDPOINTS, UserRole.AGENT, False),
        (KEY_ACCESS_MANAGER_ENDPOINTS, UserRole.USER, False),
        # access_staff_endpoints: all internal roles (USER excluded)
        (KEY_ACCESS_STAFF_ENDPOINTS, UserRole.SUPER_ADMIN, True),
        (KEY_ACCESS_STAFF_ENDPOINTS, UserRole.ADMIN, True),
        (KEY_ACCESS_STAFF_ENDPOINTS, UserRole.DIRECTOR, True),
        (KEY_ACCESS_STAFF_ENDPOINTS, UserRole.HEAD, True),
        (KEY_ACCESS_STAFF_ENDPOINTS, UserRole.AGENT, True),
        (KEY_ACCESS_STAFF_ENDPOINTS, UserRole.USER, False),
    ],
)
def test_access_gates_can_helper_default_policy(key, role, expected):
    """can() reads DEFAULT_POLICY (no DB row) -> mirrors today's behavior."""
    assert can(role, key) is expected


def test_registry_includes_three_access_gate_keys():
    """PERMISSION_REGISTRY must list the 3 new keys with module=system."""
    registry_keys = {m.key for m in PERMISSION_REGISTRY}
    assert KEY_ACCESS_ADMIN_ENDPOINTS in registry_keys
    assert KEY_ACCESS_MANAGER_ENDPOINTS in registry_keys
    assert KEY_ACCESS_STAFF_ENDPOINTS in registry_keys


def test_registry_access_gate_metadata_module_and_level():
    """The 3 new keys land in the 'system' module.

    Levels: access_admin/manager = LEVEL_MANAGE (escalation-sensitive);
    access_staff = LEVEL_VIEW (front-line access surface)."""
    meta_by_key = {m.key: m for m in PERMISSION_REGISTRY}

    admin_meta = meta_by_key[KEY_ACCESS_ADMIN_ENDPOINTS]
    assert admin_meta.module == "system"
    assert admin_meta.level == 3  # LEVEL_MANAGE

    manager_meta = meta_by_key[KEY_ACCESS_MANAGER_ENDPOINTS]
    assert manager_meta.module == "system"
    assert manager_meta.level == 3  # LEVEL_MANAGE

    staff_meta = meta_by_key[KEY_ACCESS_STAFF_ENDPOINTS]
    assert staff_meta.module == "system"
    assert staff_meta.level == 1  # LEVEL_VIEW


def test_all_permission_keys_count_is_25():
    """P1.2a brought the registry from 16 to 19; NEW-3 adds access_live_chat -> 20; D7 adds manage_credentials, edit_business_hours -> 22; shared taxonomy adds manage_taxonomy -> 23; closing and rejecting add complete_request, reject_request -> 25."""
    assert len(ALL_PERMISSION_KEYS) == 25


def test_registry_taxonomy_key_metadata_module_and_level():
    """manage_taxonomy lands in the 'system' module at LEVEL_MANAGE,
    defaulting to SUPER_ADMIN + ADMIN only (D7 precedent)."""
    from app.core.permissions import KEY_MANAGE_TAXONOMY

    meta_by_key = {m.key: m for m in PERMISSION_REGISTRY}
    meta = meta_by_key[KEY_MANAGE_TAXONOMY]
    assert meta.module == "system"
    assert meta.level == 3  # LEVEL_MANAGE
    assert can(UserRole.SUPER_ADMIN, KEY_MANAGE_TAXONOMY) is True
    assert can(UserRole.ADMIN, KEY_MANAGE_TAXONOMY) is True
    assert can(UserRole.DIRECTOR, KEY_MANAGE_TAXONOMY) is False
    assert can(UserRole.AGENT, KEY_MANAGE_TAXONOMY) is False


# ---------------------------------------------------------------------------
# NEW-3 -- configurable live-chat WebSocket gate.
# Replaces the hardcoded {ADMIN, SUPER_ADMIN, AGENT} set in
# ws_live_chat.py:53 (WS auth) + sessions.py:236 (transfer target).
# DEFAULT_POLICY preserves today's set (ships dark); SUPER_ADMIN opts
# DIRECTOR/HEAD in via the permission matrix.
# ---------------------------------------------------------------------------


def test_access_live_chat_default_mirrors_hardcoded():
    """DEFAULT_POLICY for access_live_chat = {SUPER_ADMIN, ADMIN, AGENT}.

    Mirrors the pre-NEW-3 hardcoded set in ws_live_chat.py:53 and
    sessions.py:236 (transfer target).
    """
    assert DEFAULT_POLICY[KEY_ACCESS_LIVE_CHAT] == frozenset(
        {UserRole.SUPER_ADMIN, UserRole.ADMIN, UserRole.AGENT}
    )


@pytest.mark.parametrize(
    "role,expected",
    [
        (UserRole.SUPER_ADMIN, True),
        (UserRole.ADMIN, True),
        (UserRole.AGENT, True),
        (UserRole.DIRECTOR, False),  # default excludes (NEW-3 ships dark)
        (UserRole.HEAD, False),      # default excludes
        (UserRole.USER, False),
        (None, False),
    ],
)
def test_access_live_chat_can_helper_default_policy(role, expected):
    """can() reads DEFAULT_POLICY (no DB row) -> mirrors today's behavior."""
    assert can(role, KEY_ACCESS_LIVE_CHAT) is expected


def test_registry_includes_access_live_chat_key():
    """PERMISSION_REGISTRY must list access_live_chat with module=system."""
    registry_keys = {m.key for m in PERMISSION_REGISTRY}
    assert KEY_ACCESS_LIVE_CHAT in registry_keys


def test_registry_access_live_chat_metadata_module_and_level():
    """access_live_chat lands in the 'system' module at LEVEL_VIEW.

    Level=VIEW because it is an access gate (not an edit/manage action);
    grouped under 'system' alongside the other access keys.
    """
    meta_by_key = {m.key: m for m in PERMISSION_REGISTRY}
    live_chat_meta = meta_by_key[KEY_ACCESS_LIVE_CHAT]
    assert live_chat_meta.module == "system"
    assert live_chat_meta.level == 1  # LEVEL_VIEW
