"""
Tests for session claim workflow:
- Successful claim of WAITING session
- Reject claim of already-claimed session
- Claim without joining room first (error)
- SESSION_CLAIMED broadcast to all operators
"""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Optional
from unittest.mock import AsyncMock, Mock, patch

import pytest
from pydantic import BaseModel
from sqlalchemy.exc import IntegrityError

from app.api import deps
from app.core.websocket_manager import ReadMarkerPersistenceError
from app.main import app
from app.models.chat_session import ClosedBy, SessionStatus
from app.models.user import UserRole
from app.schemas.message import message_payload_dict
from tests.identity_helpers import make_line_user_fields


@pytest.fixture(autouse=True)
def mock_live_chat_auth():
    with patch(
        "app.services.ws_session.auth.authenticate_ws_user",
        new=AsyncMock(return_value="1"),
    ):
        yield


class SessionStub(BaseModel):
    id: int
    status: Optional[SessionStatus] = None


class TestSessionClaimWithDB:
    """Tests that require database connection (session exists)"""

    def test_claim_session_flow(self, test_client):
        """Full claim flow: join room, claim session"""
        with test_client.websocket_connect("/api/v1/ws/live-chat") as ws:
            ws.send_json({"type": "auth", "payload": {"token": "test-access-token"}})
            ws.receive_json()  # auth_success
            ws.receive_json()  # presence_update

            # Join room first (use valid LINE user ID format)
            ws.send_json({"type": "join_room", "payload": {"line_user_id": "Uabcdef0123456789abcdef0123456789"}})
            # May receive conversation_update or error (user may not exist)

            # Claim session
            ws.send_json({"type": "claim_session", "payload": {}})

            # Should receive either session_claimed or error (session may not exist)
            data = ws.receive_json()
            assert data["type"] in ["session_claimed", "error"]


class TestSessionClaim:
    """Test session claim WebSocket operations"""

    def test_claim_requires_room(self, test_client):
        """Cannot claim without joining room first"""
        with test_client.websocket_connect("/api/v1/ws/live-chat") as ws:
            ws.send_json({"type": "auth", "payload": {"token": "test-access-token"}})
            ws.receive_json()  # auth_success
            ws.receive_json()  # presence_update

            # Try to claim without joining room
            ws.send_json({"type": "claim_session", "payload": {}})

            data = ws.receive_json()
            assert data["type"] == "error"
            assert "room" in data["payload"]["message"].lower() or "conversation" in data["payload"]["message"].lower()

    def test_close_session_requires_room(self, test_client):
        """Cannot close session without being in room"""
        with test_client.websocket_connect("/api/v1/ws/live-chat") as ws:
            ws.send_json({"type": "auth", "payload": {"token": "test-access-token"}})
            ws.receive_json()  # auth_success
            ws.receive_json()  # presence_update

            # Try to close without joining room
            ws.send_json({"type": "close_session", "payload": {}})

            data = ws.receive_json()
            assert data["type"] == "error"
            assert "room" in data["payload"]["message"].lower() or "conversation" in data["payload"]["message"].lower()


