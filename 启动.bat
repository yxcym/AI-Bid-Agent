@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONIOENCODING=utf-8

REM ASCII-only wrapper: all Chinese messages live in run.ps1 (UTF-8 with BOM).
REM Keeping this .bat pure ASCII avoids cmd reading UTF-8 bytes as ANSI and
REM splitting multi-byte characters into broken commands.

REM start the browser 3 seconds later, then run the server in this window
start "" cmd /c "timeout /t 3 /nobreak >nul & start http://127.0.0.1:8000/"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0run.ps1"

echo.
pause
