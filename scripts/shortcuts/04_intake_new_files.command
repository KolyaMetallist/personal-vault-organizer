#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/../.."

echo "Scanning inbox locations for new files and rebuilding the plan..."
./bin/vault intake

read -r -p "Press Enter to close..." _
