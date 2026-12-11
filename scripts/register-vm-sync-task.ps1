<#
.SYNOPSIS
Register or remove the Windows Scheduled Task that collects Play-Asia & Amazon.in
locally and pushes the snapshot to the Oracle VM over SSH.

.EXAMPLE
.\scripts\register-vm-sync-task.ps1 -SshTarget "ubuntu@1.2.3.4" -At "09:00,21:00"

.EXAMPLE
.\scripts\register-vm-sync-task.ps1 -Off
#>
[CmdletBinding()]
param(
    [string]$SshTarget = "",

    [string]$SshIdentity = "",

    # Default 09:00 and 21:00 IST: staggered right between the VM's 00:00/06:00/12:00/18:00 runs.
    [string]$At = "09:00,21:00",

    [string]$Stores = "playasia,amazon_in",

    [switch]$Off
)

$ErrorActionPreference = "Stop"
$taskName = "switch-tracker VM store sync"

if ($Off) {
    & schtasks.exe /Delete /F /TN $taskName
    if ($LASTEXITCODE -eq 0) {
        Write-Host "Removed scheduled task '$taskName'."
    }
    exit $LASTEXITCODE
}

if (-not $SshTarget -or $SshTarget -match '^-|\s') {
    Write-Error "Provide a valid -SshTarget (e.g. 'ubuntu@<vm-ip>' or an ~/.ssh/config alias)."
    exit 2
}

$times = $At.Split(",") | ForEach-Object { $_.Trim() } | Where-Object { $_ }
if ($times.Count -eq 0) {
    Write-Error "Provide at least one HH:MM time in -At (e.g. '09:00' or '09:00,21:00')."
    exit 2
}
foreach ($t in $times) {
    if ($t -notmatch '^([01]\d|2[0-3]):[0-5]\d$') {
        Write-Error "Invalid time '$t' in -At. Use 24-hour HH:MM format (e.g. 09:00)."
        exit 2
    }
}

$runnerScript = Join-Path $PSScriptRoot "sync-vm-stores.ps1"
if (-not (Test-Path $runnerScript)) {
    Write-Error "Runner script not found: $runnerScript"
    exit 2
}

$psArgs = @(
    "-NoProfile",
    "-NonInteractive",
    "-WindowStyle", "Hidden",
    "-ExecutionPolicy", "Bypass",
    "-File", "`"$runnerScript`"",
    "-SshTarget", "`"$SshTarget`"",
    "-Stores", "`"$Stores`""
)
if ($SshIdentity) {
    $psArgs += @("-SshIdentity", "`"$SshIdentity`"")
}
$argLine = $psArgs -join " "

function Escape-Xml([string]$Value) {
    return [System.Security.SecurityElement]::Escape($Value)
}

$triggersXml = ($times | ForEach-Object {
@"
    <CalendarTrigger>
      <StartBoundary>2026-01-01T$($_):00</StartBoundary>
      <Enabled>true</Enabled>
      <ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay>
    </CalendarTrigger>
"@
}) -join "`n"

$xml = @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>switch-tracker: collect $Stores locally and sync snapshot to Oracle VM</Description>
  </RegistrationInfo>
  <Triggers>
$triggersXml
  </Triggers>
  <Principals>
    <Principal id="Author">
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <StartWhenAvailable>true</StartWhenAvailable>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <ExecutionTimeLimit>PT2H</ExecutionTimeLimit>
    <Enabled>true</Enabled>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>powershell.exe</Command>
      <Arguments>$(Escape-Xml $argLine)</Arguments>
    </Exec>
  </Actions>
</Task>
"@

$tmpXml = Join-Path ([System.IO.Path]::GetTempPath()) "switch-tracker-vm-sync-task.xml"
try {
    [System.IO.File]::WriteAllText($tmpXml, $xml, [System.Text.Encoding]::Unicode)
    & schtasks.exe /Create /F /TN $taskName /XML $tmpXml
    if ($LASTEXITCODE -ne 0) {
        Write-Error "Failed to register scheduled task '$taskName'."
        exit $LASTEXITCODE
    }
} finally {
    Remove-Item -Force -ErrorAction SilentlyContinue $tmpXml
}

Write-Host "Registered '$taskName' for daily run(s) at: $($times -join ', ')."
Write-Host "Logs will be written to %LOCALAPPDATA%\SwitchTracker\logs\vm-sync.log."
Write-Host "Remove anytime with: .\scripts\register-vm-sync-task.ps1 -Off"
