@echo off
chcp 65001 >nul
setlocal
title Edge Debug Mode

set "REAL=%LOCALAPPDATA%\Microsoft\Edge\User Data"
set "LINK=%LOCALAPPDATA%\EdgeCdpLink"
set "EDGE=C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
if not exist "%EDGE%" set "EDGE=C:\Program Files\Microsoft\Edge\Application\msedge.exe"

if not exist "%EDGE%" (
    echo [ERROR] msedge.exe not found.
    pause
    exit /b 1
)

if not exist "%REAL%" (
    echo [ERROR] Edge user data dir not found: %REAL%
    pause
    exit /b 1
)

if not exist "%LINK%" (
    mklink /J "%LINK%" "%REAL%" >nul
    if errorlevel 1 (
        echo [ERROR] Failed to create junction.
        pause
        exit /b 1
    )
)

start "" "%EDGE%" --remote-debugging-port=9222 --user-data-dir="%LINK%" --profile-directory=Default
exit /b 0
