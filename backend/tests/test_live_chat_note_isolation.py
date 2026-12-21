"""Regression guards for T3.3: live-chat note isolation and Next.js agentRules."""
from __future__ import annotations

from pathlib import Path

from app.schemas.ws_events import WSEventType

_REPO_ROOT = Path(__file__).resolve().parents[2]


def test_ws_event_types_do_not_broadcast_internal_notes():
    note_events = [
        member.value
        for member in WSEventType
        if "note" in member.name.lower() or "note" in member.value.lower()
    ]
    assert note_events == []


def test_live_chat_backend_never_broadcasts_admin_note_payloads():
    paths = [
        _REPO_ROOT / "backend" / "app" / "api" / "v1" / "endpoints" / "ws_live_chat.py",
        _REPO_ROOT / "backend" / "app" / "api" / "v1" / "endpoints" / "admin_live_chat.py",
    ]
    service_dir = _REPO_ROOT / "backend" / "app" / "services" / "live_chat_service"
    paths.extend(sorted(service_dir.glob("*.py")))

    for path in paths:
        text = path.read_text(encoding="utf-8")
        assert "admin_note" not in text, f"Unexpected admin_note reference in {path.name}"
        assert "adminNote" not in text, f"Unexpected adminNote reference in {path.name}"


def test_next_config_disables_agent_rules_mutation():
    next_config = (_REPO_ROOT / "frontend" / "next.config.js").read_text(encoding="utf-8")
    assert "agentRules: false" in next_config
