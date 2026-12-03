# Registers the JobHunterNightly scheduled task (at logon, runs at most once per day) and disables (never deletes)
# the old outreach tasks. Run once:  powershell -NoProfile -ExecutionPolicy Bypass -File setup_hunter.ps1
$ErrorActionPreference = 'Stop'
$root = Split-Path -Parent $MyInvocation.MyCommand.Path
$bat  = Join-Path $root 'run_hunter_nightly.bat'
if (-not (Test-Path $bat)) { throw "missing $bat" }

$action   = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument "/c `"$bat`"" -WorkingDirectory $root
$trigger  = New-ScheduledTaskTrigger -AtLogOn -User "$env:USERDOMAIN\$env:USERNAME"
$trigger.Delay = 'PT3M'
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Hours 3) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName 'JobHunterNightly' -Action $action -Trigger $trigger -Settings $settings `
    -Description 'Job Hunter: once per day at logon - discovery, scoring, tailoring, drafts. Nothing is sent or submitted without approval.' -Force | Out-Null
Write-Host "[CHANGED] JobHunterNightly registered: at logon (+3 min), once per day -> $bat"

$old = Get-ScheduledTask | Where-Object {
    $_.TaskName -eq 'StartupOutreachDaily' -or
    ($_.Actions | Where-Object { "$($_.Execute) $($_.Arguments)" -match 'run_daily_cron\.bat' })
}
foreach ($t in $old) {
    if ($t.State -ne 'Disabled') {
        Disable-ScheduledTask -TaskName $t.TaskName -TaskPath $t.TaskPath | Out-Null
        Write-Host "[CHANGED] disabled (not deleted): $($t.TaskPath)$($t.TaskName)"
    } else {
        Write-Host "[OK] already disabled: $($t.TaskPath)$($t.TaskName)"
    }
}
if (-not $old) { Write-Host '[OK] no old outreach tasks found' }
Get-ScheduledTask -TaskName 'JobHunterNightly' | Select-Object TaskName, State | Format-Table -AutoSize
