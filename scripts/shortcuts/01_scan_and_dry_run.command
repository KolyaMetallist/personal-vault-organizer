#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/../.."

echo "Scanning configured sources (read-only, no files are changed)..."
./bin/vault scan

echo "Building the migration plan (dry-run, nothing is written to MyVault)..."
./bin/vault plan

echo ""
echo "Review these reports before running 02_apply_and_catalog.command:"
echo "  reports/migration_plan.csv"
echo "  reports/taxonomy_diff.yaml"

read -r -p "Press Enter to close..." _
