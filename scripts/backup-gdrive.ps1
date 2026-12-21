param(
    [ValidateSet("local", "remote")]
    [string]$Target = "remote",
    [string]$EnvFile = "",
    [string]$GdriveRemote = "",
    [string]$BackupDir = "",
    [switch]$SkipUpload
)

$ErrorActionPreference = "Stop"

if ([string]::IsNullOrWhiteSpace($env:BACKUP_PASSPHRASE)) {
    throw "BACKUP_PASSPHRASE environment variable must be set (do not pass passphrases on the command line)."
}

$RepoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
if ([string]::IsNullOrWhiteSpace($EnvFile)) {
    if ($Target -eq "local") {
        $EnvFile = Join-Path $RepoRoot "backend\app\.env"
    } else {
        $EnvFile = Join-Path $RepoRoot "backend\.env"
    }
}

$explicitTargetOrFile = $PSBoundParameters.ContainsKey("Target") -or $PSBoundParameters.ContainsKey("EnvFile")
$prevDbUrl = $env:DATABASE_URL
$prevRemote = $env:GDRIVE_REMOTE
$prevSkip = $env:SKIP_UPLOAD
$prevBackupDir = $env:BACKUP_DIR
$prevWslEnv = $env:WSLENV

try {
    if ($explicitTargetOrFile -or [string]::IsNullOrWhiteSpace($env:DATABASE_URL)) {
        if (-not (Test-Path $EnvFile)) {
            throw "Env file not found: $EnvFile"
        }
        $line = Get-Content -Path $EnvFile | Where-Object { $_ -match '^\s*DATABASE_URL\s*=' } | Select-Object -First 1
        if (-not $line) {
            throw "DATABASE_URL not found in $EnvFile"
        }
        $val = ($line -replace '^\s*DATABASE_URL\s*=\s*', '').Trim()
        if ($val.Length -ge 2 -and (($val.StartsWith('"') -and $val.EndsWith('"')) -or ($val.StartsWith("'") -and $val.EndsWith("'")))) {
            $val = $val.Substring(1, $val.Length - 2)
        }
        $env:DATABASE_URL = $val
    }

    if (-not [string]::IsNullOrWhiteSpace($GdriveRemote)) {
        $env:GDRIVE_REMOTE = $GdriveRemote
    }
    if ($SkipUpload) {
        $env:SKIP_UPLOAD = "1"
    } elseif ([string]::IsNullOrWhiteSpace($env:SKIP_UPLOAD)) {
        $env:SKIP_UPLOAD = "0"
    }
    if (-not [string]::IsNullOrWhiteSpace($BackupDir)) {
        $env:BACKUP_DIR = $BackupDir
    }

    # Forward secrets through WSLENV so credentials never appear in process command-line arguments.
    $env:WSLENV = "DATABASE_URL/u:BACKUP_PASSPHRASE/u:GDRIVE_REMOTE/u:SKIP_UPLOAD/u:BACKUP_DIR/u"

    Push-Location $RepoRoot
    try {
        & wsl.exe -- bash scripts/backup.sh
        if ($LASTEXITCODE -ne 0) {
            throw "scripts/backup.sh failed with exit code $LASTEXITCODE"
        }
    } finally {
        Pop-Location
    }
} finally {
    $env:DATABASE_URL = $prevDbUrl
    $env:GDRIVE_REMOTE = $prevRemote
    $env:SKIP_UPLOAD = $prevSkip
    $env:BACKUP_DIR = $prevBackupDir
    $env:WSLENV = $prevWslEnv
}
