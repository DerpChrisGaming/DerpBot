@echo off
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
  echo Run Setup.bat first.
  pause
  exit /b 1
)
set DERPBOT_RESTART_SUPPORTED=1
:run
.venv\Scripts\python.exe bot.py
if "%ERRORLEVEL%"=="75" (
  echo Restart requested. Starting DerpBot again...
  timeout /t 2 /nobreak >nul
  goto run
)
if errorlevel 1 echo Bot stopped with an error. See bot.log.
pause
