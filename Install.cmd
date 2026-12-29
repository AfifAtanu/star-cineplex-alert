@echo off
rem Double-click to install Star Cineplex Alert on this PC.
if not exist "%~dp0install-startup.ps1" (
  echo Extract the ZIP first: right-click it, choose Extract All, then open Install.cmd in the new folder.
  pause
  exit /b 1
)
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0install-startup.ps1"
pause
