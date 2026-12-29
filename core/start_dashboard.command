#!/bin/zsh
set -e

cd "$(dirname "$0")"
if [[ ! -x .venv/bin/python3 ]]; then
  echo "Dashboard cannot start: .venv/bin/python3 was not found."
  echo "Create the virtual environment and install requirements first."
  read "?Press Return to close..."
  exit 1
fi

(sleep 1; open "http://127.0.0.1:8765") &
exec .venv/bin/python3 -u dashboard_server.py
