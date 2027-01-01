#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/../.."

if command -v uv >/dev/null 2>&1; then
    echo "Installing the project and document-recognition dependencies with uv..."
    uv sync --extra recognition --extra dev
else
    if [ ! -x .venv/bin/python ]; then
        python3 -m venv .venv
    fi
    echo "Installing the project and document-recognition dependencies into .venv..."
    .venv/bin/python -m pip install -e ".[recognition]"
fi

echo "Initializing config/config.local.yaml and the vault database..."
./bin/vault init

read -r -p "Press Enter to close..." _
