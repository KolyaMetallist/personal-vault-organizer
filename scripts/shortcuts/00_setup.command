#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/../.."

if python3 -c "import sys; raise SystemExit(0 if sys.prefix == sys.base_prefix else 1)"; then
    echo "Installing Python dependencies (PyYAML) for the current user..."
    python3 -m pip install --user -r requirements.txt
else
    echo "Installing Python dependencies (PyYAML) into the active virtual environment..."
    python3 -m pip install -r requirements.txt
fi

echo "Initializing config/config.local.yaml and the vault database..."
./bin/vault init

read -r -p "Press Enter to close..." _
