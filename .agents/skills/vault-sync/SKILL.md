---
name: vault-sync
description: Preview and, after explicit confirmation, back up MyVault to a configured Google Drive, OneDrive, external disk, or NAS target.
---

Run this workflow from the repository root:

1. Determine the requested target: `gdrive`, `onedrive`, `ext250`, or `nas`.
   If it is unclear, ask the user. Do not run all targets implicitly.
2. Check the target configuration and the resolved destination. For `ext250`,
   verify that the configured path is the intended mounted disk, not just an
   existing directory. For cloud or NAS targets, verify that the destination
   and transfer of the vault's contents are authorized. Do not expose secrets.
   Google Drive does not apply the OneDrive exclusions; OneDrive uses configured
   security exclusions. Stop if the target or its protections are unclear.
3. Run `./bin/vault sync --target <target>` without `--execute`. Inspect its
   result and `reports/sync_logs/<target>.log`: skipped targets, errors and
   nonzero exit codes are not successful previews. Check the actual command
   and destination. For Google Drive and OneDrive, inspect the proposed
   transfers and deletions: `rclone sync` can delete destination files absent
   locally. For `ext250` and `nas`, the `rsync` command does not mirror
   deletions. If the preview or log does not provide enough detail to establish
   the impact, stop and investigate before asking for confirmation; never
   interpret a reported count of zero as proof that no changes are needed.
4. Summarize the target, transfers, deletions, exclusions, warnings and any
   uncertainty. For sensitive targets or unclear exclusions, optionally run the
   read-only `safety-reviewer` agent with the preview log and sanitized target
   settings (never secrets) before proceeding. Obtain explicit confirmation in the
   current conversation before executing. If the preview or audit looks wrong, stop
   instead.
5. After confirmation, run `./bin/vault sync --target <target> --execute`.
   Check its result and log for errors or skipped targets. Then run the same
   target's dry-run again and inspect its log for outstanding changes. Report
   the outcome and any differences or limitations; do not claim a verified
   backup if verification failed.

Never execute a sync merely because a previous run or another target was
confirmed. Never delete or move source files as part of this workflow.