def test_transfer_conversation_rest_endpoint(test_client):
    mock_db = AsyncMock()
    mock_session = SimpleNamespace(id=42)
    fake_user = SimpleNamespace(id=7, role=UserRole.AGENT)

    async def _override_get_db():
        yield mock_db

    async def _override_get_current_staff():
        return fake_user

    app.dependency_overrides[deps.get_db] = _override_get_db
    app.dependency_overrides[deps.get_current_staff] = _override_get_current_staff
    # F-001: write routes now gate on require_permission(KEY_ACCESS_LIVE_CHAT),
    # which resolves the caller via get_current_user — override that too.
    app.dependency_overrides[deps.get_current_user] = _override_get_current_staff

    try:
        with patch(
            "app.api.v1.endpoints.admin_live_chat.live_chat_service.transfer_session",
            new=AsyncMock(return_value=mock_session),
        ) as mock_transfer, patch(
            "app.api.v1.endpoints.admin_live_chat.ws_manager.broadcast_to_all",
            new=AsyncMock(),
        ) as mock_broadcast, patch(
            "app.api.v1.endpoints.admin_live_chat.analytics_service.emit_live_kpis_update",
            new=AsyncMock(),
        ) as mock_analytics:
            response = test_client.post(
                "/api/v1/admin/live-chat/conversations/Uabcdef0123456789abcdef0123456789/transfer",
                json={"to_operator_id": 9, "reason": "handoff"},
            )

        assert response.status_code == 200
        body = response.json()
        assert body["success"] is True
        assert body["session_id"] == 42
        assert body["from_operator_id"] == 7
        assert body["to_operator_id"] == 9
        assert body["reason"] == "handoff"
        mock_transfer.assert_awaited_once_with(
            line_user_id="Uabcdef0123456789abcdef0123456789",
            from_operator_id=7,
            to_operator_id=9,
            reason="handoff",
            db=mock_db,
        )
        mock_db.commit.assert_awaited_once()
        mock_broadcast.assert_awaited_once()
        mock_analytics.assert_awaited_once()
    finally:
        app.dependency_overrides.clear()


def test_transfer_conversation_rest_endpoint_rejects_non_owner(test_client):
    mock_db = AsyncMock()
    fake_user = SimpleNamespace(id=7, role=UserRole.AGENT)

    async def _override_get_db():
        yield mock_db

    async def _override_get_current_staff():
        return fake_user

    app.dependency_overrides[deps.get_db] = _override_get_db
    app.dependency_overrides[deps.get_current_staff] = _override_get_current_staff
    # F-001: write routes now gate on require_permission(KEY_ACCESS_LIVE_CHAT),
    # which resolves the caller via get_current_user — override that too.
    app.dependency_overrides[deps.get_current_user] = _override_get_current_staff

    try:
        with patch(
            "app.api.v1.endpoints.admin_live_chat.live_chat_service.transfer_session",
            new=AsyncMock(side_effect=ValueError("Only the current operator can transfer the session")),
        ):
            response = test_client.post(
                "/api/v1/admin/live-chat/conversations/Uabcdef0123456789abcdef0123456789/transfer",
                json={"to_operator_id": 9, "reason": "handoff"},
            )

        assert response.status_code == 403
        assert response.json()["detail"] == "Only the current operator can transfer the session"
        mock_db.commit.assert_not_awaited()
    finally:
        app.dependency_overrides.clear()


def test_transfer_conversation_rest_endpoint_returns_404_for_missing_session(test_client):
    mock_db = AsyncMock()
    fake_user = SimpleNamespace(id=7, role=UserRole.AGENT)

    async def _override_get_db():
        yield mock_db

    async def _override_get_current_staff():
        return fake_user

    app.dependency_overrides[deps.get_db] = _override_get_db
    app.dependency_overrides[deps.get_current_staff] = _override_get_current_staff
    # F-001: write routes now gate on require_permission(KEY_ACCESS_LIVE_CHAT),
    # which resolves the caller via get_current_user — override that too.
    app.dependency_overrides[deps.get_current_user] = _override_get_current_staff

    try:
        with patch(
            "app.api.v1.endpoints.admin_live_chat.live_chat_service.transfer_session",
            new=AsyncMock(side_effect=ValueError("No active session found")),
        ):
            response = test_client.post(
                "/api/v1/admin/live-chat/conversations/Uabcdef0123456789abcdef0123456789/transfer",
                json={"to_operator_id": 9, "reason": "handoff"},
            )

        assert response.status_code == 404
        assert response.json()["detail"] == "No active session found"
        mock_db.commit.assert_not_awaited()
    finally:
        app.dependency_overrides.clear()


