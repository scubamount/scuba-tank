@echo off
rem Takes the model off the card and keeps it off, until you run Auto.cmd.
cd /d "%~dp0"
python -m scuba_tank gaming
if errorlevel 1 (pause & exit /b 1)
timeout /t 3 >nul 2>&1
exit /b 0
