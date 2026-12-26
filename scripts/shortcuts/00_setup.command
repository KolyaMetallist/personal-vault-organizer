#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/../.."

if [ ! -x .venv/bin/python ]; then
    python3 -m venv .venv
fi

echo "Installing the project and document-recognition dependencies into .venv..."
.venv/bin/python -m pip install -e ".[recognition]"

echo "Initializing config/config.local.yaml and the vault database..."
./bin/vault init

read -r -p "Press Enter to close..." _
