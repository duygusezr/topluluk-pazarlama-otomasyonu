#!/usr/bin/env sh
# Linux/macOS: tek komutla kurulum + başlatma
set -e
cd "$(dirname "$0")"
if [ ! -x .venv/bin/python ]; then
  python3 -m venv .venv
  .venv/bin/python -m pip install --quiet -r requirements.txt
fi
[ -f .env ] || cp .env.example .env
exec .venv/bin/python -m kpo
