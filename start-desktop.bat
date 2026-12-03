@echo off
setlocal
cd /d "%~dp0"
where py >nul 2>nul
if %errorlevel%==0 (
  py -3 desktop\launcher.py
) else (
  python desktop\launcher.py
)
set "RC=%ERRORLEVEL%"
if not "%RC%"=="0" (
  echo Vibe Calling Desktop could not start. Check Python and install\requirements-desktop.txt.
  pause
)
endlocal & exit /b %RC%
