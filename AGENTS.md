# AGENTS.md

Cross-harness rules for any AI agent or coding assistant working in this repository,
regardless of which product is driving it (Claude Code, GitHub Copilot, Antigravity,
or any other). Harness-specific adapters (`CLAUDE.md`,
`.github/copilot-instructions.md`, `.claude/agents/*.md`, `.github/agents/*.agent.md`)
all defer to this file for the rules themselves.

Skills and agents have one source of truth under `.agents/`:

| What   | Canonical file                   | Antigravity       | GitHub Copilot                           | Claude Code                        |
| ------ | -------------------------------- | ----------------- | ---------------------------------------- | ---------------------------------- |
| Skills | `.agents/skills/<name>/SKILL.md` | reads it directly | reads it directly                        | `.claude/skills/<name>` symlink    |
| Agents | `.agents/agents/<name>.md`       | reads it directly | `.github/agents/<name>.agent.md` adapter | `.claude/agents/<name>.md` adapter |

Agent adapters only carry harness-specific frontmatter (tool permissions differ between
harnesses) and tell the agent to read the canonical file. Edit only the canonical files.
For backup workflows use [vault-sync](.agents/skills/vault-sync/SKILL.md).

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
- **Archive duplicates need complete proof.** An archive is a duplicate only when
  every regular payload member has an exact SHA-256 match to a separately indexed
  file outside that archive. Matching names or partial overlap are insufficient.
  Keep encrypted, unreadable, signed/protected, nested, or otherwise unverified
  archives. Preserve the source archive and all source files; report a fully verified
  in-vault copy as a removal candidate, and do not remove it without explicit
  confirmation and an index-aware missing-copy reconciliation.
- **Dry-run by default.** `vault apply` and `vault sync` only write to disk or transfer
  data over the network when the caller explicitly passes `--execute`.
- **File Bundling is unbreakable.** Files belonging to a cryptographically signed
  bundle (an `.asice` or archive-format `.adoc` container, or a `.p7s` file plus
  its base file) travel as a whole: never automatically renamed, never split across
  different target folders. Only a reviewed `signed-apply` with an explicit
  `suggested_file_name` may rename a member; it must keep the signature extension
  chain (e.g. `.pdf.asice`, `.pdf.p7s`) and the shared base name of the bundle. Plain-text AsciiDoc `.adoc` files are not signed containers.
  New scans also conservatively protect PDFs with visible signature markers and
  their same-stem DOCX partners. Marker detection does not validate signatures or
  prove that files without markers are unsigned; applied index flags change only
  through an explicit reviewed `signed-flags` update.
- **Secrets stay out of view.** Never print, log, or embed a secret value (API keys,
  Keychain output, auth headers). The configured AI provider reads its API key from
  macOS Keychain or an explicitly named environment variable; the secret is never hardcoded.
- **`never_send_to_llm` is absolute.** A file flagged `never_send_to_llm` must never
  reach `reports/plan/needs_llm.json` or any network call.
- **Layered recognition, configured AI for eligible files.** For files **not** flagged
  `never_send_to_llm` (including scans and PDFs), prefer the layered recognition
  pipeline (`./bin/vault content-review --recognize`): local Python/OCR
  extraction first (text layer, metadata, barcodes/QR, MRZ, perceptual hashing,
  Tesseract/RapidOCR/Apple Vision), then the enabled AI provider (vision + text) to classify
  and propose folder/name. Only escalate files flagged `needs_agent_review` (low
  confidence or DIAL error) to the coding assistant directly, to conserve assistant
  tokens. Never send `never_send_to_llm` files (recovery codes, keys, credentials)
  to DIAL or any external service.
- **Passport OCR reports require human review.** `passport-review` stores no OCR text
  and only proposes names. Verify issue years against identity pages and page labels
  against the scans before `passport-apply`; after an executed apply, use its
  `-applied.json` mapping and regenerated vault documentation as the current state.
- **Applied paths are authoritative.** `scan`, `plan`, and `intake` must not reset
  applied destinations or queue them again. Use the
  [content-review skill](.agents/skills/vault-content-review/SKILL.md) for reviewed name changes
  in other vault folders. Refresh exports from the index without reclassifying it.
