<#
.SYNOPSIS
End-to-end local collection + encrypted SSH push for selected Switch Tracker stores.

.DESCRIPTION
Runs `switch-tracker sync-push` for the configured stores (default: playasia,amazon_in),
compresses the exported snapshot, and pipes it over SSH to the Oracle VM's locked-down
`ingest-snapshot.sh` wrapper. Logs all output to %LOCALAPPDATA%\SwitchTracker\logs\vm-sync.log.
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [ValidatePattern('^[^-\s]\S*$')]
    [string]$SshTarget,

    [string]$SshIdentity = "",

    [string]$Stores = "playasia,amazon_in",

    [string]$RemoteCmd = "sudo -n -u tracker /opt/switch-tracker/deploy/cloud/ingest-snapshot.sh",

    [int]$Retries = 5,

    [int]$RetryDelaySeconds = 60,

    [switch]$SkipCollect
)

$ErrorActionPreference = "Stop"

$repoRoot = Split-Path -Parent $PSScriptRoot
Set-Location $repoRoot

if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    $env:PATH = "$env:USERPROFILE\.local\bin;$env:PATH"
}

if (-not $SshIdentity) {
    $dedicatedKey = Join-Path $env:USERPROFILE ".ssh\switch-tracker-sync.key"
    $defaultKey = Join-Path $env:USERPROFILE ".ssh\switch-tracker.key"
    if (Test-Path $dedicatedKey) {
        $SshIdentity = $dedicatedKey
    } elseif (Test-Path $defaultKey) {
        $SshIdentity = $defaultKey
    }
}

$logDir = if ($env:TRACKER_DATA_DIR) {
    Join-Path $env:TRACKER_DATA_DIR "logs"
} else {
    Join-Path $env:LOCALAPPDATA "SwitchTracker\logs"
}
New-Item -ItemType Directory -Force -Path $logDir | Out-Null
$logFile = Join-Path $logDir "vm-sync.log"

# Keep log file bounded (~1 MB).
if ((Test-Path $logFile) -and ((Get-Item $logFile).Length -gt 1MB)) {
    $prevLog = "$logFile.1"
    Move-Item -Force $logFile $prevLog
}

$timestamp = (Get-Date).ToString("yyyy-MM-dd HH:mm:ss")
"=== [$timestamp] Starting VM store sync ($Stores -> $SshTarget) ===" | Out-File -FilePath $logFile -Append -Encoding utf8

$cliArgs = @(
    "run", "python", "-m", "switch_tracker", "sync-push",
    "--only", $Stores,
    "--ssh-target", $SshTarget,
    "--remote-cmd", $RemoteCmd,
    "--retries", "$Retries",
    "--retry-delay", "$RetryDelaySeconds"
)
if ($SshIdentity) {
    $cliArgs += @("--ssh-identity", $SshIdentity)
}
if ($SkipCollect) {
    $cliArgs += "--skip-collect"
}

& uv @cliArgs *>> $logFile
$exitCode = $LASTEXITCODE

$finished = (Get-Date).ToString("yyyy-MM-dd HH:mm:ss")
"=== [$finished] Finished with exit code $exitCode ===" | Out-File -FilePath $logFile -Append -Encoding utf8
exit $exitCode
