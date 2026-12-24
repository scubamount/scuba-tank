@echo off
rem Runs the server in this window. Close the window to stop it.
title Scuba Tank
cd /d "%~dp0"
python -m scuba_tank serve
if errorlevel 1 pause
