@echo off
rem fpl2md - drag & drop .fpl files onto this .bat
setlocal
set "DIR=%~dp0"
where py >nul 2>nul && (py -3 "%DIR%fpl2md.py" %*) || (python "%DIR%fpl2md.py" %*)
echo.
pause