- **Every fine-tuning goes through the index.** Agents and skills must never `mv`,
  rename or delete vault files directly. Renames, folder renames and moves to another
  folder are applied with `content-apply`/`passport-apply`, or with `signed-apply`
  for supported protected files, which update the index,
  record folder aliases and mark moved files `manual`. A later `plan` routes new files
  through renamed folders and, for a source folder whose applied files were all moved
  manually to one folder, into that folder (`learned`).
- **No real personal paths in this repository's own code.** Source code and tests use
  only generic, configurable paths (via `config/config.local.yaml`, which is
  machine-specific and git-ignored); any self-check or test uses
  `tempfile.TemporaryDirectory` and never touches a real home folder.
- **Normalized naming, bundle-safe.** A rule-matched ordinary document gets a
  deterministic `target_file_name` of `YYYY-MM-DD_ShortDescription.ext`
  (`scripts/core/naming.py`). The category is not repeated inside the name - the
  destination folder already carries it. The date prefers one written in the original
  file name (ISO, `DD.MM.YYYY`, and the bare 8-digit forms of both, each confirmed as
  a real calendar date and removed from the description so it is not written twice),
  falling back to the recorded `birthtime`/`mtime` and omitted entirely when neither
  is plausible - a year before 1995 is treated as a transfer artifact, not a date.
  Names are capped at 80 characters and 130 UTF-8 bytes (an eCryptfs share on the NAS
  target caps at 143) by cutting from the *middle*, keeping the tail, since version
  markers like `_v2` or `_Validation_Report` live at the end.
- **Meaningful names require evidence.** Across the vault, bare labels such as
  `заява2`, `шаблон`, scanner and camera identifiers are review candidates, not
  descriptions. Inspect content via local extraction and DIAL API (for files
  not flagged `never_send_to_llm`), escalating unclear files to the assistant or
  human review; propose a substantive name only when supported by the evidence.
  Leave uncertain files unchanged and list their paths for human review. Immutable
  signed names and inseparable bundles retain their existing safety protections.
- **Country grouping follows evidence.** Where a topic contains documents from
  different countries, use country subfolders when practical: `01_UA`, `02_BG`,
  `03_AT` for Ukraine, Bulgaria and Austria. Do not infer a country from an
  ambiguous filename or apply a broad routing override; keep uncertain items for
  review and preserve signed bundles and existing case boundaries.
- **A planned destination is unique and honest.** `plan` guarantees no two planned
  rows share a `target_rel_path` + `target_file_name`, appending a short digest of the
  source path where shortening made two names collide, so `reports/plan/migration_plan.csv`
  shows the name a file will actually get. `build_plan` re-checks this and refuses to
  write a report that breaks it.
- **Names that must survive verbatim.** A cryptographically signed bundle member is
  never automatically renamed, per the File Bundling rule above - including a compound extension
  such as `x.pdf.asice.zip` or `x.docx.p7s.signs.pdf`, where the signature is not the
  last segment. Neither is an opaque directory copied as one tree: a signed `.asice`
  container, or a DICOM study export, which its bundled viewer resolves through its own
  `DICOMDIR` index and which therefore must not be flattened into individual files.
  Such a name may exceed the length cap; breaking a signature is worse.
- Either way, the original source file itself is never touched: only the copy's name
  inside `MyVault/` is computed this way.

## CLI subcommands (`./bin/vault`)