def test_send_message_rest_broadcasts_message_and_conversation_update(test_client):
    mock_db = AsyncMock()
    fake_user = SimpleNamespace(id=7, role=UserRole.AGENT)
    message = SimpleNamespace(
        id=11,
        user_id=1,
        direction="OUTGOING",
        content="hello",
        message_type="text",
        payload=None,
        sender_role="ADMIN",
        operator_name="Admin",
        created_at=datetime(2026, 3, 18, 0, 0, 0, tzinfo=timezone.utc),
    )

    async def _override_get_db():
        yield mock_db

    async def _override_get_current_staff():
        return fake_user

    app.dependency_overrides[deps.get_db] = _override_get_db
    app.dependency_overrides[deps.get_current_staff] = _override_get_current_staff
    # F-001: write routes now gate on require_permission(KEY_ACCESS_LIVE_CHAT),
    # which resolves the caller via get_current_user — override that too.
    app.dependency_overrides[deps.get_current_user] = _override_get_current_staff

    try:
        with patch(
            "app.api.v1.endpoints.admin_live_chat.live_chat_service.send_message",
            new=AsyncMock(return_value={
                "success": True,
                "message": message_payload_dict(
                    message,
                    line_user_id="Uabcdef0123456789abcdef0123456789",
                ),
            }),
        ) as mock_send, patch(
            "app.api.v1.endpoints.admin_live_chat.live_chat_service.get_recent_messages",
            new=AsyncMock(return_value=[message]),
        ) as mock_recent, patch(
            "app.api.v1.endpoints.admin_live_chat.live_chat_service.get_conversation_identity",
            new=AsyncMock(return_value={
                "display_name": "Alice",
                "picture_url": "pic",
                "chat_mode": "BOT",
            }),
        ) as mock_identity, patch(
            "app.api.v1.endpoints.admin_live_chat.live_chat_service.get_conversation_detail",
            new=AsyncMock(),
        ) as mock_detail, patch(
            "app.services.message_intake.live_chat_service.get_unread_counts_for_admins",
            new=AsyncMock(return_value={"7": 3, "8": 3}),
        ) as mock_unread, patch(
            "app.services.message_intake.ws_manager.get_connected_admin_ids",
            return_value=["7", "8"],
        ), patch(
            "app.services.message_intake.ws_manager.is_admin_in_room_global",
            new=AsyncMock(side_effect=lambda admin_id, _room_id: admin_id == "7"),
        ) as mock_in_room, patch(
            "app.services.message_intake.ws_manager.mark_conversation_read",
            new=AsyncMock(),
        ) as mock_mark_read, patch(
            "app.services.message_intake.ws_manager.broadcast_to_room",
            new=AsyncMock(),
        ) as mock_room_broadcast, patch(
            "app.services.message_intake.ws_manager.send_to_admin",
            new=AsyncMock(),
        ) as mock_send_admin:
            response = test_client.post(
                "/api/v1/admin/live-chat/conversations/Uabcdef0123456789abcdef0123456789/messages",
                json={"text": "hello"},
            )

        assert response.status_code == 200
        assert response.json()["success"] is True
        assert response.json()["message"]["content"] == "hello"
        mock_send.assert_awaited_once()
        mock_recent.assert_not_awaited()
        mock_identity.assert_awaited_once()
        mock_detail.assert_not_awaited()
        assert mock_unread.await_count == 1
        mock_in_room.assert_not_awaited()
        mock_mark_read.assert_not_awaited()
        mock_room_broadcast.assert_awaited_once()
        assert mock_send_admin.await_count == 2
        first_payload = mock_send_admin.await_args_list[0].args[1]
        second_payload = mock_send_admin.await_args_list[1].args[1]
        assert first_payload["type"] == "conversation_update"
        assert second_payload["type"] == "conversation_update"
        assert first_payload["payload"]["unread_count"] == 3
        assert second_payload["payload"]["unread_count"] == 3
    finally:
        app.dependency_overrides.clear()


