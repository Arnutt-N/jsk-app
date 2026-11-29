"""Validation and defaults for webhook deduplication and recovery timing."""

DEFAULT_RECOVERY_GRACE_SECONDS = 30
DEFAULT_RECOVERY_INTERVAL_SECONDS = 15
DEFAULT_RECOVERY_BATCH_SIZE = 200
DEFAULT_EFFECT_RECOVERY_LIMIT = 200
DEFAULT_PURGE_BATCH_SIZE = 1000


def resolve_effect_claim_seconds(configured: int | None, event_claim_seconds: int) -> int:
    """Resolve effect claim lease length from explicit override or event claim default."""
    if configured is not None:
        return configured
    return event_claim_seconds


def validate_webhook_timing(
    *,
    ttl_seconds: int,
    event_claim_seconds: int,
    effect_claim_seconds: int,
    grace_seconds: int,
    interval_seconds: int,
    recovery_batch_size: int = DEFAULT_RECOVERY_BATCH_SIZE,
    effect_recovery_limit: int = DEFAULT_EFFECT_RECOVERY_LIMIT,
    purge_batch_size: int = DEFAULT_PURGE_BATCH_SIZE,
) -> None:
    """Reject impossible or un-reclaimable webhook recovery timing overrides."""
    positive_fields = (
        ("WEBHOOK_EVENT_TTL", ttl_seconds),
        ("WEBHOOK_EVENT_CLAIM_SECONDS", event_claim_seconds),
        ("WEBHOOK_EFFECT_CLAIM_SECONDS", effect_claim_seconds),
        ("WEBHOOK_RECOVERY_GRACE_SECONDS", grace_seconds),
        ("WEBHOOK_RECOVERY_INTERVAL_SECONDS", interval_seconds),
        ("WEBHOOK_RECOVERY_BATCH_SIZE", recovery_batch_size),
        ("WEBHOOK_EFFECT_RECOVERY_LIMIT", effect_recovery_limit),
        ("WEBHOOK_PURGE_BATCH_SIZE", purge_batch_size),
    )
    for name, value in positive_fields:
        if value <= 0:
            raise ValueError(f"{name} must be positive (got {value})")

    max_claim_seconds = max(event_claim_seconds, effect_claim_seconds)
    # Require room beyond grace + exclusive worker claim for at least two recovery
    # poll intervals so a crashed worker lease can be observed and reclaimed before TTL.
    minimum_ttl = grace_seconds + max_claim_seconds + (2 * interval_seconds)
    if ttl_seconds < minimum_ttl:
        raise ValueError(
            "Webhook recovery margin is too narrow: WEBHOOK_EVENT_TTL "
            f"({ttl_seconds}s) must be at least grace ({grace_seconds}s) + "
            f"claim ({max_claim_seconds}s) + 2 * poll_interval ({2 * interval_seconds}s) "
            f"= {minimum_ttl}s"
        )
