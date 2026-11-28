@echo off
chcp 65001 >nul
cd /d "%~dp0"
title DeepSeek Chat Backup

echo ============================================
echo    DeepSeek Web Chat Backup
echo ============================================
echo.

where python >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python not found. Install Python 3 and add it to PATH.
    echo.
    pause
    exit /b 1
)

python -c "import websocket" >nul 2>&1
if errorlevel 1 (
    echo Installing dependency: websocket-client ...
    python -m pip install websocket-client -q
    echo.
)

python save_deepseek.py %*
set RC=%errorlevel%
echo.
if "%RC%"=="0" (
    echo Done.
) else (
    echo Exit code %RC%. Run again to resume.
)
pause
