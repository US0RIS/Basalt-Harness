#!/usr/bin/env sh
# Basalt Harness single-command setup (Linux/macOS): venv, pinned optional dependencies, config, diagnostics.
# Usage: ./install.sh [--minimal] [--no-browser]
#   --minimal     skip optional dependencies (the core needs only Python 3.11+ and the standard library)
#   --no-browser  skip "playwright install chromium"
set -e
cd "$(dirname "$0")"
MINIMAL=0; NOBROWSER=0
for a in "$@"; do
  case "$a" in --minimal) MINIMAL=1 ;; --no-browser) NOBROWSER=1 ;; esac
done
PY="${PYTHON:-python3}"
command -v "$PY" >/dev/null 2>&1 || { echo "Python 3.11+ is required (set PYTHON=/path/to/python3)"; exit 1; }
"$PY" -c 'import sys; sys.exit(0 if sys.version_info >= (3,11) else 1)' || { echo "Python 3.11 or newer is required"; exit 1; }
[ -x .venv/bin/python ] || "$PY" -m venv .venv
VPY=.venv/bin/python
"$VPY" -m pip install --upgrade pip
"$VPY" -m pip install -e .
if [ "$MINIMAL" = 0 ]; then
  "$VPY" -m pip install -r requirements.lock || {
    echo "WARNING: pinned optional dependencies failed; falling back to requirements-optional.txt"
    "$VPY" -m pip install -r requirements-optional.txt || echo "WARNING: optional dependencies not fully installed"; }
  [ "$NOBROWSER" = 1 ] || "$VPY" -m playwright install chromium || echo "WARNING: chromium not installed (browser tools disabled)"
fi
[ -f harness.json ] || cp harness.example.json harness.json
"$VPY" -m harness config check --file harness.json
"$VPY" -m harness doctor || true
echo
echo "Done. Edit harness.json (model tag, num_ctx), then: ./harness.sh probe ; ./harness.sh serve"
