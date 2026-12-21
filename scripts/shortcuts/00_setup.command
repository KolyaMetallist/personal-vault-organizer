#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/../.."

echo "Installing Python dependencies (PyYAML) for the current user..."
python3 -m pip install --user -r requirements.txt

echo "Initializing config/config.local.yaml and the vault database..."
./bin/vault init

read -r -p "Press Enter to close..." _
