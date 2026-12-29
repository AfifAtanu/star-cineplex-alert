# Installs Star Cineplex Alert: starts it hidden every time you log in to Windows, adds it
# to the Start menu and desktop, then opens it. Run it again any time; it replaces the old copy.
#   powershell -NoProfile -ExecutionPolicy Bypass -File .\install-startup.ps1
# Undo: Unregister-ScheduledTask -TaskName 'Star Cineplex Alert', then delete the two shortcuts.

$ErrorActionPreference = 'Stop'
$taskName = 'Star Cineplex Alert'
$dir = Split-Path -Parent $MyInvocation.MyCommand.Path
$script = Join-Path $dir 'cineplex_app.py'

function Find-Pythonw {
    # The python.exe in WindowsApps can be a placeholder that only opens the Store, so try each one.
    $found = @(Get-Command python.exe -All -ErrorAction SilentlyContinue | ForEach-Object { $_.Source })
    $found += @(Get-ChildItem "$env:LOCALAPPDATA\Programs\Python\Python3*\python.exe" -ErrorAction SilentlyContinue | ForEach-Object { $_.FullName })
    foreach ($python in $found) {
        $exe = $null
        try { $exe = & $python -c "import sys; print(sys.executable if sys.version_info >= (3, 11) else '')" } catch {}
        if ($LASTEXITCODE -eq 0 -and $exe) {
            $candidate = Join-Path (Split-Path $exe) 'pythonw.exe'
            if (Test-Path $candidate) { return $candidate }
        }
    }
}

$pythonw = Find-Pythonw
if (-not $pythonw) {
    if (-not (Get-Command winget.exe -ErrorAction SilentlyContinue)) {
        throw 'This needs Python 3.11 or newer. Install it from https://www.python.org/downloads/ and run this again.'
    }
    Write-Host 'Python is missing, so it will be installed first (from python.org, through Windows Package Manager).'
    winget install --exact --id Python.Python.3.13 --source winget --scope user
    $pythonw = Find-Pythonw
    if (-not $pythonw) { throw 'Python was not installed. Install it from https://www.python.org/downloads/ and run this again.' }
}

$config = Join-Path $dir 'config.toml'
if (-not (Test-Path $config)) { Copy-Item (Join-Path $dir 'config.example.toml') $config }

$user = "$env:USERDOMAIN\$env:USERNAME"
$action = New-ScheduledTaskAction -Execute $pythonw -Argument "`"$script`" --background" -WorkingDirectory $dir
$trigger = New-ScheduledTaskTrigger -AtLogOn -User $user
$settings = New-ScheduledTaskSettingsSet `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 3 -RestartInterval (New-TimeSpan -Minutes 1) `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries `
    -StartWhenAvailable -MultipleInstances IgnoreNew
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited

# Stop the copy that's running now, so the new one can take over.
if (Get-ScheduledTask -TaskName $taskName -ErrorAction SilentlyContinue) {
    Stop-ScheduledTask -TaskName $taskName
    Start-Sleep -Seconds 2
}
if (Get-NetTCPConnection -LocalAddress 127.0.0.1 -LocalPort 47815 -ErrorAction SilentlyContinue) {
    throw "Star Cineplex Alert is still running somewhere else. Press Ctrl+C in its window, or choose Quit in the app, then run this again."
}

Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger -Settings $settings `
    -Principal $principal -Description 'Alerts you when Star Cineplex tickets go on sale' -Force | Out-Null

$shell = New-Object -ComObject WScript.Shell
foreach ($folder in 'Programs', 'Desktop') {
    $link = $shell.CreateShortcut((Join-Path ([Environment]::GetFolderPath($folder)) "$taskName.lnk"))
    $link.TargetPath = $pythonw
    $link.Arguments = "`"$script`""
    $link.WorkingDirectory = $dir
    $link.IconLocation = Join-Path $dir 'app.ico'
    $link.Description = 'Choose which Star Cineplex tickets to be alerted about'
    $link.Save()
}

Start-ScheduledTask -TaskName $taskName
Start-Process -FilePath $pythonw -ArgumentList "`"$script`"" -WorkingDirectory $dir

Write-Host ""
Write-Host "$taskName is installed and opening now."
Write-Host "It starts by itself when you log in. Open the window from the Start menu or desktop."
Write-Host "Log file: $(Join-Path $dir 'cineplex_alert.log')"
