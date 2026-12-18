#!/usr/bin/env bash
set -euo pipefail

SOURCE_DIR="$(cd "$(dirname "$0")" && pwd)"
TARGET_DIR="${1:-/Volumes/Databases/Gynae Database/ag-project-gyne}"

if [ ! -d "$TARGET_DIR" ]; then
    echo "ERROR: Target LAN folder not found: $TARGET_DIR"
    echo "Mount smb://192.168.5.99/Databases in Finder (Cmd+K) first."
    exit 1
fi

echo "Syncing code from:"
echo "  $SOURCE_DIR"
echo "to LAN server:"
echo "  $TARGET_DIR"
echo "(Preserving server db.sqlite3*, media/, backups/, .env, .venv/, venv/, staticfiles/, and server launch scripts)"
echo

rsync -rt --no-perms --no-owner --no-group --itemize-changes \
    --exclude='db.sqlite3*' \
    --exclude='*.sqlite3' \
    --exclude='media/' \
    --exclude='backups/' \
    --exclude='.env' \
    --exclude='.env.*' \
    --exclude='.venv/' \
    --exclude='venv/' \
    --exclude='staticfiles/' \
    --exclude='__pycache__/' \
    --exclude='*.pyc' \
    --exclude='.idea/' \
    --exclude='.DS_Store' \
    --exclude='._*' \
    --exclude='start_lan_server.bat' \
    --exclude='start_lan_server.sh' \
    --exclude='caddy/' \
    --exclude='*.crt' \
    --exclude='deploy_to_lan.sh' \
    "$SOURCE_DIR/" "$TARGET_DIR/"

echo
echo "Done. Next on 192.168.5.99: stop and re-run start_lan_server.bat (or start_lan_server.sh)"
echo "so Waitress reloads the updated code and runs collectstatic."