| Subcommand                                                                          | Description                                                                                                                                                                                                                                                                                                                                             |
| ----------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `init`                                                                              | Checks the volume and free space, creates `_META/vault.db` and a `config/config.local.yaml` template.                                                                                                                                                                                                                                                   |
| `scan [--source ID]`                                                                | Read-only walk of configured sources: computes SHA-256 and MD5, extracts `birthtime`/`mtime`, detects File Bundling. A directory that is one opaque unit (`.asice` container, DICOM study export) is recorded as a single row and not descended into.                                                                                                   |
| `gdrive-audit [--include-shared] [--download-unique]`                               | Read-only audit of legacy Google Drive via `rclone`/Drive API; sorts files into 4 buckets and writes a CSV and HTML report.                                                                                                                                                                                                                             |
| `plan [--ai\|--no-ai]`                                                              | Applies rules and media filters, flags duplicates and `never_send_to_llm` files, and writes migration and classification reports. The configured AI provider can annotate eligible items.                                                                                                                                                               |
| `apply [--mode clone\|copy] [--execute]`                                            | Lays planned files out under the vault root, preserving macOS dates. Dry-run unless `--execute` is passed; never deletes or moves originals.                                                                                                                                                                                                            |
| `passport-review --folder RELATIVE_PATH --report PATH`                              | Uses local macOS OCR to write a private, review-only passport naming proposal. Omits opaque camera/scanner names, keeps meaningful source labels, and disambiguates duplicate proposals. Never includes OCR text or renames files; every proposal needs human verification.                                                                             |
| `passport-apply --report PATH [--execute]`                                          | Validates and applies a reviewed passport report to indexed vault copies only. Dry-run by default; checks report privacy, paths, hashes, and database records, updates the index, writes a private `-applied.json` path-mapping report, and regenerates README files and the catalog after execution. Source originals outside the vault are unchanged. |
| `content-review --folder RELATIVE_PATH --report PATH [--recognize] [--ai\|--no-ai]` | Creates a private manifest for reviewed semantic renames and moves. With `--recognize`, runs local extraction and, when enabled, AI vision classification for eligible files into a private `<report-stem>-recognition.json` (`0600`).                                                                                                                  |
| `content-apply --report PATH [--execute]`                                           | Validates and applies a reviewed content-review manifest to indexed vault copies only. Dry-run by default; updates the index, records folder aliases, and refreshes vault documentation.                                                                                                                                                                |
| `content-plan --report PATH --routes YAML [--recognition PATH] [--write]`           | Fills `suggested_folder`, `suggested_file_name` and `document_date` of a content-review manifest from declarative routes (`config/routes.example.yaml`); DOCX/PDF pairs share one name and collisions get `_2`. Prints the plan; `--write` rewrites the private report. Never moves files - run `content-apply` next.                                   |
| `content-review --report PATH --retry-ai`                                           | Re-runs AI one file at a time only for items with `dial_error` in the existing `<report-stem>-recognition.json` and rewrites it (`0600`); `--folder` and `--recognize` are not allowed.                                                                                                                                                                 |
| `signed-review --folder RELATIVE_PATH --report PATH [--include PATH ...]`           | Creates a private review of protected files, detected bundle partners and explicitly included case companions; case membership and destinations require human review.                                                                                                                                                                                   |
| `signed-apply --report PATH [--execute]`                                            | Moves reviewed protected files and optionally renames them via `suggested_file_name`, keeping the signature extension chain and the shared bundle base name. Dry-run by default; verifies paths, hashes, indexed bundles and collisions, and keeps a private recovery journal.                                                                          |
| `signed-flags --report PATH [--execute]`                                            | Strengthens applied protection flags from a verified `signed-review` inventory without moving files; dry-run by default.                                                                                                                                                                                                                                |
| `signed-recover --journal PATH [--execute]`                                         | Checks and reconciles a pending protected-file move journal after an interruption. Dry-run by default.                                                                                                                                                                                                                                                  |
| `folder-move --id ID --to RELATIVE_PATH [--name NAME] [--execute]`                  | Moves one applied directory record (DICOM set, unpacked `.asice`) as a whole. Dry-run by default; refuses symlinks inside, a size that differs from the index, and existing destinations; renames atomically, updates the index, writes a private journal and refreshes README files and the catalog.                                                   |
| `docs`                                                                              | Generates a `README.md` in each populated folder and the self-contained `00_CATALOG_INDEX.html`, and re-exports all `reports/` files from the index without reclassifying.                                                                                                                                                                              |
| `sync [--target NAME] [--execute]`                                                   | Uses targets configured in `config.local.yaml`; rclone entries may set `source_path`, `ignore_case`, and `exclude_rules`. Targets with a separate `source_path` are opt-in by default. Google Drive mirror sync can delete remote files absent locally.                                                                                                   |
| `gdrive-import --path DRIVE_PATH [--path ...] [--execute]`                         | Copies selected Google Drive folders or files into `<vault_root>/00_INBOX/gdrive_import_<date>` via `rclone`. Dry-run by default; never overwrites, verifies size and MD5 of binaries, gives exported Google Docs/Sheets their Drive date, and writes a private ledger. Drive originals are untouched.                                                  |
| `intake [--ai\|--no-ai] [--path FOLDER ...]`                                        | Incrementally scans inbox locations (or only the given folders) and re-plans, using the configured AI provider when enabled.                                                                                                                                                                                                                            |
| `set-date --path RELATIVE_PATH --date ISO [--execute]`                              | Sets the modification and creation date of one applied vault file and its index record, e.g. when an export lost the real document date. Dry-run by default.                                                                                                                                                                                             |
| `status`                                                                            | Prints a summary: totals, duplicates, bundles, `needs_llm` size, `gdrive-audit` status, free disk space.                                                                                                                                                                                                                                                |

