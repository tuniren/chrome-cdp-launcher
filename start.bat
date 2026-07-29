@echo off
setlocal
cd /d "%~dp0"
where py >nul 2>nul
if %errorlevel% equ 0 (
  py -3 chrome_remote.py %*
) else (
  python chrome_remote.py %*
)
if errorlevel 1 pause
