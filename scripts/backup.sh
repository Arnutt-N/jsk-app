#!/usr/bin/env bash
set -euo pipefail
umask 077

if [[ -z "${DATABASE_URL:-}" ]]; then
  echo "ERROR: DATABASE_URL is required" >&2
  exit 1
fi

if [[ -z "${BACKUP_PASSPHRASE:-}" ]]; then
  echo "ERROR: BACKUP_PASSPHRASE is required" >&2
  exit 1
fi

if [[ "$BACKUP_PASSPHRASE" == *$'\n'* || "$BACKUP_PASSPHRASE" == *$'\r'* ]]; then
  echo "ERROR: BACKUP_PASSPHRASE must not contain newline characters" >&2
  exit 1
fi

if (( ${#BACKUP_PASSPHRASE} < 16 )); then
  echo "ERROR: BACKUP_PASSPHRASE must be at least 16 characters" >&2
  exit 1
fi

# Parse host, port, credentials, and query overrides safely in Python without
# printing DATABASE_URL or passing passwords via pg_dump argv.
PARSED_ENV="$(python3 - <<'PY'
import os
import shlex
import sys
from urllib.parse import parse_qs, unquote, urlparse

raw = os.environ["DATABASE_URL"].strip()
for prefix in ("postgresql+asyncpg://", "postgres+asyncpg://"):
    if raw.startswith(prefix):
        raw = "postgresql://" + raw[len(prefix):]

parsed = urlparse(raw)
if parsed.scheme not in ("postgresql", "postgres"):
    print("ERROR: DATABASE_URL must use postgresql:// or postgres:// scheme", file=sys.stderr)
    sys.exit(1)

qs = parse_qs(parsed.query)
query_ports = qs.get("port", [])
if any(k in qs for k in ("hostaddr", "service")):
    print("ERROR: hostaddr/service query overrides are not allowed in backup DATABASE_URL", file=sys.stderr)
    sys.exit(1)

# Reject multi-host URIs because one host could silently target pooler port 6543.
netloc_host = parsed.netloc.rsplit("@", 1)[-1]
if "," in netloc_host or "," in parsed.query:
    print("ERROR: multi-host DATABASE_URL is not supported for pg_dump", file=sys.stderr)
    sys.exit(1)

ports_to_check = []
if query_ports:
    for qp in query_ports:
        if not qp.isdigit():
            print("ERROR: non-numeric port query parameter", file=sys.stderr)
            sys.exit(1)
        ports_to_check.append(int(qp))
elif parsed.port is not None:
    ports_to_check.append(int(parsed.port))
else:
    ports_to_check.append(5432)

allow_non_5432 = os.environ.get("ALLOW_NON_5432", "0") == "1"
for port in ports_to_check:
    # Gotcha #4: transaction poolers (port 6543) break pg_dump snapshot/SET semantics.
    if port == 6543:
        print("ERROR: Transaction pooler port 6543 is forbidden for pg_dump; use direct port 5432", file=sys.stderr)
        sys.exit(1)
    if port != 5432 and not allow_non_5432:
        print(f"ERROR: Non-5432 port ({port}) refused; set ALLOW_NON_5432=1 only for non-production drills", file=sys.stderr)
        sys.exit(1)

host = parsed.hostname or ""
dbname = (parsed.path or "").lstrip("/")
if not host or not dbname:
    print("ERROR: DATABASE_URL must include host and database name", file=sys.stderr)
    sys.exit(1)

user = unquote(parsed.username) if parsed.username is not None else ""
password = unquote(parsed.password) if parsed.password is not None else ""
sslmode = qs.get("sslmode", [""])[0]

print(f"PGHOST={shlex.quote(host)}")
print(f"PGPORT={shlex.quote(str(ports_to_check[0]))}")
print(f"PGDATABASE={shlex.quote(dbname)}")
print(f"PGUSER={shlex.quote(user)}")
print(f"PGPASSWORD={shlex.quote(password)}")
if sslmode:
    print(f"PGSSLMODE={shlex.quote(sslmode)}")
PY
)"
eval "$PARSED_ENV"
export PGHOST PGPORT PGDATABASE PGUSER PGPASSWORD
if [[ -n "${PGSSLMODE:-}" ]]; then
  export PGSSLMODE
fi

BACKUP_DIR="${BACKUP_DIR:-./backups/local}"
PG_DUMP_BIN="${PG_DUMP_BIN:-pg_dump}"
SKIP_UPLOAD="${SKIP_UPLOAD:-0}"
GDRIVE_REMOTE="${GDRIVE_REMOTE:-}"
GDRIVE_REMOTE="${GDRIVE_REMOTE%/}"

mkdir -p "$BACKUP_DIR"

TIMESTAMP="$(date -u +%Y%m%dT%H%M%SZ)"
DAY_OF_MONTH="$(date -u +%d)"
BASE_NAME="jsk-app-public-${TIMESTAMP}.sql"
ENC_FILE="${BACKUP_DIR}/${BASE_NAME}.enc"
SHA_FILE="${ENC_FILE}.sha256"

TMP_DIR="$(mktemp -d)"
chmod 700 "$TMP_DIR"
PLAIN_SQL="${TMP_DIR}/${BASE_NAME}"
COMPLETE=0

cleanup() {
  rm -rf "$TMP_DIR"
  if [[ "$COMPLETE" != "1" ]]; then
    rm -f "$ENC_FILE" "$SHA_FILE"
  fi
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

"$PG_DUMP_BIN" \
  --schema=public \
  --no-owner \
  --no-privileges \
  --format=plain \
  --file="$PLAIN_SQL"

openssl enc -aes-256-cbc -pbkdf2 -iter 600000 -salt \
  -in "$PLAIN_SQL" \
  -out "$ENC_FILE" \
  -pass env:BACKUP_PASSPHRASE

# Remove plaintext SQL immediately after encryption instead of waiting for script exit.
rm -f "$PLAIN_SQL"
chmod 600 "$ENC_FILE"

(cd "$BACKUP_DIR" && sha256sum "$(basename "$ENC_FILE")" > "$(basename "$SHA_FILE")")
chmod 600 "$SHA_FILE"
COMPLETE=1

if [[ -n "$GDRIVE_REMOTE" && "$SKIP_UPLOAD" != "1" ]]; then
  rclone copy "$ENC_FILE" "${GDRIVE_REMOTE}/daily/"
  rclone copy "$SHA_FILE" "${GDRIVE_REMOTE}/daily/"
  if [[ "$DAY_OF_MONTH" == "01" ]]; then
    rclone copy "$ENC_FILE" "${GDRIVE_REMOTE}/monthly/"
    rclone copy "$SHA_FILE" "${GDRIVE_REMOTE}/monthly/"
  fi
  rclone delete --min-age 7d "${GDRIVE_REMOTE}/daily/"
fi

ENC_BYTES="$(wc -c < "$ENC_FILE" | tr -d ' ')"
echo "Backup completed: file=$(basename "$ENC_FILE") bytes=${ENC_BYTES} checksum=$(basename "$SHA_FILE")"
