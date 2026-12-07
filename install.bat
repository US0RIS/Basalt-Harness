@echo off
REM Basalt Harness single-command setup (Windows): venv, pinned optional dependencies, config, diagnostics.
REM Usage: install.bat [--minimal] [--no-browser]
REM   --minimal     skip optional dependencies (the core needs only Python 3.11+ and the standard library)
REM   --no-browser  skip "playwright install chromium"
cd /d "%~dp0"
set MINIMAL=0
set NOBROWSER=0
for %%A in (%*) do (
  if /I "%%A"=="--minimal" set MINIMAL=1
  if /I "%%A"=="--no-browser" set NOBROWSER=1
)
python --version >nul 2>&1 || (echo Python 3.11+ is required: https://www.python.org/downloads/ & pause & exit /b 1)
python -c "import sys; sys.exit(0 if sys.version_info >= (3,11) else 1)" || (echo Python 3.11 or newer is required. & pause & exit /b 1)
if not exist .venv\Scripts\python.exe python -m venv .venv || (echo Could not create .venv & pause & exit /b 1)
set VPY=.venv\Scripts\python.exe
"%VPY%" -m pip install --upgrade pip
"%VPY%" -m pip install -e . || (echo pip install failed & pause & exit /b 1)
if "%MINIMAL%"=="0" (
  "%VPY%" -m pip install -r requirements.lock
  if errorlevel 1 (
    echo WARNING: pinned optional dependencies failed; trying unpinned requirements-optional.txt
    "%VPY%" -m pip install -r requirements-optional.txt
  )
  if "%NOBROWSER%"=="0" "%VPY%" -m playwright install chromium
)
if not exist harness.json copy harness.example.json harness.json >nul
"%VPY%" -m harness config check --file harness.json
"%VPY%" -m harness doctor
echo.
echo Done. Edit harness.json (model tag, num_ctx), then run probe.bat and serve.bat.
echo (Commands run through the venv: .venv\Scripts\basalt-harness.exe ... or .venv\Scripts\python -m harness ...)
pause
