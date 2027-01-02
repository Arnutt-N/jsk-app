"""An open chat window must stop when the account behind it loses access.

The socket used to check the account only when it connected, so a disabled or
demoted person kept reading and answering until they closed the window.
"""
import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from starlette.testclient import WebSocketTestSession
from starlette.websockets import WebSocketDisconnect

from app.core import permissions
from app.models.user import UserRole
from app.services.ws_session import auth as ws_auth
from tests.staff_accounts import Staff
from tests.test_permission_policy_ttl import _failing_db

SOCKET = "/api/v1/ws/live-chat"
LINE_ID = "U" + "a" * 32


def _open_window(staff: Staff, name: str) -> WebSocketTestSession:
    ticket = staff[name].post("/auth/ws-ticket").json()["ticket"]
    return staff.client.websocket_connect(f"{SOCKET}?ticket={ticket}")


def _drain_welcome(window: WebSocketTestSession) -> None:
    assert window.receive_json()["type"] == "auth_success"
    assert window.receive_json()["type"] == "presence_update"


def _assert_refused_and_closed(window: WebSocketTestSession) -> None:
    # The ping makes a server that still listens answer, so this fails instead of hanging.
    window.send_json({"type": "ping"})
    assert window.receive_json()["type"] == "auth_error"
    with pytest.raises(WebSocketDisconnect) as closed:
        window.receive_json()
    assert closed.value.code == 1008


@pytest.mark.parametrize("change", [{"is_active": False}, {"role": UserRole.VIEWER}])
@pytest.mark.parametrize("message", [
    {"type": "join_room", "payload": {"line_user_id": LINE_ID}},
    {"type": "send_message", "payload": {"text": "ทดสอบ"}},
    {"type": "close_session", "payload": {}},
    {"type": "typing_start", "payload": {"line_user_id": LINE_ID}},
])
def test_an_open_window_is_refused_after_access_is_removed(
    staff: Staff, change: dict, message: dict
) -> None:
    with _open_window(staff, "AGENT") as window:
        _drain_welcome(window)
        staff.change("AGENT", **change)
        try:
            window.send_json(message)
            _assert_refused_and_closed(window)
        finally:
            staff.change("AGENT", is_active=True, role=UserRole.AGENT)


def test_a_silent_window_is_closed_after_access_is_removed(staff: Staff) -> None:
    with (
        patch.object(ws_auth, "WS_ACCESS_RECHECK_SECONDS", 0.05),
        _open_window(staff, "AGENT") as window,
    ):
        _drain_welcome(window)
        staff.change("AGENT", is_active=False)
        try:
            staff.run(asyncio.sleep, 1)
            _assert_refused_and_closed(window)
        finally:
            staff.change("AGENT", is_active=True)


def test_a_window_with_access_keeps_working(staff: Staff) -> None:
    with (
        patch.object(ws_auth, "WS_ACCESS_RECHECK_SECONDS", 0.02),
        _open_window(staff, "AGENT") as window,
    ):
        _drain_welcome(window)
        staff.run(asyncio.sleep, 0.2)
        window.send_json({"type": "ping"})
        assert window.receive_json()["type"] == "pong"


def test_a_message_can_be_sent_again_when_the_check_itself_fails(staff: Staff) -> None:
    with _open_window(staff, "AGENT") as window:
        _drain_welcome(window)
        broken = AsyncMock(side_effect=ConnectionError("database away"))
        with patch.object(ws_auth, "_load_and_authorize_ws_user", new=broken):
            window.send_json({"type": "send_message", "payload": {"text": "ทดสอบ", "temp_id": "t1"}})
            failed = window.receive_json()
        window.send_json({"type": "ping"})
        alive = window.receive_json()

    assert failed["type"] == "message_failed"
    assert failed["payload"]["temp_id"] == "t1"
    assert failed["payload"]["retryable"] is True
    assert alive["type"] == "pong"


@pytest.mark.asyncio
async def test_the_watch_survives_a_database_error() -> None:
    answers = AsyncMock(side_effect=[ConnectionError("database away"), SimpleNamespace(id=7), None])
    socket = SimpleNamespace(close=AsyncMock())

    with (
        patch.object(ws_auth, "WS_ACCESS_RECHECK_SECONDS", 0),
        patch.object(ws_auth, "_load_and_authorize_ws_user", new=answers),
        patch("app.services.ws_session.ws_manager.send_personal", new=AsyncMock()),
    ):
        await asyncio.wait_for(ws_auth.watch_ws_access(socket, 7), 5)

    assert answers.await_count == 3
    socket.close.assert_awaited_once_with(code=1008)


@pytest.mark.asyncio
async def test_a_right_changed_on_another_server_reaches_the_socket() -> None:
    session = AsyncMock()
    session.__aenter__.return_value.execute.return_value = SimpleNamespace(
        scalar_one_or_none=lambda: SimpleNamespace(id=7, role=UserRole.AGENT, is_active=True)
    )

    with (
        patch.object(ws_auth, "AsyncSessionLocal", return_value=session),
        patch.object(ws_auth, "refresh_policy_if_stale", new=AsyncMock()) as refreshed,
    ):
        assert await ws_auth._load_and_authorize_ws_user(7) is not None

    refreshed.assert_awaited_once()


@contextmanager
def _unreadable_policy(staff: Staff) -> Iterator[None]:
    """The server could not read the permission matrix, so it denies everybody."""
    staff.run(permissions.load_policy, _failing_db())
    try:
        yield
    finally:
        permissions.invalidate_cache()


def test_a_message_can_be_sent_again_when_the_policy_cannot_be_read(staff: Staff) -> None:
    with _open_window(staff, "AGENT") as window:
        _drain_welcome(window)
        with _unreadable_policy(staff):
            window.send_json({"type": "send_message", "payload": {"text": "ทดสอบ", "temp_id": "t1"}})
            failed = window.receive_json()
        window.send_json({"type": "ping"})
        alive = window.receive_json()

    assert failed["type"] == "message_failed"
    assert failed["payload"]["retryable"] is True
    assert alive["type"] == "pong"


def test_a_silent_window_stays_open_when_the_policy_cannot_be_read(staff: Staff) -> None:
    with (
        patch.object(ws_auth, "WS_ACCESS_RECHECK_SECONDS", 0.02),
        _open_window(staff, "AGENT") as window,
    ):
        _drain_welcome(window)
        with _unreadable_policy(staff):
            staff.run(asyncio.sleep, 0.3)
        window.send_json({"type": "ping"})
        assert window.receive_json()["type"] == "pong"