`--dial`, `--no-dial`, and `--retry-dial` remain aliases for the corresponding
provider-neutral AI flags. Legacy `dial_api` settings remain supported;
`ai_api` takes precedence when both are present.

`duplicates --report PATH [--folder RELATIVE_PATH] [--perceptual] [--max-distance N]`
writes a private review of exact duplicate groups and, with `--perceptual`, of
similar-image clusters inside the vault. After review, `duplicates --report PATH
--execute` deletes only the listed `remove` paths after re-hashing them, never
signed or bundled files, and records content tombstones. Similar-image clusters
are deleted only where a reviewer filled `remove`.

`reconcile-missing --folder RELATIVE_PATH --report PATH` creates a private review
of already-missing indexed copies. After review, `reconcile-missing --report PATH
--execute` records content-based tombstones and refreshes index reports without
deleting files. It does not refresh the vault catalog or README files.

`source-coverage --source ID --report PATH [--rehash]` runs a read-only check of
every regular file under a source's enabled roots against the vault (by SHA-256),
writing a new private JSON report (`0600`) that classifies each file as
`in_vault`, `removed_from_vault` (tombstoned), `junk` (system/editor junk), or
`not_in_vault`, with per-folder summaries. It exits `0` only when there are no
read errors and no `not_in_vault` files.

`remove --path RELATIVE_PATH [--execute]` removes one applied vault copy and
records a content tombstone so later scans do not re-import it. Dry-run by
default; refuses paths outside the vault, `_META`, symlinks, directories, files
inside indexed directory units, unindexed files, source originals, signed or
bundled files, and SHA-256 mismatches. Refreshes README files, catalog, and
reports after `--execute`.

## The four agents

See `.agents/agents/*.md` for each agent's full role, inputs, outputs, and hard rules; this
section is a one-paragraph summary of each.

`taxonomy-architect` (`.agents/agents/taxonomy-architect.md`) reads aggregate statistics -
`reports/plan/taxonomy_diff.yaml`, `reports/plan/migration_plan.csv`, and `vault status` output -
together with the current `config/taxonomy.yaml` and `config/rules.yaml`, and proposes
refinements (a new subfolder, a new regex rule) as a written suggestion for a human to
apply by hand. It reasons from statistics and clusters, never from reading through
individual files.

`doc-classifier` (`.agents/agents/doc-classifier.md`) receives only the already-filtered tail
of `reports/plan/needs_llm.json` (file name, old path, and up to 1000 characters of
extracted text), with every `never_send_to_llm` file removed before it ever reaches
this agent. It replies with strict JSON only: `id`, `suggested_target_rel_path`,
`suggested_category`, `confidence`, and `rationale`. It is small and cheap enough to
run on inexpensive models.

`safety-reviewer` (`.agents/agents/safety-reviewer.md`) is a read-only auditor that checks
`reports/plan/migration_plan.csv` and the vault database before `vault apply` runs for
real: every signed bundle keeps all of its members mapped to the same target folder
and unrenamed, no `never_send_to_llm` file leaked into `needs_llm.json`, no
`never_sync_to_onedrive` file ended up somewhere that would sync to OneDrive, and the
plan would make sense to a non-programmer. It reports pass/fail findings and changes
nothing.

`catalog-curator` (`.agents/agents/catalog-curator.md`) reads the confirmed, already-applied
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

Agents must not replace a missing capability with a one-off script, raw Drive API
calls or direct database edits. If no `vault` command covers an import, move,
rename, delete, date change or index update, add the command with tests first and
then use it.
