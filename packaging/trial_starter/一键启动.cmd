@echo off
rem HASHI trial starter - one click. No admin, no system changes.
rem Everything is installed under %LOCALAPPDATA%\HashiTrial.
setlocal
chcp 65001 >nul
title HASHI trial
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0bootstrap.ps1" %*
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
  echo.
  echo Starter exited with code %RC%. Read the messages above for the failing step.
  echo Nothing on this PC was changed outside %%LOCALAPPDATA%%\HashiTrial.
  pause >nul
)
exit /b %RC%
