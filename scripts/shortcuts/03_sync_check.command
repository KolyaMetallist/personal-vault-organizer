#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/../.."

echo "Dry run only: showing what 'vault sync' would transfer to each backup"
echo "target (Google Drive, OneDrive, the external disk, the NAS)."
./bin/vault sync

echo ""
echo "Nothing was transferred. To actually sync, run this manually from a"
echo "terminal with --execute, e.g.:"
echo "  ./bin/vault sync --target gdrive --execute"

read -r -p "Press Enter to close..." _
