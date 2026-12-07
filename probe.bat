@echo off
cd /d "%~dp0"
if not exist harness.json copy harness.example.json harness.json >nul
python -m harness probe
pause
