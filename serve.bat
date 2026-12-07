@echo off
REM Starts the authenticated harness server. First run prints an API key ONCE - copy it into Basalt.
REM Basalt (OpenAI-style): base URL http://127.0.0.1:8765/v1, API key = that key, model basalt-harness
REM Basalt (Ollama-style, cannot send keys): set "auth": {"mode": "local-trusted"} in harness.json, URL http://127.0.0.1:8765
cd /d "%~dp0"
if not exist harness.json copy harness.example.json harness.json >nul
python -m harness serve %*
pause
