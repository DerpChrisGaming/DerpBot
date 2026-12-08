@echo off
cd /d "%~dp0"
where py >nul 2>&1
if errorlevel 1 (
  echo Install Python 3.11 or 3.12 from python.org first.
  pause
  exit /b 1
)
if not exist .venv\Scripts\python.exe py -3 -m venv .venv
if errorlevel 1 goto fail
.venv\Scripts\python.exe -m pip install -r requirements.txt
if errorlevel 1 goto fail
if not exist .env copy .env.example .env
notepad .env
echo Setup complete. Save and close Notepad, then run StartBot.bat.
pause
exit /b 0
:fail
echo Setup failed. Review the error above.
pause
exit /b 1
