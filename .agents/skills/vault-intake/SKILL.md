---
name: vault-intake
description: Incrementally scan and re-plan new files that have shown up since the last scan (Downloads, 00_INBOX, 00_Inbox_Staging/from_gdrive_legacy). Use when the user says they have added or downloaded new files and wants them picked up.
---

Run this workflow with the `Bash` tool from the repository root:

1. Run `./bin/vault intake`, respecting the enabled setting of the configured AI
   provider. If the user explicitly requests AI on or off for this run, use `--ai`
   or `--no-ai` respectively. The AI classifier can send eligible filenames, paths,
   and text excerpts to the configured provider; `never_send_to_llm` items stay local.
   The command scans the inbox-like locations configured in `config/config.local.yaml`
   (by default `~/Downloads`, the vault's `00_INBOX`, and
   `00_Inbox_Staging/from_gdrive_legacy`), then re-runs `vault plan` against the
   refreshed index. It writes the index and reports but does not move, copy, or
   delete source files.
2. Summarize the output for the user in plain language: how many new/updated files
   were found, the refreshed `needs_llm` count, and how many AI classified when enabled.
3. If the user then wants those new files actually filed into the vault, point them to
   the `vault-apply` skill (or run it next) - `vault-intake` only refreshes the plan,
   it never applies it.
