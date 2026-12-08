@echo off
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
  echo Run Setup.bat first.
  pause
  exit /b 1
)
.venv\Scripts\python.exe -m pip install -r requirements.txt
if errorlevel 1 (
  echo Dependency update failed. Do not start the bot until this is resolved.
  pause
  exit /b 1
)
echo Dependencies updated. Run StartBot.bat to start DerpBot.
pause
