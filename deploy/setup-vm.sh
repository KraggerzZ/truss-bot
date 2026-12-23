#!/usr/bin/env bash
# One-shot setup for Truss Bot on a fresh Ubuntu/Debian VM (e.g. GCP e2-micro).
#
# Usage (ssh into the VM, as a sudo-capable user):
#   git clone https://github.com/KraggerzZ/truss-bot.git && cd truss-bot
#   bash deploy/setup-vm.sh
#
# Idempotent: safe to re-run after edits (refreshes deps, rewrites the unit).
set -euo pipefail

REPO_URL="https://github.com/KraggerzZ/truss-bot.git"

# The user the bot runs as (the invoking user, even when run under sudo).
RUN_USER="${SUDO_USER:-$(id -un)}"
RUN_HOME="$(getent passwd "$RUN_USER" | cut -d: -f6)"

# Target directory: this checkout when run from inside the repo, else ~/truss-bot.
SELF_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
if [ -d "$SELF_DIR/.git" ]; then
    TARGET_DIR="$SELF_DIR"
else
    TARGET_DIR="${TRUSS_DIR:-$RUN_HOME/truss-bot}"
fi

echo ">> Installing system packages (python3-venv, ffmpeg, git)..."
sudo apt-get update -qq
sudo apt-get install -y -qq python3-venv ffmpeg git

if [ ! -d "$TARGET_DIR/.git" ]; then
    echo ">> Cloning $REPO_URL into $TARGET_DIR..."
    git clone "$REPO_URL" "$TARGET_DIR"
fi
cd "$TARGET_DIR"

# .env: keep an existing one, otherwise seed from the example.
if [ ! -f .env ]; then
    cp .env.example .env
    echo ">> Created .env from .env.example — put your keys in:"
    echo "   $TARGET_DIR/.env"
fi

echo ">> Creating venv and installing dependencies..."
python3 -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements.txt

# System-level unit so the bot survives reboots and logouts, running as $RUN_USER.
echo ">> Writing /etc/systemd/system/truss-bot.service..."
sudo tee /etc/systemd/system/truss-bot.service >/dev/null <<EOF
[Unit]
Description=Truss Bot (Epic Games free games + music)
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User=$RUN_USER
WorkingDirectory=$TARGET_DIR
ExecStart=$TARGET_DIR/.venv/bin/python $TARGET_DIR/bot.py
Restart=on-failure
RestartSec=5
StandardOutput=append:$TARGET_DIR/bot.log
StandardError=append:$TARGET_DIR/bot.log

[Install]
WantedBy=multi-user.target
EOF

sudo systemctl daemon-reload
sudo systemctl enable truss-bot.service

if grep -q 'your-bot-token-here' .env; then
    echo ">> .env still has the placeholder token — fill it in (or scp yours over),"
    echo "   then start the bot:"
    echo "   sudo systemctl start truss-bot"
else
    sudo systemctl restart truss-bot.service
    echo ">> Done. Bot status:"
    systemctl --no-pager status truss-bot.service | head -n 6
    echo ">> Logs: tail -f $TARGET_DIR/bot.log   (or: journalctl -u truss-bot -f)"
fi