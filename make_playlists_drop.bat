@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
title make_playlists - drag and drop

if not exist "make_playlists.py" (
    echo [ERROR] make_playlists.py not found in this folder.
    echo Put this .bat in the same folder as make_playlists.py.
    pause
    exit /b 1
)
if not exist "client_secret.json" (
    echo [ERROR] client_secret.json not found in this folder.
    echo Put client_secret.json in the same folder first.
    pause
    exit /b 1
)

if exist ".venv\Scripts\python.exe" (
    set "PY=.venv\Scripts\python.exe"
) else (
    set "PY=python"
)

if "%~1"=="" (
    echo No file was dropped. Processing all .md files in this folder.
    echo.
    "%PY%" make_playlists.py search
    if errorlevel 1 goto :failed
    "%PY%" make_playlists.py create
    goto :done
)

:loop
if "%~1"=="" goto :done
if /i not "%~x1"==".md" (
    echo Skipping ^(not .md^): %~1
    shift
    goto :loop
)
if /i not "%~dp1"=="%~dp0" copy /y "%~1" "%~dp0%~nx1" >nul
echo.
echo ===== %~n1 =====
"%PY%" make_playlists.py search --only "%~n1"
if errorlevel 1 (
    echo [WARN] Search failed for %~n1. Create for this file is skipped.
    shift
    goto :loop
)
"%PY%" make_playlists.py create --only "%~n1"
shift
goto :loop

:done
echo.
echo Finished. Playlist URLs are shown above.
pause
exit /b 0

:failed
echo.
echo [ERROR] Stopped due to an error.
pause
exit /b 1
