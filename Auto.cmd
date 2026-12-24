@echo off
rem Models load on request again, and leave when a game starts.
cd /d "%~dp0"
python -m scuba_tank auto
if errorlevel 1 (pause & exit /b 1)
timeout /t 3 >nul 2>&1
exit /b 0
