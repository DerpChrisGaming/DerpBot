@echo off
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
  echo Run Setup.bat first.
  pause
  exit /b 1
)
.venv\Scripts\python.exe bot.py
if errorlevel 1 echo Bot stopped with an error. See bot.log.
pause
