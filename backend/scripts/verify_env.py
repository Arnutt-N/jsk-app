from __future__ import annotations

import argparse
import sys
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

from dotenv import dotenv_values

MIN_SECRET_LENGTH = 32
_NON_PRODUCTION_ENVIRONMENTS = frozenset(
    {"development", "dev", "test", "testing", "local"}
)
_LOCAL_REDIS_HOSTS = frozenset({"localhost", "127.0.0.1", "::1", "redis"})
_TRUE_FLAGS = frozenset({"true", "1", "yes", "on", "t", "y"})
_PLACEHOLDER_SUBSTRINGS = (
    "changeme",
    "change-me",
    "change_me",
    "change_this",
    "change-this",
    "your-",
    "your_",
    "example",
    "replace_me",
    "replace-me",
    "placeholder",
    "todo",
)
_PLACEHOLDER_EXACT = frozenset(
    {"secret", "secret_key", "password", "test-secret", "test_secret"}
)
_PROD_REQUIRED_KEYS = (
    "ENCRYPTION_KEY",
    "LINE_ID_HMAC_KEY",
    "LINE_CHANNEL_SECRET",
    "LINE_CHANNEL_ACCESS_TOKEN",
    "LINE_LOGIN_CHANNEL_ID",
)
_PLACEHOLDER_CHECK_KEYS = (
    "SECRET_KEY",
    "ENCRYPTION_KEY",
    "LINE_ID_HMAC_KEY",
    "LINE_CHANNEL_SECRET",
    "LINE_CHANNEL_ACCESS_TOKEN",
    "LINE_LOGIN_CHANNEL_ID",
    "SMTP_PASSWORD",
)
_MIN_LENGTH_KEYS = ("SECRET_KEY", "ENCRYPTION_KEY", "LINE_ID_HMAC_KEY")
_REUSE_CHECK_KEYS = (
    "SECRET_KEY",
    "ENCRYPTION_KEY",
    "LINE_ID_HMAC_KEY",
    "LINE_CHANNEL_SECRET",
    "LINE_CHANNEL_ACCESS_TOKEN",
    "SMTP_PASSWORD",
)


@dataclass(frozen=True)
class EnvViolation:
    key: str
    code: str
    message: str


def _redis_host(redis_url: str) -> str:
    try:
        parsed = urlparse(redis_url.strip())
    except ValueError:
        return ""
    return (parsed.hostname or "").strip().lower()


def _is_placeholder(value: str) -> bool:
    lowered = value.strip().lower()
    if lowered in _PLACEHOLDER_EXACT:
        return True
    return any(token in lowered for token in _PLACEHOLDER_SUBSTRINGS)


