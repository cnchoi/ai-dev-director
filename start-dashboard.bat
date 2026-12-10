@echo off
chcp 65001 >nul
cd /d "D:\projects\ai-dev-director"
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "D:\projects\ai-dev-director\start-companion.ps1"
if errorlevel 1 (
    echo.
    echo [Error] Failed to start AI DEV DIRECTOR.
    pause
    exit /b 1
)
for /f "delims=" %%U in ('python companion_server.py --login-url') do set "LOGIN_URL=%%U"
if defined LOGIN_URL (
    start "" "%LOGIN_URL%"
) else (
    start "" "http://127.0.0.1:8081"
)
exit /b 0
