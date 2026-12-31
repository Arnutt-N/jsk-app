"""Health check endpoints for monitoring."""
import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import get_current_admin, get_db
from app.core.config import settings
from app.core.pseudonym_gate import get_gate_status
from app.core.redis_client import redis_client
from app.core.websocket_health import ws_health_monitor
from app.core.websocket_manager import ws_manager
from app.models.user import User

router = APIRouter()

logger = logging.getLogger(__name__)

READINESS_REDIS_TIMEOUT_SECONDS = 2.0


def _optional_service_status(configured: bool) -> dict[str, object]:
    return {
        "status": "configured" if configured else "unconfigured",
        "optional": True,
    }


@router.get("/health")
async def health_check(db: AsyncSession = Depends(get_db)):
    """
    Basic health check endpoint.
    
    Returns 200 OK if all services are healthy.
    """
    checks = {
        "database": False,
        "redis": False,
        "status": "unhealthy"
    }
    
    # Check database
    try:
        await db.execute(text("SELECT 1"))
        checks["database"] = True
    except Exception:
        logger.exception("health database check failed")

    # Check Redis
    try:
        if redis_client.is_connected:
            checks["redis"] = True
    except Exception:
        logger.exception("health redis check failed")
    
    # Determine overall status
    if checks["database"] and checks["redis"]:
        checks["status"] = "healthy"
    elif checks["database"]:
        checks["status"] = "degraded"

    return checks


@router.get("/health/ready")
async def readiness_check(db: AsyncSession = Depends(get_db)):
    """Release gate: 200 only while both dependencies answer.

    Liveness (/health) stays 200 with a truthful body so the keepalive and E2E
    waiters keep working; this route is the one a deploy may be promoted on.
    """
    checks = {
        "status": "unhealthy",
        "database": False,
        "redis": False,
    }

    try:
        await db.execute(text("SELECT 1"))
        checks["database"] = True
    except Exception:
        logger.exception("readiness database check failed")

    checks["redis"] = await redis_client.ping(
        timeout=READINESS_REDIS_TIMEOUT_SECONDS
    )

    if checks["database"] and checks["redis"]:
        checks["status"] = "healthy"

    ready = checks["status"] == "healthy"
    return JSONResponse(status_code=200 if ready else 503, content=checks)


@router.get("/health/pseudonym-gate")
async def pseudonym_gate_status(
    _current_admin: User = Depends(get_current_admin),
):
    """PR C gate observability — admin-only.

    Reports the `line_id_plaintext_fallback_hit` counter so operators can verify
    the gate (zero hits for 3-5 consecutive days in dual mode) without reading
    Koyeb logs directly. See `app/core/pseudonym_gate.py` for the counter design.
    """
    return await get_gate_status()


@router.get("/health/websocket")
async def websocket_health(
    _current_admin: User = Depends(get_current_admin),
):
    """
    WebSocket-specific health check.
    
    Returns detailed metrics about WebSocket connections and health.
    """
    health = await ws_health_monitor.get_health_status()
    
    # Add connection manager stats
    health["connection_stats"] = ws_manager.get_stats()
    
    return health


@router.get("/health/detailed")
async def detailed_health(
    db: AsyncSession = Depends(get_db),
    _current_admin: User = Depends(get_current_admin),
):
    """
    Detailed health check with all metrics.
    
    Returns comprehensive health information for all services.
    """
    checks = {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "status": "healthy",
        "services": {}
    }
    
    # Database check
    try:
        start = __import__('time').time()
        await db.execute(text("SELECT 1"))
        db_latency = (__import__('time').time() - start) * 1000
        checks["services"]["database"] = {
            "status": "healthy",
            "latency_ms": round(db_latency, 2)
        }
    except Exception:
        logger.exception("health detailed database check failed")
        checks["services"]["database"] = {
            "status": "unhealthy"
        }
        checks["status"] = "unhealthy"
    
    # Redis check
    try:
        if redis_client.is_connected:
            checks["services"]["redis"] = {
                "status": "healthy",
                "connected": True
            }
        else:
            checks["services"]["redis"] = {
                "status": "unhealthy",
                "connected": False
            }
            if checks["status"] == "healthy":
                checks["status"] = "degraded"
    except Exception:
        logger.exception("health detailed redis check failed")
        checks["services"]["redis"] = {
            "status": "unhealthy"
        }
        if checks["status"] == "healthy":
            checks["status"] = "degraded"
    
    # WebSocket check
    try:
        ws_health = await ws_health_monitor.get_health_status()
        checks["services"]["websocket"] = ws_health
        if ws_health["status"] != "healthy" and checks["status"] == "healthy":
            checks["status"] = "degraded"
    except Exception:
        logger.exception("health detailed websocket check failed")
        checks["services"]["websocket"] = {
            "status": "unhealthy"
        }
        if checks["status"] == "healthy":
            checks["status"] = "degraded"

    # Webhook recovery backlog & counters
    try:
        from app.tasks.webhook_recovery import get_recovery_health_snapshot

        checks["services"]["webhook_recovery"] = await get_recovery_health_snapshot(db)
    except Exception:
        logger.exception("health detailed webhook recovery check failed")
        checks["services"]["webhook_recovery"] = {"status": "unhealthy"}

    # Keep optional integrations non-blocking so intentionally omitted channels
    # do not trip readiness or watchdog alerts.
    checks["services"]["smtp"] = _optional_service_status(
        bool(settings.SMTP_HOST.strip())
    )
    checks["services"]["line_messaging"] = _optional_service_status(
        bool(
            settings.LINE_CHANNEL_ACCESS_TOKEN.strip()
            and settings.LINE_CHANNEL_SECRET.strip()
        )
    )
    checks["services"]["line_login"] = _optional_service_status(
        bool(settings.LINE_LOGIN_CHANNEL_ID.strip())
    )
    from app.services.discord_notify_service import discord_notify_service
    from app.services.staff_line_oa_service import staff_line_oa_service

    checks["services"]["staff_line_oa"] = _optional_service_status(
        await staff_line_oa_service.load_config(db) is not None
    )
    checks["services"]["discord"] = _optional_service_status(
        await discord_notify_service.load_config(db) is not None
    )

    return checks


@router.get("/health/webhook-recovery")
async def webhook_recovery_health(
    db: AsyncSession = Depends(get_db),
    _current_admin: User = Depends(get_current_admin),
):
    """Admin-only snapshot of webhook receipt/effect recovery metrics and backlog."""
    from app.tasks.webhook_recovery import get_recovery_health_snapshot

    return await get_recovery_health_snapshot(db)
