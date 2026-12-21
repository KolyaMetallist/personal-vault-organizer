#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/../.."

echo "WARNING: this clones/copies files into your vault root (MyVault)."
echo "Original source files are never deleted, renamed, or moved - but this"
echo "step does write new files to disk, unlike scan/plan."
read -r -p "Proceed with './bin/vault apply --mode clone --execute'? [y/N] " confirm

if [[ "$confirm" == "y" || "$confirm" == "Y" ]]; then
    echo "Applying the migration plan..."
    ./bin/vault apply --mode clone --execute
    echo "Generating README.md files and 00_CATALOG_INDEX.html..."
    ./bin/vault docs
else
    echo "Cancelled. No files were changed."
fi

read -r -p "Press Enter to close..." _
