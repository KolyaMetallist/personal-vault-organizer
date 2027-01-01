---
name: vault-scan
description: Run a read-only scan of the configured personal-vault-organizer sources and build the migration plan and reports. Use when the user wants to scan their files, refresh the file index, check for duplicates or File Bundling pairs, or see what `vault plan` would do before applying anything.
---

Run this workflow with the `Bash` tool from the repository root:

1. Run `./bin/vault scan` (add `--source <id>` only if the user names a specific
   source). This is a read-only walk of the sources configured in
   `config/config.local.yaml`: it hashes files (SHA-256 and MD5), reads
   `birthtime`/`mtime`, and detects File Bundling pairs. It does not touch any file
   under the vault root, and it does not touch any original file.
2. Run `./bin/vault plan --json` (or without `--json` for plain text), respecting
   the configured AI provider's enabled setting.
   If the user explicitly requests AI on or off for this run, use `--ai` or
   `--no-ai`. The classifier can send eligible filenames, paths and text excerpts
   to the configured provider; `never_send_to_llm` items stay local. This turns the
   refreshed index into `reports/plan/migration_plan.csv`, `reports/plan/needs_llm.json`,
   `reports/plan/taxonomy_diff.yaml`, and `reports/plan/excluded_media_report.csv`. This only
   writes report files; it does not move or copy anything into the vault.
3. Summarize both commands' output for the user in plain language: how many files were
   seen/new/updated, how many duplicates and bundles were found, how many files fell
   into the `needs_llm` tail and how many of those AI classified when enabled
   (and that the `doc-classifier` agent can help triage whatever is left), any
   warnings from the JSON output, and where the report files are. You can also pass
   `./bin/vault status --json` to `taxonomy-architect` or `safety-reviewer`.

Do not run `./bin/vault apply` from this skill - that is a separate step (the
`vault-apply` skill), and it must never run with `--execute` without the user's
explicit confirmation.