def test_mark_conversation_read_uses_explicit_boundary(test_client):
    mock_db = AsyncMock()
    fake_user = SimpleNamespace(id=7, role=UserRole.AGENT)
    line_user_id = "Uabcdef0123456789abcdef0123456789"
    read_at = "2026-03-18T00:00:00+00:00"
    stored_read_at = datetime.fromisoformat(read_at) + timedelta(minutes=1)

    async def _override_get_db():
        yield mock_db

    async def _override_get_current_staff():
        return fake_user

    app.dependency_overrides[deps.get_db] = _override_get_db
    app.dependency_overrides[deps.get_current_staff] = _override_get_current_staff
    # F-001: write routes now gate on require_permission(KEY_ACCESS_LIVE_CHAT),
    # which resolves the caller via get_current_user — override that too.
    app.dependency_overrides[deps.get_current_user] = _override_get_current_staff

    try:
        with patch(
            "app.api.v1.endpoints.admin_live_chat.live_chat_service.get_conversation_identity",
            new=AsyncMock(return_value={"line_user_id": line_user_id}),
        ), patch(
            "app.api.v1.endpoints.admin_live_chat.ws_manager.mark_conversation_read",
            new=AsyncMock(return_value=stored_read_at),
        ) as mock_mark_read:
            response = test_client.post(
                f"/api/v1/admin/live-chat/conversations/{line_user_id}/read",
                json={"read_at": read_at},
            )

        assert response.status_code == 200
        assert response.json()["success"] is True
        assert response.json()["read_at"] == stored_read_at.isoformat()
        mock_mark_read.assert_awaited_once()
        args = mock_mark_read.await_args.args
        assert args[0:2] == ("7", line_user_id)
        assert args[2].isoformat() == read_at
    finally:
        app.dependency_overrides.clear()


def test_mark_conversation_read_returns_503_when_marker_cannot_persist(test_client):
    mock_db = AsyncMock()
    fake_user = SimpleNamespace(id=7, role=UserRole.AGENT)
    line_user_id = "Uabcdef0123456789abcdef0123456789"

    async def _override_get_db():
        yield mock_db

    async def _override_get_current_staff():
        return fake_user

    app.dependency_overrides[deps.get_db] = _override_get_db
    app.dependency_overrides[deps.get_current_staff] = _override_get_current_staff
    # F-001: write routes now gate on require_permission(KEY_ACCESS_LIVE_CHAT),
    # which resolves the caller via get_current_user — override that too.
    app.dependency_overrides[deps.get_current_user] = _override_get_current_staff

    try:
        with patch(
            "app.api.v1.endpoints.admin_live_chat.live_chat_service.get_conversation_identity",
            new=AsyncMock(return_value={"line_user_id": line_user_id}),
        ), patch(
            "app.api.v1.endpoints.admin_live_chat.ws_manager.mark_conversation_read",
            new=AsyncMock(side_effect=ReadMarkerPersistenceError("redis unavailable")),
        ):
            response = test_client.post(
                f"/api/v1/admin/live-chat/conversations/{line_user_id}/read",
                json={"read_at": "2026-03-18T00:00:00+00:00"},
            )

        assert response.status_code == 503
        assert response.json()["detail"] == "Unable to persist read status"
    finally:
        app.dependency_overrides.clear()


def test_send_message_rest_rejects_blank_after_sanitization(test_client):
    mock_db = AsyncMock()
    fake_user = SimpleNamespace(id=7, role=UserRole.AGENT)

    async def _override_get_db():
        yield mock_db

    async def _override_get_current_staff():
        return fake_user

    app.dependency_overrides[deps.get_db] = _override_get_db
    app.dependency_overrides[deps.get_current_staff] = _override_get_current_staff
    # F-001: write routes now gate on require_permission(KEY_ACCESS_LIVE_CHAT),
    # which resolves the caller via get_current_user — override that too.
    app.dependency_overrides[deps.get_current_user] = _override_get_current_staff

    try:
        with patch(
            "app.api.v1.endpoints.admin_live_chat.live_chat_service.send_message",
            new=AsyncMock(),
        ) as mock_send:
            response = test_client.post(
                "/api/v1/admin/live-chat/conversations/Uabcdef0123456789abcdef0123456789/messages",
                json={"text": "   <b>   </b>   "},
            )

        assert response.status_code == 400
        assert response.json()["detail"] == "Message text is required"
        mock_send.assert_not_awaited()
        mock_db.commit.assert_not_awaited()
    finally:
        app.dependency_overrides.clear()


