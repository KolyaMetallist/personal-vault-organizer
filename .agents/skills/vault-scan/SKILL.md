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
2. Before running `plan`, ask the user a plain yes/no question: should this run also
   try the optional DIAL batch classifier for the `needs_llm` tail (it only suggests a
   destination folder for files that could not be classified by rules; it changes
   nothing on disk, and if DIAL is not configured or unreachable, `plan` logs that and
   continues normally either way)? Default to "no" if the user does not have a clear
   preference. Run `./bin/vault plan --dial` if they say yes, or `./bin/vault plan
   --no-dial` if they say no - always pass one of the two explicitly here rather than
   omitting the flag, so this run does not silently fall back to whatever
   `dial_api.enabled` happens to be set to in `config.local.yaml`. This turns the
   refreshed index into `reports/plan/migration_plan.csv`, `reports/plan/needs_llm.json`,
   `reports/plan/taxonomy_diff.yaml`, and `reports/plan/excluded_media_report.csv`. This only
   writes report files; it does not move or copy anything into the vault.
3. Summarize both commands' output for the user in plain language: how many files were
   seen/new/updated, how many duplicates and bundles were found, how many files fell
   into the `needs_llm` tail and how many of those DIAL classified when `--dial` was
   used (and that the `doc-classifier` agent can help triage whatever is left), and
   where the report files are.

Do not run `./bin/vault apply` from this skill - that is a separate step (the
`vault-apply` skill), and it must never run with `--execute` without the user's
explicit confirmation.
