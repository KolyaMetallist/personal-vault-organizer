#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/../.."

echo "Running a read-only audit of the legacy Google Drive..."
./bin/vault gdrive-audit

echo ""
echo "To include shared-with-me items or download unique files, run this"
echo "manually from a terminal instead:"
echo "  ./bin/vault gdrive-audit --include-shared --download-unique"

read -r -p "Press Enter to close..." _
