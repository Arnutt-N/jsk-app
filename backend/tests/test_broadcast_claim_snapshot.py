"""F11: a send must not use a payload version different from the one it claimed."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from linebot.v3.messaging import TextMessage

from app.models.broadcast import BroadcastStatus, BroadcastType
from app.services.broadcast_service import BroadcastClaimConflict, BroadcastService


def _broadcast(version):
    return SimpleNamespace(
        id=1,
        title="Test",
        message_type=BroadcastType.TEXT,
        content={"text": "original"},
        target_audience="all",
        target_filter={},
        status=BroadcastStatus.DRAFT,
        payload_version=version,
        send_lease_owner=None,
        total_recipients=0,
        success_count=0,
        failure_count=0,
        sent_at=None,
        scheduled_at=None,
    )


@pytest.mark.asyncio
async def test_claim_guard_pins_payload_version():
    svc = BroadcastService()
    db = AsyncMock()
    statements = []

    async def _execute(stmt):
        statements.append(str(stmt.compile(compile_kwargs={"literal_binds": True})))
        return SimpleNamespace(rowcount=1)

    db.execute.side_effect = _execute
    stale = _broadcast(1)
    current = _broadcast(1)
    current.status = BroadcastStatus.SENDING
    current.send_lease_owner = "1"

    with (
        patch.object(svc, "_build_messages", new=AsyncMock(return_value=["msg"])),
        patch.object(svc, "get_broadcast", new=AsyncMock(return_value=current)),
        patch.object(svc, "_send_chunk", new=AsyncMock(return_value="accepted")),
        patch.object(svc, "_finalize", new=AsyncMock()),
    ):
        await svc.send_broadcast(db, stale)

    claim_sql = next(sql for sql in statements if "UPDATE broadcasts SET status" in sql)
    assert "payload_version = 1" in claim_sql


@pytest.mark.asyncio
async def test_refresh_detects_identity_map_staleness():
    svc = BroadcastService()
    db = AsyncMock()
    db.execute.return_value.rowcount = 1
    stale = _broadcast(1)

    def _mutate_to_current(obj):
        obj.payload_version = 2
        obj.status = BroadcastStatus.SENDING
        obj.send_lease_owner = "1"

    db.refresh = AsyncMock(side_effect=_mutate_to_current)

    with (
        patch.object(svc, "_build_messages", new=AsyncMock(return_value=["msg"])),
        patch.object(svc, "get_broadcast", new=AsyncMock(return_value=stale)),
        patch.object(svc, "_send_chunk", new=AsyncMock(return_value="accepted")) as send,
    ):
        with pytest.raises(BroadcastClaimConflict, match="send lease lost"):
            await svc.send_broadcast(db, stale)

    db.refresh.assert_awaited_once()
    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_empty_payload_does_not_mark_a_newer_row_invalid():
    svc = BroadcastService()
    db = AsyncMock()
    db.execute.return_value.rowcount = 0
    stale = _broadcast(1)

    with patch.object(svc, "_build_messages", new=AsyncMock(return_value=[])):
        with pytest.raises(BroadcastClaimConflict, match="payload changed"):
            await svc.send_broadcast(db, stale)

    assert stale.status == BroadcastStatus.DRAFT


@pytest.mark.asyncio
async def test_send_rejects_version_changed_between_read_and_claim():
    svc = BroadcastService()
    db = AsyncMock()
    db.execute.return_value.rowcount = 1
    stale = _broadcast(1)
    current = _broadcast(2)
    current.status = BroadcastStatus.SENDING
    current.send_lease_owner = "1"

    with (
        patch.object(svc, "_build_messages", new=AsyncMock(return_value=["msg"])),
        patch.object(svc, "get_broadcast", new=AsyncMock(return_value=current)),
        patch.object(svc, "_send_chunk", new=AsyncMock(return_value="accepted")) as send,
    ):
        with pytest.raises(BroadcastClaimConflict, match="send lease lost"):
            await svc.send_broadcast(db, stale)

    send.assert_not_awaited()


@pytest.mark.asyncio
async def test_payload_is_built_once_before_the_claim_and_reused():
    """The sent payload is the pre-claim snapshot, not a second build (F17)."""
    svc = BroadcastService()
    db = AsyncMock()
    db.execute.return_value.rowcount = 1
    stale = _broadcast(1)
    current = _broadcast(1)
    current.status = BroadcastStatus.SENDING
    current.send_lease_owner = "1"
    built = ["snapshot-message"]

    with (
        patch.object(svc, "_build_messages", new=AsyncMock(return_value=built)) as build,
        patch.object(svc, "get_broadcast", new=AsyncMock(return_value=current)),
        patch.object(svc, "_send_chunk", new=AsyncMock(return_value="accepted")) as send,
        patch.object(svc, "_finalize", new=AsyncMock()),
    ):
        await svc.send_broadcast(db, stale)

    assert build.await_count == 1
    assert send.await_args.args[2] is built


def _snapshot_broadcast(version, snapshot):
    bc = _broadcast(version)
    bc.scheduled_content_snapshot = snapshot
    return bc


@pytest.mark.asyncio
async def test_schedule_stores_a_content_snapshot():
    svc = BroadcastService()
    db = AsyncMock()
    captured = {}

    async def _execute(stmt):
        compiled = stmt.compile()
        captured["sql"] = str(compiled)
        captured["params"] = list(compiled.params.values())
        return SimpleNamespace(rowcount=1)

    db.execute.side_effect = _execute
    db.refresh = AsyncMock()

    with patch.object(svc, "_build_messages", new=AsyncMock(return_value=[TextMessage(text="msg")])) as build:
        await svc.schedule_broadcast(
            db, _broadcast(1), scheduled_at=__import__("datetime").datetime(
                2030, 1, 1, tzinfo=__import__("datetime").timezone.utc
            )
        )

    build.assert_awaited_once()
    assert "scheduled_content_snapshot" in captured["sql"]
    assert [{"type": "text", "text": "msg"}] in captured["params"]


@pytest.mark.asyncio
async def test_scheduled_send_replays_the_snapshot_not_a_rebuild():
    svc = BroadcastService()
    db = AsyncMock()
    db.execute.return_value.rowcount = 1
    scheduled = _snapshot_broadcast(1, [{"type": "text", "text": "approved"}])
    current = _snapshot_broadcast(1, [{"type": "text", "text": "approved"}])
    current.status = BroadcastStatus.SENDING
    current.send_lease_owner = "1"

    with (
        patch.object(svc, "_build_messages", new=AsyncMock(return_value=["rebuilt"])) as build,
        patch.object(svc, "get_broadcast", new=AsyncMock(return_value=current)),
        patch.object(svc, "_send_chunk", new=AsyncMock(return_value="accepted")) as send,
        patch.object(svc, "_finalize", new=AsyncMock()),
    ):
        await svc.send_broadcast(db, scheduled)

    build.assert_not_awaited()
    sent = send.await_args.args[2]
    assert len(sent) == 1
    assert sent[0].text == "approved"


@pytest.mark.asyncio
async def test_draft_send_without_a_snapshot_still_builds():
    svc = BroadcastService()
    db = AsyncMock()
    db.execute.return_value.rowcount = 1
    draft = _broadcast(1)
    draft.scheduled_content_snapshot = None
    current = _broadcast(1)
    current.status = BroadcastStatus.SENDING
    current.send_lease_owner = "1"

    with (
        patch.object(svc, "_build_messages", new=AsyncMock(return_value=["built"])) as build,
        patch.object(svc, "get_broadcast", new=AsyncMock(return_value=current)),
        patch.object(svc, "_send_chunk", new=AsyncMock(return_value="accepted")),
        patch.object(svc, "_finalize", new=AsyncMock()),
    ):
        await svc.send_broadcast(db, draft)

    build.assert_awaited_once()


@pytest.mark.asyncio
async def test_cancel_clears_the_snapshot():
    svc = BroadcastService()
    db = AsyncMock()
    db.execute.return_value.rowcount = 1
    bc = _snapshot_broadcast(1, [{"type": "text", "text": "x"}])

    await svc.cancel_broadcast(db, bc)

    assert bc.scheduled_content_snapshot is None