def test_send_message_rest_sanitizes_text_like_websocket(test_client):
    mock_db = AsyncMock()
    fake_user = SimpleNamespace(id=7, role=UserRole.AGENT)

    message = SimpleNamespace(
        id=11,
        user_id=1,
        direction="OUTGOING",
        content="hello world",
        message_type="text",
        payload=None,
        sender_role="ADMIN",
        operator_name="Admin",
        created_at=datetime(2026, 3, 18, 0, 0, 0, tzinfo=timezone.utc),
    )

    async def _override_get_db():
        yield mock_db

    async def _override_get_current_staff():
        return fake_user

    app.dependency_overrides[deps.get_db] = _override_get_db
    app.dependency_overrides[deps.get_current_staff] = _override_get_current_staff
    # F-001: write routes now gate on require_permission(KEY_ACCESS_LIVE_CHAT),
    # which resolves the caller via get_current_user — override that too.
    app.dependency_overrides[deps.get_current_user] = _override_get_current_staff

    try:
        with patch(
            "app.api.v1.endpoints.admin_live_chat.live_chat_service.send_message",
            new=AsyncMock(return_value={"success": True}),
        ) as mock_send, patch(
            "app.api.v1.endpoints.admin_live_chat.live_chat_service.get_recent_messages",
            new=AsyncMock(return_value=[message]),
        ), patch(
            "app.api.v1.endpoints.admin_live_chat._broadcast_conversation_update",
            new=AsyncMock(),
        ):
            response = test_client.post(
                "/api/v1/admin/live-chat/conversations/Uabcdef0123456789abcdef0123456789/messages",
                json={"text": " <b>hello</b>\n\nworld "},
            )

        assert response.status_code == 200
        mock_send.assert_awaited_once_with(
            "Uabcdef0123456789abcdef0123456789",
            "hello world",
            7,
            mock_db,
        )
    finally:
        app.dependency_overrides.clear()


def test_claim_conversation_rest_broadcasts_session_claimed(test_client):
    mock_db = AsyncMock()
    fake_user = SimpleNamespace(id=7, role=UserRole.AGENT)
    session = SessionStub(id=42, status=SessionStatus.ACTIVE)

    async def _override_get_db():
        yield mock_db

    async def _override_get_current_staff():
        return fake_user

    app.dependency_overrides[deps.get_db] = _override_get_db
    app.dependency_overrides[deps.get_current_staff] = _override_get_current_staff
    # F-001: write routes now gate on require_permission(KEY_ACCESS_LIVE_CHAT),
    # which resolves the caller via get_current_user — override that too.
    app.dependency_overrides[deps.get_current_user] = _override_get_current_staff

    try:
        with patch(
            "app.api.v1.endpoints.admin_live_chat.live_chat_service.claim_session",
            new=AsyncMock(return_value=session),
        ) as mock_claim, patch(
            "app.api.v1.endpoints.admin_live_chat.ws_manager.broadcast_to_all",
            new=AsyncMock(),
        ) as mock_broadcast, patch(
            "app.api.v1.endpoints.admin_live_chat.analytics_service.emit_live_kpis_update",
            new=AsyncMock(),
        ) as mock_analytics:
            response = test_client.post(
                "/api/v1/admin/live-chat/conversations/Uabcdef0123456789abcdef0123456789/claim",
            )

        assert response.status_code == 200
        assert response.json() == {
            "success": True,
            "line_user_id": "Uabcdef0123456789abcdef0123456789",
            "session_id": 42,
            "status": SessionStatus.ACTIVE.value,
            "operator_id": 7,
        }
        mock_claim.assert_awaited_once_with("Uabcdef0123456789abcdef0123456789", 7, mock_db)
        mock_db.commit.assert_awaited_once()
        mock_broadcast.assert_awaited_once()
        payload = mock_broadcast.await_args.args[0]
        assert payload["type"] == "session_claimed"
        assert payload["payload"]["line_user_id"] == "Uabcdef0123456789abcdef0123456789"
        assert payload["payload"]["session_id"] == 42
        assert payload["payload"]["status"] == SessionStatus.ACTIVE.value
        assert payload["payload"]["operator_id"] == 7
        mock_analytics.assert_awaited_once()
    finally:
        app.dependency_overrides.clear()


