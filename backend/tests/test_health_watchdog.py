"""Tests for the health watchdog background task (app/tasks/health_watchdog.py).

The watchdog's alert decisions are a state machine over component health:
alert on healthy->down transition, stay silent inside the cooldown window,
re-alert after cooldown, and send a recovery notice on down->healthy.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.services.staff_line_oa_service import LineTarget
from app.tasks import health_watchdog as hw
from app.tasks.health_watchdog import HealthWatchdog

BASE = 1_000_000.0  # arbitrary reference timestamp
SAVED_LINE = LineTarget("saved-token", "saved-group", "saved")


class _Session:
    """Session that never touches a database; `is_up` decides whether it answers."""

    is_up = True

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def execute(self, *_a, **_k):
        if not _Session.is_up:
            raise RuntimeError("db down")


@pytest.fixture(autouse=True)
def channels(monkeypatch):
    """No test here may reach a real database or a real operator chat.

    A connection opened on a test's event loop would also stay in the shared
    app pool and break an unrelated test that runs on another loop.
    """
    monkeypatch.setattr(hw, "AsyncSessionLocal", _Session)
    fakes = SimpleNamespace(
        line=SimpleNamespace(
            load_config=AsyncMock(return_value=None),
            env_target=lambda: None,
            send_alert=AsyncMock(return_value=True),
        ),
        telegram=SimpleNamespace(
            load_credentials=AsyncMock(),
            send_alert_message=AsyncMock(return_value=True),
        ),
    )
    monkeypatch.setattr(hw, "staff_line_oa_service", fakes.line)
    monkeypatch.setattr(hw, "telegram_service", fakes.telegram)
    return fakes


@pytest.fixture
def telegram_switch(monkeypatch):
    """Redis is down here, so claim_once answers None and every alert is sent."""
    from app.core.config import settings
    from app.core.redis_client import redis_client

    monkeypatch.setattr(redis_client, "_redis", None)
    return lambda on: monkeypatch.setattr(settings, "HEALTH_ALERT_TELEGRAM_ENABLED", on)


def make_watchdog(cooldown: int = 900) -> HealthWatchdog:
    return HealthWatchdog(alert_cooldown_seconds=cooldown)


def test_first_failure_emits_breach_alert():
    wd = make_watchdog()
    alerts = wd.evaluate({"database": False, "redis": True}, now=BASE)
    assert len(alerts) == 1
    assert "database" in alerts[0]
    assert "DOWN" in alerts[0]


def test_still_down_within_cooldown_is_silent():
    wd = make_watchdog(cooldown=900)
    wd.evaluate({"database": False, "redis": True}, now=BASE)
    alerts = wd.evaluate({"database": False, "redis": True}, now=BASE + 60)
    assert alerts == []


def test_still_down_after_cooldown_realerts():
    wd = make_watchdog(cooldown=900)
    wd.evaluate({"database": False, "redis": True}, now=BASE)
    alerts = wd.evaluate({"database": False, "redis": True}, now=BASE + 901)
    assert len(alerts) == 1
    assert "database" in alerts[0]


def test_recovery_emits_recovery_alert():
    wd = make_watchdog()
    wd.evaluate({"database": False, "redis": True}, now=BASE)
    alerts = wd.evaluate({"database": True, "redis": True}, now=BASE + 60)
    assert len(alerts) == 1
    assert "database" in alerts[0]
    assert "RECOVERED" in alerts[0]


def test_healthy_steady_state_is_silent():
    wd = make_watchdog()
    assert wd.evaluate({"database": True, "redis": True}, now=BASE) == []
    assert wd.evaluate({"database": True, "redis": True}, now=BASE + 60) == []


def test_multiple_components_alert_independently():
    wd = make_watchdog()
    alerts = wd.evaluate({"database": False, "redis": False}, now=BASE)
    assert len(alerts) == 2

    # redis recovers while database stays down (inside cooldown)
    alerts = wd.evaluate({"database": False, "redis": True}, now=BASE + 60)
    assert len(alerts) == 1
    assert "redis" in alerts[0]
    assert "RECOVERED" in alerts[0]


class _FakeRedis:
    """Minimal shared fake for SET NX EX (the claim_once primitive)."""

    def __init__(self):
        self.kv: dict[str, str] = {}

    async def set(self, key, value, ex=None, nx=False):
        if nx and key in self.kv:
            return None
        self.kv[key] = value
        return True


def _watchdog_seeing_database_down() -> HealthWatchdog:
    wd = make_watchdog()
    wd.check_components = AsyncMock(return_value={"database": False, "redis": True})
    return wd


@pytest.mark.asyncio
async def test_run_once_sends_alerts_via_telegram(channels, telegram_switch):
    """Redis down must not swallow the alert (claim_once -> None -> send)."""
    telegram_switch(True)

    await _watchdog_seeing_database_down().run_once()

    channels.telegram.send_alert_message.assert_awaited_once()
    assert "database" in channels.telegram.send_alert_message.await_args.kwargs["text"]


@pytest.mark.asyncio
async def test_run_once_skips_telegram_when_disabled(channels, telegram_switch):
    telegram_switch(False)

    await _watchdog_seeing_database_down().run_once()

    channels.telegram.send_alert_message.assert_not_awaited()


@pytest.mark.asyncio
async def test_two_workers_send_alert_only_once(monkeypatch, channels, telegram_switch):
    """Simulate two worker processes sharing one Redis: the same DOWN
    transition must reach the operator chat exactly once, not per worker."""
    from app.core.redis_client import redis_client

    telegram_switch(True)
    monkeypatch.setattr(redis_client, "_redis", _FakeRedis())

    # Two independent watchdogs (their own per-process state machines).
    for _ in range(2):
        await _watchdog_seeing_database_down().run_once()

    channels.telegram.send_alert_message.assert_awaited_once()


class _StubRedis:
    """Connected flag stays true while the ping answer decides health."""

    def __init__(self, ok: bool):
        self._ok = ok
        self.is_connected = True

    async def ping(self, timeout=2.0):
        return self._ok


@pytest.mark.asyncio
async def test_check_components_pings_redis_instead_of_trusting_the_flag(monkeypatch):
    monkeypatch.setattr(hw, "redis_client", _StubRedis(ok=False))

    wd = make_watchdog()
    components = await wd.check_components()

    assert components["redis"] is False


@pytest.mark.asyncio
async def test_check_components_uses_the_pool_the_app_serves_from(monkeypatch):
    """An exhausted app pool is an outage for citizens even when a fresh connection works."""
    monkeypatch.setattr(hw, "redis_client", _StubRedis(ok=True))
    monkeypatch.setattr(_Session, "is_up", False)

    assert await make_watchdog().check_components() == {"database": False, "redis": True}


async def _cycle(wd: HealthWatchdog, monkeypatch, *, database: bool) -> None:
    monkeypatch.setattr(_Session, "is_up", database)
    wd.check_components = AsyncMock(return_value={"database": database, "redis": True})
    await wd.run_once()


@pytest.mark.asyncio
async def test_database_outage_reaches_the_line_channel_saved_in_the_database(monkeypatch, channels, telegram_switch):
    telegram_switch(False)
    # The real service answers "not configured" when it cannot read the row.
    channels.line.load_config.side_effect = lambda db: SAVED_LINE if _Session.is_up else None
    wd = make_watchdog()

    await _cycle(wd, monkeypatch, database=True)
    channels.line.send_alert.assert_not_awaited()
    await _cycle(wd, monkeypatch, database=False)

    channels.line.send_alert.assert_awaited_once()
    assert channels.line.send_alert.await_args.kwargs["config"] == SAVED_LINE
    assert "database DOWN" in channels.line.send_alert.await_args.kwargs["text"]


@pytest.mark.asyncio
async def test_connection_lost_while_loading_keeps_the_last_line_channel(monkeypatch, channels, telegram_switch):
    telegram_switch(False)
    channels.line.load_config.return_value = SAVED_LINE
    wd = make_watchdog()
    await _cycle(wd, monkeypatch, database=True)

    # The probe passed, then the database went away under load_config.
    channels.line.load_config.return_value = None
    monkeypatch.setattr(_Session, "is_up", False)
    wd.check_components = AsyncMock(return_value={"database": True, "redis": True})
    await wd.run_once()
    await _cycle(wd, monkeypatch, database=False)

    assert channels.line.send_alert.await_args.kwargs["config"] == SAVED_LINE


@pytest.mark.asyncio
async def test_removed_line_channel_is_forgotten(monkeypatch, channels, telegram_switch):
    telegram_switch(False)
    channels.line.load_config.return_value = SAVED_LINE
    wd = make_watchdog()
    await _cycle(wd, monkeypatch, database=True)
    channels.line.load_config.return_value = None
    await _cycle(wd, monkeypatch, database=True)
    await _cycle(wd, monkeypatch, database=False)

    channels.line.send_alert.assert_not_awaited()


@pytest.mark.asyncio
async def test_database_outage_before_the_first_healthy_cycle_uses_the_env_channel(
    monkeypatch, channels, telegram_switch
):
    telegram_switch(False)
    env_line = LineTarget("env-token", "env-group", "env")
    channels.line.env_target = lambda: env_line

    await _cycle(make_watchdog(), monkeypatch, database=False)

    assert channels.line.send_alert.await_args.kwargs["config"] == env_line


@pytest.mark.asyncio
async def test_database_outage_alert_does_not_wait_for_the_database(monkeypatch, channels, telegram_switch):
    telegram_switch(True)
    wd = make_watchdog()
    await _cycle(wd, monkeypatch, database=True)
    channels.telegram.load_credentials.assert_awaited_once()

    await _cycle(wd, monkeypatch, database=False)

    channels.telegram.load_credentials.assert_awaited_once()
    channels.telegram.send_alert_message.assert_awaited_once()
    assert channels.telegram.send_alert_message.await_args.kwargs["db"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("broken", ["telegram", "line"])
async def test_one_failing_channel_does_not_silence_the_other(monkeypatch, channels, telegram_switch, broken):
    telegram_switch(True)
    channels.line.load_config.return_value = SAVED_LINE
    sends = {"telegram": channels.telegram.send_alert_message, "line": channels.line.send_alert}
    sends[broken].side_effect = RuntimeError("provider down")
    wd = make_watchdog()
    await _cycle(wd, monkeypatch, database=True)

    await _cycle(wd, monkeypatch, database=False)

    for send in sends.values():
        send.assert_awaited_once()


@pytest.mark.asyncio
async def test_no_line_channel_means_no_line_alert(monkeypatch, channels, telegram_switch):
    telegram_switch(False)
    wd = make_watchdog()
    await _cycle(wd, monkeypatch, database=True)
    await _cycle(wd, monkeypatch, database=False)

    channels.line.send_alert.assert_not_awaited()
