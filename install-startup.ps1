# Makes the Star Cineplex alert bot start hidden every time you log in to Windows,
# then starts it right away. Run it again any time; it replaces the old task.
#   powershell -NoProfile -ExecutionPolicy Bypass -File .\install-startup.ps1
# Undo: Unregister-ScheduledTask -TaskName 'Star Cineplex Alert'

$ErrorActionPreference = 'Stop'
$taskName = 'Star Cineplex Alert'
$dir = Split-Path -Parent $MyInvocation.MyCommand.Path
$script = Join-Path $dir 'cineplex_alert.py'

$pythonw = (Get-Command pythonw.exe -ErrorAction SilentlyContinue).Source
if (-not $pythonw) {
    $python = (Get-Command python.exe -ErrorAction Stop).Source
    $pythonw = Join-Path (Split-Path $python) 'pythonw.exe'
}
if (-not (Test-Path $pythonw)) { throw "pythonw.exe not found next to python.exe" }

$user = "$env:USERDOMAIN\$env:USERNAME"
$action = New-ScheduledTaskAction -Execute $pythonw -Argument "`"$script`"" -WorkingDirectory $dir
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$settings = New-ScheduledTaskSettingsSet `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings `
    -Principal $principal -Description 'Alerts you when Star Cineplex tickets go on sale' -Force | Out-Null
Start-ScheduledTask -TaskName $taskName
Start-Sleep -Seconds 5

$task = Get-ScheduledTask -TaskName $taskName
$info = $task | Get-ScheduledTaskInfo
Write-Host ""
Write-Host "Task '$taskName' installed. State: $($task.State). Last result: $($info.LastTaskResult)"
Write-Host "Runs at logon: $pythonw `"$script`""
Write-Host "Log file: $(Join-Path $dir 'cineplex_alert.log')"
