---
name: vault-intake
description: Incrementally scan and re-plan new files that have shown up since the last scan (Downloads, 00_INBOX, 00_Inbox_Staging/from_gdrive_legacy). Use when the user says they have added or downloaded new files and wants them picked up.
---

Run this workflow with the `Bash` tool from the repository root:

1. Before running `intake`, ask the user a plain yes/no question: should the re-plan
   step also try the optional DIAL batch classifier for the `needs_llm` tail (it only
   suggests a destination folder for files that could not be classified by rules; it
   changes nothing on disk, and if DIAL is not configured or unreachable, the command
   logs that and continues normally either way)? Default to "no" if the user does not
   have a clear preference. Run `./bin/vault intake --dial` if they say yes, or
   `./bin/vault intake --no-dial` if they say no - always pass one of the two
   explicitly here rather than omitting the flag, so this run does not silently fall
   back to whatever `dial_api.enabled` happens to be set to in `config.local.yaml`.
   This read-only-scans the inbox-like locations configured in `config/config.local.yaml`
   (by default `~/Downloads`, the vault's `00_INBOX`, and
   `00_Inbox_Staging/from_gdrive_legacy`), then re-runs `vault plan` against the
   refreshed index. It does not move, copy, or delete anything.
2. Summarize the output for the user in plain language: how many new/updated files
   were found, the refreshed `needs_llm` count, and how many of those DIAL classified
   when `--dial` was used.
3. If the user then wants those new files actually filed into the vault, point them to
   the `vault-apply` skill (or run it next) - `vault-intake` only refreshes the plan,
   it never applies it.
