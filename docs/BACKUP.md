# Database Backup & Restore Runbook (Encrypted Google Drive)

Zero-cost automated backup pipeline for `jsk-app` PostgreSQL databases using `pg_dump`, OpenSSL AES-256-CBC (PBKDF2), SHA-256 checksums, and `rclone` to Google Drive.

## Architecture & Mandatory Guards

- **Schema scope (`--schema=public`)**: Always passes `--schema=public --no-owner --no-privileges` so managed PostgreSQL internal schemas (such as Supabase/auth extensions) do not break restore.
- **Port guard (`5432` only, refuses `6543`)**: Transaction poolers (port `6543`) break `pg_dump` snapshot consistency and session settings. Always connect to direct session port `5432`.
- **Passphrase via environment only**: `BACKUP_PASSPHRASE` is never passed on CLI arguments. On Windows, `scripts/backup-gdrive.ps1` forwards it via `WSLENV` and restores environment variables in `finally`.
- **Immediate plaintext cleanup**: Unencrypted SQL is written inside a `chmod 700` temp directory (`mktemp -d`), encrypted with `openssl enc -aes-256-cbc -pbkdf2 -iter 600000 -salt`, immediately deleted via `rm -f`, and also guarded by `trap cleanup EXIT INT TERM`.
- **Retention**:
  - `daily/`: copies older than 7 days are pruned (`rclone delete --min-age 7d`).
  - `monthly/`: on day `01` of each month, a copy is written to `monthly/` for longer-term archival.

## Prerequisites (WSL)

- `postgresql-client` (`pg_dump`, `psql`)
- `openssl`
- `sha256sum`
- `rclone` configured with a Google Drive remote (e.g., `gdrive:jsk-app-backups`)

## One-Time Setup

1. Install required tools in WSL:
   ```bash
   sudo apt-get update && sudo apt-get install -y postgresql-client openssl rclone
   ```
2. Configure `rclone` remote:
   ```bash
   rclone config
   ```
   Create a remote named `gdrive` pointing to your dedicated backup folder.
3. Generate and store a strong backup passphrase (>= 16 characters, ideally 32+ random characters) in a secure password manager offline. **Never commit it to Git.**

## Manual Backup

### From Windows PowerShell (recommended)

```powershell
$env:BACKUP_PASSPHRASE = "<read from password manager>"
# Local dry backup (no upload):
powershell -ExecutionPolicy Bypass -File scripts/backup-gdrive.ps1 -Target local -SkipUpload

# Production backup to Google Drive:
powershell -ExecutionPolicy Bypass -File scripts/backup-gdrive.ps1 -Target remote -GdriveRemote "gdrive:jsk-app-backups"
Remove-Item Env:BACKUP_PASSPHRASE
```

### From WSL Bash

```bash
export DATABASE_URL="<direct port 5432 PostgreSQL URL>"
export BACKUP_PASSPHRASE="<passphrase from password manager>"
export GDRIVE_REMOTE="gdrive:jsk-app-backups"
bash scripts/backup.sh
unset BACKUP_PASSPHRASE DATABASE_URL
```

### Windows Task Scheduler (Daily Automation)

- Trigger: Daily at `02:00` (Asia/Bangkok).
- Action: Run `powershell.exe -NoProfile -ExecutionPolicy Bypass -File D:\genAI\jsk-app\scripts\backup-gdrive.ps1 -Target remote -GdriveRemote gdrive:jsk-app-backups` under a service/user account with `BACKUP_PASSPHRASE` stored outside the repository.
- Verify weekly that `daily/` has 7 recent `.enc` + `.sha256` pairs.

## Decrypt, Verify & Restore Drill

Never restore directly over production without verifying on a throwaway database first.

```bash
set -euo pipefail
ENC_FILE="jsk-app-public-YYYYMMDDTHHMMSSZ.sql.enc"
TMP_SQL="$(mktemp)"
trap 'rm -f "$TMP_SQL"' EXIT

# 1. Verify file integrity before decrypting
sha256sum -c "${ENC_FILE}.sha256"

# 2. Decrypt (BACKUP_PASSPHRASE must be exported in the environment)
openssl enc -d -aes-256-cbc -pbkdf2 -iter 600000 \
  -in "$ENC_FILE" \
  -out "$TMP_SQL" \
  -pass env:BACKUP_PASSPHRASE

# 3. Restore into a clean empty target database on port 5432 using PG* env vars
# so credentials stay off command-line arguments.
# pg_dump --schema=public emits `CREATE SCHEMA public;`, which fails with
# ON_ERROR_STOP=1 unless the empty default public schema is dropped first.
export PGHOST="<restore-host>" PGPORT="5432" PGDATABASE="<restore-db>" PGUSER="<restore-user>" PGPASSWORD="<restore-password>"
psql -v ON_ERROR_STOP=1 -c "DROP SCHEMA IF EXISTS public;"
psql -v ON_ERROR_STOP=1 -f "$TMP_SQL"

# 4. Compare public table count and index count against source database
psql -c "\dt public.*"
psql -c "SELECT count(*) FROM pg_tables WHERE schemaname='public';"
psql -c "SELECT count(*) FROM pg_indexes WHERE schemaname='public';"
unset PGPASSWORD
```

## PDPA Handling Rules

- Database dumps contain personal data (service requests, citizen contacts, booking records, audit trails).
- **Never upload unencrypted `.sql` dumps** to Google Drive, email, chat, or Git.
- Restrict the Google Drive backup folder to authorized administrators only with MFA enabled.
- Store `BACKUP_PASSPHRASE` separately from the backup location (loss of passphrase renders backups unrecoverable; exposure compromises all historical backups).
- Delete temporary decrypted `.sql` files immediately after any restore drill.
- Never paste database connection strings, passwords, or citizen records into logs or issue trackers.