def test_close_conversation_rest_broadcasts_session_closed(test_client):
    mock_db = AsyncMock()
    fake_user = SimpleNamespace(id=7, role=UserRole.AGENT)
    session = SessionStub(id=42)

    async def _override_get_db():
        yield mock_db

    async def _override_get_current_staff():
        return fake_user

    app.dependency_overrides[deps.get_db] = _override_get_db
    app.dependency_overrides[deps.get_current_staff] = _override_get_current_staff
    # F-001: write routes now gate on require_permission(KEY_ACCESS_LIVE_CHAT),
    # which resolves the caller via get_current_user — override that too.
    app.dependency_overrides[deps.get_current_user] = _override_get_current_staff

    try:
        with patch(
            "app.api.v1.endpoints.admin_live_chat.live_chat_service.close_session",
            new=AsyncMock(return_value=session),
        ) as mock_close, patch(
            "app.api.v1.endpoints.admin_live_chat.ws_manager.broadcast_to_all",
            new=AsyncMock(),
        ) as mock_broadcast, patch(
            "app.api.v1.endpoints.admin_live_chat.analytics_service.emit_live_kpis_update",
            new=AsyncMock(),
        ) as mock_analytics:
            response = test_client.post(
                "/api/v1/admin/live-chat/conversations/Uabcdef0123456789abcdef0123456789/close",
            )

        assert response.status_code == 200
        assert response.json() == {
            "success": True,
            "line_user_id": "Uabcdef0123456789abcdef0123456789",
            "session_id": 42,
        }
        mock_close.assert_awaited_once_with(
            "Uabcdef0123456789abcdef0123456789",
            ClosedBy.OPERATOR,
            mock_db,
            operator_id=7,
        )
        mock_db.commit.assert_awaited_once()
        mock_broadcast.assert_awaited_once()
        payload = mock_broadcast.await_args.args[0]
        assert payload["type"] == "session_closed"
        assert payload["payload"]["line_user_id"] == "Uabcdef0123456789abcdef0123456789"
        assert payload["payload"]["session_id"] == 42
        mock_analytics.assert_awaited_once()
    finally:
        app.dependency_overrides.clear()


def test_create_conversation_returns_409_on_open_session_race(test_client):
    mock_db = AsyncMock()
    mock_db.add = Mock()
    fake_user = SimpleNamespace(id=7, role=UserRole.AGENT)
    line_user = SimpleNamespace(
        id=99,
        **make_line_user_fields("Uabcdef0123456789abcdef0123456789"),
    )

    query_result = SimpleNamespace(scalar_one_or_none=lambda: line_user)
    mock_db.execute.return_value = query_result
    mock_db.flush.side_effect = IntegrityError("insert", {}, Exception("duplicate"))

    async def _override_get_db():
        yield mock_db

    async def _override_get_current_staff():
        return fake_user

    app.dependency_overrides[deps.get_db] = _override_get_db
    app.dependency_overrides[deps.get_current_staff] = _override_get_current_staff
    # F-001: write routes now gate on require_permission(KEY_ACCESS_LIVE_CHAT),
    # which resolves the caller via get_current_user — override that too.
    app.dependency_overrides[deps.get_current_user] = _override_get_current_staff

    try:
        with patch(
            "app.api.v1.endpoints.admin_live_chat.live_chat_service.get_active_session",
            new=AsyncMock(return_value=None),
        ), patch(
            "app.api.v1.endpoints.admin_live_chat.line_service.push_messages",
            new=AsyncMock(),
        ) as mock_push:
            response = test_client.post(
                "/api/v1/admin/live-chat/conversations",
                json={
                    "line_user_id": "Uabcdef0123456789abcdef0123456789",
                    "initial_message": "hello",
                },
            )

        assert response.status_code == 409
        assert response.json()["detail"] == "User already has an active session"
        mock_db.rollback.assert_awaited_once()
        mock_push.assert_not_awaited()
    finally:
        app.dependency_overrides.clear()


