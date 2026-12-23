"""Staff alert channels: which ones each alert uses, and how LINE and Discord connect."""

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_admin, require_permission
from app.api.v1.endpoints.admin_integrations import (
    TestResult,
    _finish_integration_test,
    _mask,
    _upsert_credential,
)
from app.core.audit import create_audit_log
from app.core.permissions import KEY_EDIT_SYSTEM_SETTINGS
from app.db.session import get_db
from app.models.credential import Provider
from app.models.user import User
from app.services import staff_alerts
from app.services.delivery_outcome import DeliveryOutcome, as_outcome
from app.services.discord_notify_service import discord_notify_service, is_discord_webhook_url
from app.services.staff_line_oa_service import staff_line_oa_service
from app.services.telegram_service import telegram_service

router = APIRouter()

_TEST_TEXT = "[TEST] JSK staff alert test"


class ChannelToggles(BaseModel):
    line: bool
    telegram: bool
    discord: bool


class AlertOut(BaseModel):
    type: str
    channels: ChannelToggles


class ChannelStatus(BaseModel):
    connected: bool = False
    source: str | None = None
    token_masked: str = ""
    target_masked: str = ""
    webhook_masked: str = ""


class StaffAlertsOut(BaseModel):
    alerts: list[AlertOut]
    channels: dict[str, ChannelStatus]


class StaffLineIn(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    # No inner whitespace: the token goes into an HTTP header. No "*": neither value can contain
    # one, so this refuses a masked value from GET that would overwrite the real one.
    channel_access_token: str = Field(..., min_length=1, max_length=500, pattern=r"^[!-)+-~]+$")
    target_id: str = Field(..., min_length=1, max_length=64, pattern=r"^[!-)+-~]+$")


class DiscordIn(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    webhook_url: str = Field(..., min_length=1, max_length=500)


async def _channel_statuses(db: AsyncSession) -> dict[str, ChannelStatus]:
    line = await staff_line_oa_service.load_config(db)
    discord = await discord_notify_service.load_config(db)
    await telegram_service.load_credentials(db)
    return {
        "line": ChannelStatus(
            connected=True,
            source=line.source,
            token_masked=_mask(line.token),
            target_masked=_mask(line.target_id),
        ) if line else ChannelStatus(),
        "discord": ChannelStatus(
            connected=True, source=discord.source, webhook_masked=_mask(discord.url)
        ) if discord else ChannelStatus(),
        "telegram": ChannelStatus(connected=bool(telegram_service.bot_token and telegram_service.chat_id)),
    }


@router.get("/staff-alerts", response_model=StaffAlertsOut)
async def get_staff_alerts(
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(get_current_admin),
) -> StaffAlertsOut:
    alerts = []
    for alert_type in staff_alerts.ALERT_TYPES:
        enabled = await staff_alerts.enabled_channels(db, alert_type)
        toggles = ChannelToggles(**{channel: channel in enabled for channel in staff_alerts.CHANNELS})
        alerts.append(AlertOut(type=alert_type, channels=toggles))
    return StaffAlertsOut(alerts=alerts, channels=await _channel_statuses(db))


@router.put("/staff-alerts/{alert_type}", response_model=AlertOut)
async def save_staff_alert(
    alert_type: str,
    body: ChannelToggles,
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(require_permission(KEY_EDIT_SYSTEM_SETTINGS)),
) -> AlertOut:
    if alert_type not in staff_alerts.ALERT_TYPES:
        raise HTTPException(status_code=404, detail="Unknown alert type")
    chosen = [channel for channel, on in body.model_dump().items() if on]
    await create_audit_log(
        db=db,
        admin_id=current_admin.id,
        action="update_staff_alert_channels",
        resource_type="integration",
        resource_id=alert_type,
        details={"channels": chosen},
    )
    await staff_alerts.save_channels(db, alert_type, chosen)
    return AlertOut(type=alert_type, channels=body)


@router.put("/staff-line", response_model=ChannelStatus)
async def save_staff_line(
    body: StaffLineIn,
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(require_permission(KEY_EDIT_SYSTEM_SETTINGS)),
) -> ChannelStatus:
    await _upsert_credential(
        provider=Provider.STAFF_LINE_OA,
        name="Staff LINE OA",
        creds_dict=body.model_dump(),
        metadata=None,
        db=db,
        admin_id=current_admin.id,
        action="update_staff_line_config",
        audit_details={"fields": ["channel_access_token", "target_id"]},
    )
    return ChannelStatus(
        connected=True,
        source="saved",
        token_masked=_mask(body.channel_access_token),
        target_masked=_mask(body.target_id),
    )


@router.put("/discord", response_model=ChannelStatus)
async def save_discord(
    body: DiscordIn,
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(require_permission(KEY_EDIT_SYSTEM_SETTINGS)),
) -> ChannelStatus:
    if not is_discord_webhook_url(body.webhook_url):
        raise HTTPException(status_code=400, detail="ต้องเป็น Discord webhook URL (https://discord.com/api/webhooks/...)")
    await _upsert_credential(
        provider=Provider.DISCORD,
        name="Discord Webhook",
        creds_dict=body.model_dump(),
        metadata=None,
        db=db,
        admin_id=current_admin.id,
        action="update_discord_config",
        audit_details={"fields": ["webhook_url"]},
    )
    return ChannelStatus(connected=True, source="saved", webhook_masked=_mask(body.webhook_url))


@router.post("/staff-alerts/test/{channel}", response_model=TestResult)
async def test_staff_channel(
    channel: str,
    db: AsyncSession = Depends(get_db),
    current_admin: User = Depends(require_permission(KEY_EDIT_SYSTEM_SETTINGS)),
) -> TestResult:
    if channel not in staff_alerts.CHANNELS:
        raise HTTPException(status_code=404, detail="Unknown channel")
    send = await staff_alerts.channel_sender(db, channel, _TEST_TEXT)
    if send is None:
        result = TestResult(success=False, message="ยังไม่ได้ตั้งค่าช่องทางนี้")
    elif as_outcome(await send()) is DeliveryOutcome.SENT:
        result = TestResult(success=True, message="ส่งข้อความทดสอบแล้ว")
    else:
        result = TestResult(success=False, message="ปลายทางไม่รับข้อความ กรุณาตรวจสอบการตั้งค่า")
    return await _finish_integration_test(db, current_admin.id, channel, None, result)