def validate_env(
    env: Mapping[str, str], *, strict_production: bool | None = None
) -> list[EnvViolation]:
    """Validate env config without importing Settings or echoing any values."""

    def _get(key: str) -> str:
        return (env.get(key) or "").strip()

    if strict_production is not None:
        is_prod = strict_production
    else:
        # Empty ENVIRONMENT fails closed as production-like to match app.core.config.
        is_prod = _get("ENVIRONMENT").lower() not in _NON_PRODUCTION_ENVIRONMENTS

    violations: list[EnvViolation] = []
    missing_required: set[str] = set()

    for key in ("DATABASE_URL", "SECRET_KEY"):
        if not _get(key):
            missing_required.add(key)
            violations.append(
                EnvViolation(key=key, code="MISSING_REQUIRED", message="must be set")
            )

    if is_prod:
        for key in _PROD_REQUIRED_KEYS:
            if not _get(key):
                missing_required.add(key)
                violations.append(
                    EnvViolation(
                        key=key,
                        code="MISSING_REQUIRED",
                        message="must be set in production",
                    )
                )
        if _get("DEV_AUTH_BYPASS").lower() in _TRUE_FLAGS:
            violations.append(
                EnvViolation(
                    key="DEV_AUTH_BYPASS",
                    code="UNSAFE_PROD_FLAG",
                    message="must be disabled in production",
                )
            )
        redis_host = _redis_host(_get("REDIS_URL"))
        if not redis_host or redis_host in _LOCAL_REDIS_HOSTS:
            violations.append(
                EnvViolation(
                    key="REDIS_URL",
                    code="LOCAL_REDIS_IN_PROD",
                    message="must point to a shared non-local Redis host in production",
                )
            )

    for key in _PLACEHOLDER_CHECK_KEYS:
        value = _get(key)
        if value and _is_placeholder(value):
            violations.append(
                EnvViolation(
                    key=key,
                    code="PLACEHOLDER_VALUE",
                    message="looks like a placeholder value",
                )
            )

    for key in _MIN_LENGTH_KEYS:
        value = _get(key)
        if value and len(value) < MIN_SECRET_LENGTH:
            violations.append(
                EnvViolation(
                    key=key,
                    code="SHORT_KEY",
                    message=f"must be at least {MIN_SECRET_LENGTH} characters",
                )
            )

    if is_prod:
        enc_key = _get("ENCRYPTION_KEY")
        if enc_key and len(enc_key) >= MIN_SECRET_LENGTH and not _is_placeholder(enc_key):
            from cryptography.fernet import Fernet

            try:
                Fernet(enc_key.encode())
            except Exception:
                violations.append(
                    EnvViolation(
                        key="ENCRYPTION_KEY",
                        code="INVALID_FORMAT",
                        message="must be a valid 32-byte url-safe base64 Fernet key",
                    )
                )

    value_groups: dict[str, list[str]] = defaultdict(list)
    for key in _REUSE_CHECK_KEYS:
        value = _get(key)
        if value:
            value_groups[value].append(key)
    for keys in value_groups.values():
        if len(keys) >= 2:
            joined = "/".join(keys)
            violations.append(
                EnvViolation(
                    key=joined,
                    code="KEY_REUSED",
                    message=f"distinct purposes must not share the same value ({joined})",
                )
            )

    line_token = _get("LINE_CHANNEL_ACCESS_TOKEN")
    line_secret = _get("LINE_CHANNEL_SECRET")
    if bool(line_token) != bool(line_secret):
        missing_key = (
            "LINE_CHANNEL_SECRET" if line_token else "LINE_CHANNEL_ACCESS_TOKEN"
        )
        if missing_key not in missing_required:
            violations.append(
                EnvViolation(
                    key=missing_key,
                    code="HALF_CONFIGURED",
                    message="required when its paired LINE Messaging credential is set",
                )
            )

    smtp_host = _get("SMTP_HOST")
    smtp_from = _get("SMTP_FROM")
    smtp_user = _get("SMTP_USERNAME")
    smtp_pass = _get("SMTP_PASSWORD")
    if not smtp_host and (smtp_from or smtp_user or smtp_pass):
        violations.append(
            EnvViolation(
                key="SMTP_HOST",
                code="HALF_CONFIGURED",
                message="must be set when other SMTP settings are configured",
            )
        )
    elif smtp_host and not smtp_from:
        violations.append(
            EnvViolation(
                key="SMTP_FROM",
                code="HALF_CONFIGURED",
                message="must be set when SMTP_HOST is configured",
            )
        )
    if bool(smtp_user) != bool(smtp_pass):
        missing_smtp = "SMTP_PASSWORD" if smtp_user else "SMTP_USERNAME"
        violations.append(
            EnvViolation(
                key=missing_smtp,
                code="HALF_CONFIGURED",
                message="must be set together with its paired SMTP credential",
            )
        )

    return violations


def _resolve_target_env_file(target: str) -> Path:
    scripts_dir = Path(__file__).resolve().parent
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))
    from db_target import get_target_env_path

    return get_target_env_path(target)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Preflight validation for env files without printing secret values."
    )
    parser.add_argument(
        "--target",
        choices=("local", "remote"),
        default="local",
        help="Named env file target to inspect.",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        help="Explicit env file path overriding --target.",
    )
    parser.add_argument(
        "--mode",
        choices=("auto", "production", "development"),
        default="auto",
        help="Validation mode (auto derives from ENVIRONMENT).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    env_path = (
        args.env_file.expanduser().resolve()
        if args.env_file is not None
        else _resolve_target_env_file(args.target)
    )
    if not env_path.exists():
        print(f"[FAIL] ENV_FILE (MISSING_FILE): file not found: {env_path}")
        return 1

    raw = dotenv_values(env_path)
    env = {k: v for k, v in raw.items() if v is not None}

    strict_production: bool | None = None
    if args.mode == "production":
        strict_production = True
    elif args.mode == "development":
        strict_production = False

    violations = validate_env(env, strict_production=strict_production)
    label = str(env_path) if args.env_file is not None else f"{args.target} ({env_path})"
    print(f"Preflight env check: target={label} mode={args.mode}")
    if not violations:
        print("[PASS] 0 violations")
        return 0

    for item in violations:
        print(f"[FAIL] {item.key} ({item.code}): {item.message}")
    print(f"Total violations: {len(violations)}")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
