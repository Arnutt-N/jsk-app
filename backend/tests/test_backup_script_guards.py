from __future__ import annotations

import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
BACKUP_SH = REPO_ROOT / "scripts" / "backup.sh"
BACKUP_PS1 = REPO_ROOT / "scripts" / "backup-gdrive.ps1"
BACKUP_DOC = REPO_ROOT / "docs" / "BACKUP.md"

EMOJI_RE = re.compile(r"[\U0001F300-\U0001FAFF\U00002600-\U000027BF\U0000FE0F]")
SECRET_PATTERNS = (
    re.compile(r"postgresql(?:\+\w+)?://[^/\s:@]+:[^/\s@]+@"),
    re.compile(r"sk_live_[A-Za-z0-9]+"),
    re.compile(r"Bearer\s+[A-Za-z0-9._-]{16,}"),
)


def _read_text(path: Path) -> str:
    assert path.exists(), f"Missing expected file: {path}"
    return path.read_text(encoding="utf-8")


def test_backup_sh_guards_and_lf_endings():
    assert BACKUP_SH.exists(), f"Missing {BACKUP_SH}"
    raw = BACKUP_SH.read_bytes()
    assert b"\r\n" not in raw, "scripts/backup.sh must use LF line endings"

    text = raw.decode("utf-8")
    assert text.startswith("#!/usr/bin/env bash")
    assert "set -euo pipefail" in text
    assert "--schema=public" in text
    assert "6543" in text
    assert "openssl enc -aes-256-cbc -pbkdf2" in text
    assert "-pass env:BACKUP_PASSPHRASE" in text
    assert "-k " not in text
    assert "-pass pass:" not in text
    assert "sha256sum" in text
    assert "umask 077" in text
    assert "trap cleanup EXIT" in text
    assert "trap 'exit 130' INT" in text
    assert "trap 'exit 143' TERM" in text
    assert "--min-age 7d" in text
    assert "monthly/" in text
    assert "date -u +%d" in text
    assert "PGPASSWORD" in text
    assert '"$PG_DUMP_BIN" "$PG_URL"' not in text


def test_backup_gdrive_ps1_guards():
    text = _read_text(BACKUP_PS1)
    assert "WSLENV" in text
    assert "BACKUP_PASSPHRASE/u" in text
    assert "-Passphrase" not in text
    assert "-pass pass:" not in text
    assert "try" in text
    assert "finally" in text
    assert "scripts/backup.sh" in text


def test_backup_doc_covers_required_operational_sections():
    text = _read_text(BACKUP_DOC)
    assert "--schema=public" in text
    assert "5432" in text
    assert "6543" in text
    assert "openssl enc -d" in text
    assert "sha256sum -c" in text
    assert "DROP SCHEMA IF EXISTS public;" in text
    assert "PDPA" in text


def test_no_emoji_or_secrets_in_backup_files():
    for path in (BACKUP_SH, BACKUP_PS1, BACKUP_DOC):
        text = _read_text(path)
        assert not EMOJI_RE.search(text), f"Emoji found in {path}"
        for pattern in SECRET_PATTERNS:
            assert not pattern.search(text), f"Secret-like pattern in {path}"