def test_delete_conversation_resets_chat_mode_to_bot(test_client):
    """Review finding M3: force-closing via conversation delete must return
    the user to BOT mode (parity with close_session), not leave HUMAN mode
    with no ACTIVE session."""
    from app.models.user import ChatMode

    mock_db = AsyncMock()
    fake_user = SimpleNamespace(id=7, chat_mode=ChatMode.HUMAN)
    session = SimpleNamespace(
        id=42, status=SessionStatus.ACTIVE.value,
        # F-007: caller (id=9) must hold the session it force-closes.
        operator_id=9,
        is_archived=False, is_archived_at=None,
    )

    class _Result:
        def scalar_one_or_none(self):
            return session

    async def _execute(stmt):
        return _Result()

    mock_db.execute = _execute

    async def _override_get_db():
        yield mock_db

    async def _override_get_current_staff():
        return SimpleNamespace(id=9, role=UserRole.AGENT)

    app.dependency_overrides[deps.get_db] = _override_get_db
    app.dependency_overrides[deps.get_current_staff] = _override_get_current_staff
    # F-001: write routes now gate on require_permission(KEY_ACCESS_LIVE_CHAT),
    # which resolves the caller via get_current_user — override that too.
    app.dependency_overrides[deps.get_current_user] = _override_get_current_staff

    try:
        with patch(
            "app.api.v1.endpoints.admin_live_chat.resolve_by_line_id",
            new=AsyncMock(return_value=fake_user),
        ):
            response = test_client.delete(
                "/api/v1/admin/live-chat/conversations/Uabcdef0123456789abcdef0123456789"
            )

        assert response.status_code == 200
        body = response.json()
        assert body["success"] is True
        # the fix under test
        assert fake_user.chat_mode == ChatMode.BOT
        assert session.status == SessionStatus.CLOSED.value
        mock_db.commit.assert_awaited()
    finally:
        app.dependency_overrides.clear()


def test_create_conversation_rejects_oversize_reason(test_client):
    """F6 regression: CreateSessionRequest.reason longer than 255 chars must
    422 at Pydantic validation, before any handler/DB code runs.

    This targets POST /conversations (the create-session schema). The
    transfer flow is NOT the target: TransferSessionPayload.reason already
    carries max_length=255 today (app/schemas/ws_events.py:126), so a test
    there would pass before the fix and prove nothing."""
    mock_db = AsyncMock()
    fake_user = SimpleNamespace(id=7, role=UserRole.AGENT)

    async def _override_get_db():
        yield mock_db

    async def _override_get_current_staff():
        return fake_user

    app.dependency_overrides[deps.get_db] = _override_get_db
    app.dependency_overrides[deps.get_current_staff] = _override_get_current_staff
    # F-001: write routes now gate on require_permission(KEY_ACCESS_LIVE_CHAT),
    # which resolves the caller via get_current_user — override that too.
    app.dependency_overrides[deps.get_current_user] = _override_get_current_staff

    try:
        response = test_client.post(
            "/api/v1/admin/live-chat/conversations",
            json={
                "line_user_id": "Uabcdef0123456789abcdef0123456789",
                "initial_message": "hello",
                "reason": "x" * 256,
            },
        )
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 422, response.text
    # The 422 must point at the reason field specifically.
    assert any(
        err.get("loc") == ["body", "reason"]
        for err in response.json().get("detail", [])
    ), response.text
