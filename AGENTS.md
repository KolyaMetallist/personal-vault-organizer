# AGENTS.md

Cross-harness rules for any AI agent or coding assistant working in this repository,
regardless of which product is driving it (Claude Code, GitHub Copilot, Antigravity,
or any other). Harness-specific adapters (`CLAUDE.md`,
`.github/copilot-instructions.md`, `.claude/agents/*.md`, `.github/agents/*.agent.md`)
all defer to this file for the rules themselves.

## What this repository is

`personal-vault-organizer` is a CLI tool, `./bin/vault`, that organizes one person's
scattered personal files - spread across several Macs, an external drive, Google
Drive, OneDrive, and a home NAS - into a single, versioned folder tree called
`MyVault/`. It follows a **Script-First, LLM-Second** strategy: about 80% of the work
is deterministic Python (scan, hash, dedup, bundle, classify, copy), and the remaining
20% is handled by four narrow, mostly read-only agents (see below). `vault apply` and
`vault sync` default to a dry-run and never delete or move an original file.

## Hard safety rules

- **Zero data loss.** No source/original file is ever deleted or moved. Nothing in this
  codebase calls `os.remove`, `os.unlink`, `shutil.rmtree`, or `shutil.move` on user
  data.
- **Dry-run by default.** `vault apply` and `vault sync` only write to disk or transfer
  data over the network when the caller explicitly passes `--execute`.
- **File Bundling is unbreakable.** Files belonging to a cryptographically signed
  bundle (an `.asice` container, or a `.p7s` file plus its base file) travel as a
  whole: never renamed, never split across different target folders.
- **Secrets stay out of view.** Never print, log, or embed a secret value (API keys,
  Keychain output, auth headers). The `DIAL_API_KEY` is read only from the macOS
  Keychain (`security find-generic-password -s DIAL_API_KEY -w`) and is never
  hardcoded.
- **`never_send_to_llm` is absolute.** A file flagged `never_send_to_llm` must never
  reach `reports/needs_llm.json` or any network call.
- **No real personal paths in this repository's own code.** Source code and tests use
  only generic, configurable paths (via `config/config.local.yaml`, which is
  machine-specific and git-ignored); any self-check or test uses
  `tempfile.TemporaryDirectory` and never touches a real home folder.
- **Normalized naming, bundle-safe.** A rule-matched ordinary document gets a
  deterministic `target_file_name` of `YYYY-MM-DD__Category__ShortDescription.ext`
  (`scripts/core/naming.py`); the date prefers a date found in the original file name,
  falling back to the recorded `birthtime`/`mtime`. Any file belonging to a
  cryptographically signed bundle keeps `target_file_name` identical to its original
  `file_name` - never renamed, per the File Bundling rule above. Either way, the
  original source file itself is never touched: only the copy's name inside
  `MyVault/` is computed this way.

## CLI subcommands (`./bin/vault`)

| Subcommand                                                  | Description                                                                                                                                                                                                                                                                           |
| ----------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `init`                                                      | Checks the volume and free space, creates `_META/vault.db` and a `config/config.local.yaml` template.                                                                                                                                                                                 |
| `scan [--source ID]`                                        | Read-only walk of configured sources: computes SHA-256 and MD5, extracts `birthtime`/`mtime`, detects File Bundling.                                                                                                                                                                  |
| `gdrive-audit [--include-shared] [--download-unique]`       | Read-only audit of legacy Google Drive via `rclone`/Drive API; sorts files into 4 buckets and writes a CSV and HTML report.                                                                                                                                                           |
| `plan`                                                      | Applies `rules.yaml` and `media_filter.yaml`, flags duplicates and `never_send_to_llm` files, writes `reports/migration_plan.csv`, `reports/needs_llm.json` (optionally pre-annotated by the DIAL batch classifier when `dial_api.enabled` is set), and `reports/taxonomy_diff.yaml`. |
| `apply [--mode clone\|copy] [--execute]`                    | Lays planned files out under the vault root, preserving macOS dates. Dry-run unless `--execute` is passed; never deletes or moves originals.                                                                                                                                          |
| `docs`                                                      | Generates a `README.md` in each populated folder and the self-contained `00_CATALOG_INDEX.html`.                                                                                                                                                                                      |
| `sync [--target gdrive\|onedrive\|ext250\|nas] [--execute]` | Dry-run by default wrapper around `rsync`/`rclone` to back up the vault to one target.                                                                                                                                                                                                |
| `intake`                                                    | Incrementally scans inbox-like locations (Downloads, `00_INBOX`, `00_Inbox_Staging/from_gdrive_legacy`) and re-plans via the same `plan` step, including the optional DIAL batch classifier when `dial_api.enabled` is set.                                                           |
| `status`                                                    | Prints a summary: totals, duplicates, bundles, `needs_llm` size, `gdrive-audit` status, free disk space.                                                                                                                                                                              |

## The four agents

See `agents/*.md` for each agent's full role, inputs, outputs, and hard rules; this
section is a one-paragraph summary of each.

`taxonomy-architect` (`agents/taxonomy-architect.md`) reads aggregate statistics -
`reports/taxonomy_diff.yaml`, `reports/migration_plan.csv`, and `vault status` output -
together with the current `config/taxonomy.yaml` and `config/rules.yaml`, and proposes
refinements (a new subfolder, a new regex rule) as a written suggestion for a human to
apply by hand. It reasons from statistics and clusters, never from reading through
individual files.

`doc-classifier` (`agents/doc-classifier.md`) receives only the already-filtered tail
of `reports/needs_llm.json` (file name, old path, and up to 1000 characters of
extracted text), with every `never_send_to_llm` file removed before it ever reaches
this agent. It replies with strict JSON only: `id`, `suggested_target_rel_path`,
`suggested_category`, `confidence`, and `rationale`. It is small and cheap enough to
run on inexpensive models.

`safety-reviewer` (`agents/safety-reviewer.md`) is a read-only auditor that checks
`reports/migration_plan.csv` and the vault database before `vault apply` runs for
real: every signed bundle keeps all of its members mapped to the same target folder
and unrenamed, no `never_send_to_llm` file leaked into `needs_llm.json`, no
`never_sync_to_onedrive` file ended up somewhere that would sync to OneDrive, and the
plan would make sense to a non-programmer. It reports pass/fail findings and changes
nothing.

`catalog-curator` (`agents/catalog-curator.md`) reads the confirmed, already-applied
database rows for one target folder at a time and writes improved, human-friendly
description text. It is the one exception to "agents never touch files": it may edit
the already-generated `README.md` files that `scripts/core/catalog.py` created under
the vault root, purely to improve wording - never an original source file, never
anything inside this repository, and never a move, rename, or delete of anything.

## Closing rule

Never scan or modify a real personal folder without an explicit `vault` command, and
never use this repository to run ad hoc destructive filesystem operations - every
filesystem write goes through `./bin/vault`, defaults to dry-run where the command
supports it, and never touches an original file.
