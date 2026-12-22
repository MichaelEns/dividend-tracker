<#
.SYNOPSIS
    Registers (or updates) a monthly Windows Task Scheduler job that exports
    your Microsoft Total Rewards stock vesting schedule and pushes it to the
    Dividend Tracker Cloudflare Worker.

.EXAMPLE
    # Register the monthly task (1st of each month at 10:00 AM, StartWhenAvailable)
    .\tools\register_vesting_task.ps1

.EXAMPLE
    # Save your worker SYNC_PASSPHRASE (DPAPI-encrypted per user) and register the task
    .\tools\register_vesting_task.ps1 -Configure

.EXAMPLE
    # Remove the scheduled task
    .\tools\register_vesting_task.ps1 -Uninstall
#>
[CmdletBinding()]
param(
    [string]$TaskName = "DivTracker-VestingSync",
    [int]$DayOfMonth = 1,
    [string]$AtTime = "10:00",
    [string]$Origin = "https://michaelens.github.io",
    [switch]$Configure,
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"

$repoRoot = Split-Path -Parent $PSScriptRoot
$scriptPath = Join-Path $repoRoot "tools\sync_vesting.py"
$appDataDir = Join-Path $env:LOCALAPPDATA "DivTracker"
$dpapiPath = Join-Path $appDataDir "sync-key.dpapi"
$configPath = Join-Path $appDataDir "vesting-sync.json"

if ($Uninstall) {
    if (Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue) {
        Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
        Write-Host "Removed scheduled task '$TaskName'."
    } else {
        Write-Host "Scheduled task '$TaskName' was not found."
    }
    return
}

if (-not (Test-Path $scriptPath)) {
    throw "Could not find $scriptPath"
}

New-Item -ItemType Directory -Path $appDataDir -Force | Out-Null

if ($Configure) {
    $sec = Read-Host -Prompt "Enter your worker SYNC_PASSPHRASE (stored encrypted with Windows DPAPI)" -AsSecureString
    $enc = ConvertFrom-SecureString $sec
    Set-Content -Path $dpapiPath -Value $enc -Encoding UTF8
    @{ origin = $Origin } | ConvertTo-Json | Set-Content -Path $configPath -Encoding UTF8
    Write-Host "Saved DPAPI-encrypted sync passphrase to $dpapiPath."
} elseif (-not (Test-Path $configPath)) {
    @{ origin = $Origin } | ConvertTo-Json | Set-Content -Path $configPath -Encoding UTF8
}

$pythonExe = (Get-Command python -ErrorAction Stop).Source
$userId = "$env:USERDOMAIN\$env:USERNAME"
$hour, $minute = $AtTime.Split(":") | ForEach-Object { [int]$_ }
$startBoundary = (Get-Date -Hour $hour -Minute $minute -Second 0).ToString("yyyy-MM-ddTHH:mm:ss")

$esc = { param($s) [System.Security.SecurityElement]::Escape($s) }
$taskXml = @"
<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.3" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Description>Monthly export of Microsoft Total Rewards stock vesting schedule to Dividend Tracker.</Description>
  </RegistrationInfo>
  <Triggers>
    <CalendarTrigger>
      <StartBoundary>$(& $esc $startBoundary)</StartBoundary>
      <Enabled>true</Enabled>
      <ScheduleByMonth>
        <DaysOfMonth>
          <Day>$DayOfMonth</Day>
        </DaysOfMonth>
        <Months>
          <January /><February /><March /><April /><May /><June />
          <July /><August /><September /><October /><November /><December />
        </Months>
      </ScheduleByMonth>
    </CalendarTrigger>
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>$(& $esc $userId)</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>true</RunOnlyIfNetworkAvailable>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <ExecutionTimeLimit>PT10M</ExecutionTimeLimit>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>$(& $esc $pythonExe)</Command>
      <Arguments>&quot;$(& $esc $scriptPath)&quot;</Arguments>
      <WorkingDirectory>$(& $esc $repoRoot)</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"@

Register-ScheduledTask -TaskName $TaskName -Xml $taskXml -Force | Out-Null

Write-Host "Registered monthly scheduled task '$TaskName' (day $DayOfMonth of each month at $AtTime, StartWhenAvailable)."
if (-not (Test-Path $dpapiPath)) {
    Write-Host "Next step: run '.\tools\register_vesting_task.ps1 -Configure' once to store your worker SYNC_PASSPHRASE."
}
