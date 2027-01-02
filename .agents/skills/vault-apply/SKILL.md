---
name: vault-apply
description: Lay the planned files out under the MyVault root. Always dry-runs first and only writes real files after the user explicitly confirms in the chat. Use when the user wants to apply, execute, or commit the current migration plan to disk.
---

Run this workflow with the `Bash` tool from the repository root:

1. Run `./bin/vault apply` **without** `--execute` (optionally with `--mode clone` or
   `--mode copy` if the user specified one). This is always a dry-run: it prints how
   many files it would apply, in what mode, how many duplicates it would skip, and how
   many bytes it would copy or clone - without writing anything under the vault root.
2. Show that dry-run summary to the user in plain language, and explicitly ask them to
   confirm before proceeding. For larger or sensitive batches, optionally run the
   read-only `safety-reviewer` agent first (passing `./bin/vault status --json`
   alongside `reports/plan/migration_plan.csv` and `reports/plan/needs_llm.json`).
   If anything in the summary or audit looks wrong (errors, a `BLOCKING` finding,
   an unexpectedly large file count, and so on), stop and raise it instead of asking
   to proceed.
3. Only after the user explicitly confirms in the chat, re-run the exact same command
   with `--execute` added (same `--mode` as the dry-run). This performs the real copy
   or APFS clone, preserving the original `birthtime`/`mtime`. It never deletes or
   moves an original file - it only copies or clones into the vault.
4. Summarize the real result (files applied, bytes written, any errors) in plain
   language.

Never add `--execute` on the first run, and never add it without an explicit
confirmation from the user in the current conversation - a prior run or an assumption
is not sufficient.
