#!/usr/bin/env sh
# Usage: ./harness.sh serve | chat | probe | doctor | run "task" | resume <id> | jobs ... | eval | bench-context | sandbox | hw
cd "$(dirname "$0")"
[ -f harness.json ] || cp harness.example.json harness.json
if [ -x .venv/bin/python ]; then PY=.venv/bin/python; else PY=python3; fi
exec "$PY" -m harness "$@"
