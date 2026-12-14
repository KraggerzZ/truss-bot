#!/usr/bin/env bash
# One-command launcher for the Epic Games Free Game Bot.
# Creates a virtual environment on first run and installs dependencies.
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -f ".venv/bin/activate" ]; then
    echo "Setting up virtual environment..."
    python3 -m venv .venv
fi

# shellcheck disable=SC1091
source .venv/bin/activate

# Install/update dependencies (fast no-op when everything is already installed).
pip install -q -r requirements.txt

if [ ! -f ".env" ]; then
    echo "WARNING: .env not found. Copy '.env.example' to '.env' and set your DISCORD_TOKEN."
    echo "         (cp .env.example .env)"
fi

# Refuse to stack a second bot instance on top of a running one.
if pgrep -f "python[0-9.]*.*bot\.py" >/dev/null 2>&1; then
    echo "A bot instance is already running — not starting a second one."
    echo "To restart it: pkill -f 'python[0-9.]*.*bot.py' then run this script again."
    exit 1
fi

python3 bot.py
