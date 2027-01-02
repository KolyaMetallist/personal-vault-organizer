# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- `--json` machine-readable output flag on `vault plan` and `vault status` for harness/agent integrations.
- Layered package layout under `scripts/core/`: `domain/` (pure `StrEnum` types, Pydantic v2 schemas, naming, and classification), `infra/` (`fs_safe`, `db` repository and transaction helpers, `common`, `ai/` clients), `services/` (use-case workflows), and `cli/` (`parser`, `commands`, `__init__`), while preserving backward-compatible alias shims at the legacy `scripts/core/*.py` paths.
- Pydantic v2 validation schemas (`scripts/core/domain/schemas.py`) for `config.local.yaml` (`VaultConfig`), `rules.yaml`, `media_filter.yaml`, `routes/*.yaml`, review/recovery JSON reports, discriminated `sync_targets`, and AI batch suggestions.
- Typed `VaultConfigInput` (`VaultConfig | dict[str, Any]`) support across public infra, AI, CLI, and service signatures, plus `common.load_vault_config()` and `common.ensure_config_dict()`.
- Extracted the former `plan._self_check()` into `tests/test_plan_self_check.py`.
- Added `uv.lock`, Ruff configuration (`[tool.ruff]`) in `pyproject.toml`, and `uv` support in `scripts/shortcuts/00_setup.command`.

### Changed
- Raised supported Python range from `>=3.11,<3.14` to `>=3.11,<3.15` (Python 3.14 verified across all direct and recognition dependencies; Python 3.15 remains blocked by `onnxruntime`).
- Replaced scattered `os.open` (`0600`), Unicode `_nfc`, and relative-path/symlink checks with `scripts/core/infra/fs_safe.py` (using `O_NOFOLLOW`, `O_EXCL`, and atomic replacement).
- Consolidated direct SQL queries into `scripts/core/infra/db.py` with column allowlisting in `update_fields` and a `transaction()` context manager (keeping explicit commit-outside-rollback handling in `signed_move.py`).
- Decomposed `passport_review.apply_review` and `signed_move.apply_review` into focused validation, planning, and execution helpers; moved `run_content_recognition` out of `cli` into `services/recognize.py` and extracted `_refresh_vault_docs` in `cli/commands.py`.
- Introduced `match`/`case` dispatch in `ai_provider`, `plan`, `recognize`, and `sync`, and converted the OCR fallback cascade in `recognize.py` into an ordered stage loop.
- Updated `README.md` badges (Python `3.11–3.14`, `uv`, `Ruff`, `pytest`, `Pydantic`), project structure tree, testing instructions, and `CONTRIBUTING.md`.
- Replaced remaining `print()` calls in `scripts/core/services/` (`plan`, `gdrive_audit`) and `scripts/core/infra/ai/dial_usage.py` with structured `warnings` fields and `logging`, emitting warnings in `cli/commands.py`.
- Refreshed all four canonical agent definitions under `.agents/agents/` (plus `.claude/agents/` and `.github/agents/` adapter descriptions) and updated `vault-scan`, `vault-apply`, and `vault-sync` skills to reflect current protections, `ClassificationSuggestion`, `folder_aliases`/`learned` routes, README marker safety, `--json` output, and optional `safety-reviewer` pre-flight audits.

### Fixed
- Reject `content-apply` when eligible files were added to or removed from a folder that the review keeps in place.
- Read private manifests without following symlinks in their paths, and require `0600` permissions when applying a missing-file review.
- Validate legacy Drive download and export destinations, including native export sidecars, before writing or setting timestamps.
- Keep the SQLite index, migration copies, and generated documentation inside the vault by validating paths and rejecting symlinked destinations.
- Limit Drive imports to validated listing entries and reject symlinked inbox paths before copying or verifying files.
- Write `needs_llm.json` atomically with private `0600` permissions and refuse symlinked report paths.
- Print `vault plan` DIAL warnings once through the CLI instead of also logging them to stderr, keeping `--json` stderr clean.
- Read `content-plan` review and recognition reports only as private `0600` files without symlinks, and reject route folders that escape the vault or use hidden/reserved segments.
- Keep AI batch suggestions only when their strict integer IDs match the requested items one-to-one.
- `remove --execute` and `duplicates --execute` hide files first and delete them only after the index commits, restoring them if the index update fails.
- Match index records stored at the vault root (`target_rel_path: "."`) in `remove` and `duplicates`, so root-level protected files and directory units keep their index checks.
- `set-date` rejects paths with symlinked parent directories, including links that point back into the vault.
- Validate the nested group and cluster fields of `duplicates` reports, so malformed reviewed reports are rejected instead of raising a traceback.
- Route `renames` descriptions must be a single visible name component, so `content-plan` can no longer emit path-traversing names.
- `set-date --execute` restores the previous file timestamps when the index update fails.
- `gdrive-audit` writes its CSV and HTML reports atomically without following symlinks.
- Emptied-folder cleanup after a passport/content apply refuses symlinked former parents and symlinked README files.
- `apply` refuses opaque folder bundles that contain symlinks and never follows links while copying them.
- Plan CSV/YAML reports and sync logs are written atomically without following symlinks; `needs_content_review.csv` stays `0600`.
- Validate recognition options, classification rules, and media filters before use, and report malformed configuration at the CLI.
- Verify recognized and retried files against the current vault index and review manifest; AI retries also recheck `never_send_to_llm`.
- Keep passport-review errors visible without applying those entries or moving them as part of a folder rename.
- Removed cross-module accesses to private `ai_provider` symbols from `dial_api` and `dial_usage`.
- Added `.ruff_cache/` to `.gitignore`.

## [0.4.2] - 2026-12-30

### Added
- `source-coverage --source ID --report PATH [--rehash]` performs a read-only SHA-256 check of every regular file under a source's enabled roots against the vault, classifying files as `in_vault`, `removed_from_vault`, `junk`, or `not_in_vault` in a private JSON report (`0600`).
- `gdrive-import` selectively copies Google Drive files or folders into `00_INBOX` via `rclone` (dry-run by default, verifying size and MD5).
- `set-date` updates modification/creation dates of an applied vault copy and its index record (dry-run by default).
- Scoped scanning with `scan --path`.

### Changed
- Sync targets are configuration-driven in `config.local.yaml` (including `source_path`, `ignore_case`, `exclude_rules`, and opt-in `include_in_all: false` entries).
- Encrypted `rclone.conf` passwords can be read from macOS Keychain.
- Updated root `README.md` badges: social-style GitHub stars badge and an AI agents & skills badge.

### Fixed
- Made `SystemJunkFilterTests.test_configured_appledouble_filter_excludes_only_the_sidecar` self-contained so it passes in CI without a local `config/rules.yaml`.

## [0.4.1] - 2026-12-27

### Fixed
- Planning now marks a re-imported directory record (for example a DICOM export) as `duplicate` when an identical tree is already applied in the vault, so `apply` no longer tries to copy it again. Trees are compared by relative path and file content, ignoring OS metadata files.

## [0.4.0] - 2026-12-27

### Added
- Added provider-neutral `--ai`, `--no-ai`, and `--retry-ai` CLI flags, retaining the existing DIAL flags as aliases.
- Added the cross-harness `vault-sync` skill with target checks, a dry-run, explicit confirmation, and post-sync verification.

### Changed
- AI-related skills now respect the configured provider and its enabled setting; the example configuration uses `ai_api` with AI disabled until configured.
- Documented the intake, catalog, backup, and selected Google Drive folder workflows, and aligned Markdown tables.

### Fixed
- AI CLI overrides now update the active `ai_api` configuration rather than being ignored when it is present.

## [0.3.3] - 2026-12-27

### Fixed
- `sync --target ext250` compares file contents and does not preserve POSIX permission bits, avoiding repeat transfers on filesystems such as ExFAT.

### Documentation
- Documented `ext250` sync behavior in `docs/usage.md` and the CLI reference.

## [0.3.2] - 2026-12-27

### Fixed
- `plan` deduplication prefers a copy that the media/junk filters keep over an earlier excluded copy of the same content (for example a file in `Downloads` also dropped into `00_INBOX`), and re-plans a copy left as `duplicate` when it becomes canonical.
- `content-review`/`content-apply` refuse only a vault file that is its own source original; a copy whose original sits in the in-vault `00_INBOX` can now be renamed or moved out of `99_QUARANTINE_AND_REVIEW`.

## [0.3.1] - 2026-12-27

### Fixed
- `plan` keeps files of an applied directory record (DICOM set, unpacked `.asice`) as `inside_bundle` after the original source folder is deleted, instead of planning them again.

### Changed
- `docs/usage.md` describes how to retire migrated source folders.

## [0.3.0] - 2026-12-27

### Added
- `folder-move` moves one applied directory record (DICOM set, unpacked `.asice` folder) as a whole: dry-run by default, size and symlink checks, atomic no-overwrite rename, index update and a private journal.
- `content-plan` fills a content-review manifest from a declarative routes file (`config/routes.example.yaml`; personal copies in git-ignored `config/routes/`), replacing one-off sorting scripts.
- `duplicates` reviews exact (SHA-256) and, with `--perceptual`, visually similar image copies already inside the vault; `--execute` deletes only reviewed `remove` paths, never signed or bundled files, and records content tombstones like `reconcile-missing`.
- `content-review --report PATH --retry-dial` re-runs DIAL only for failed items of the existing `<report-stem>-recognition.json`, one file at a time.

### Changed
- README is shortened to an overview, quickstart and command cheat sheet; workflows moved to `docs/usage.md`, `docs/harness.md` and `docs/safety_and_dial.md`, and the design docs moved to `docs/`.
- Example medical taxonomy: general lab results live in `00_General_and_Checkups/01_Lab_Results`, and raw DICOM sets are kept next to their body-region folder instead of a separate `06_Archive_DICOM_MRI_CT`.
- Project dependencies and supported Python range are now declared in `pyproject.toml`; the shared CI matrix uses the declared `>=3.11,<3.14` range.
- Added the shared version-based auto-tag workflow.
- Example taxonomy and rules: the deceased family member branch now groups the burial-benefit case (`02_PFU_Burial_Benefit_Case/{01_PFU_Appeals,02_Court_Case}`) and renumbers `03_Taxes_UA`, `04_Medical`, `05_Travel_and_Relocation`; architecture docs describe the new finance, education, employer and per-trip travel subfolders.
- Example career branch is now `06_WORK_AND_EDUCATION/02_Career`: `00_General` (employment record, CVs), one folder per employer with country subfolders, and `03_Business_Trips/YYYY_Country_City`.
- Example taxonomy and rules: `02_Renovation_and_Plan` is split into `01_Photos` (camera photos and videos, names kept) and `02_Projects_and_Docs`.
- Example finance branch: banks live in `02_FINANCE_AND_TAX/01_Banks/<NN_Bank>/` with fixed type subfolders `01_Statements`, `02_Account_Documents`, `03_Account_Details`, `04_Correspondence_and_Complaints`; the remaining sections are renumbered `04_Insurance` … `07_Credit_History`.

### Fixed
- `content-plan` matches `renames`/`dates` keys regardless of Unicode normalization, so NFD file names on macOS match NFC keys in the routes YAML.
- `signed-review` no longer lists the contents of an indexed container directory (for example an `.asice` folder) as separate protected files.

## [0.2.0] - 2026-12-27

### Added
- Single source of truth for harness assets: skills live in `.agents/skills/<name>/SKILL.md` and agents in `.agents/agents/<name>.md` (read natively by Antigravity); `.claude/skills/<name>` are relative symlinks to them, and `.claude/agents/*.md` and `.github/agents/*.agent.md` are thin adapters that point at the canonical agent file. The old top-level `skills/` and `agents/` folders are removed.
- Example taxonomy gains `02_Bulgaria_EU/01_Blue_Card` subfolders and `10_Poland_EU`; example rules route Visa D and issued-card files to separate subfolders.
- `content-apply` accepts an optional per-entry `document_date` (ISO date, not in the future) that replaces the required date prefix, so a reviewed file can be renamed to its actual document date.
- `content-apply` may restore a missing `.pdf` extension, but only when the file content starts with `%PDF-`.
- `signed-apply` accepts an optional `suggested_file_name` to rename protected files in place or while moving; the signature extension chain (`.pdf.asice`, `.pdf.p7s`, `.p7s.pdf`) must be kept, bundle members sharing a base name must keep sharing it, and renames are not combined with `rename_folder_to`.
- Example taxonomy gains medical folders `06_Eyes_and_Vision` … `13_Genetics_and_DNA` (renumbered after the DICOM archive folder was removed).
- Added private, review-first workflows for content recognition and renames, passport OCR proposals, signed-file moves and recovery, and reconciliation of missing indexed copies. Apply operations remain dry-run by default and operate on indexed copies.
- Added layered local document recognition with optional DIAL classification for eligible files.

### Changed
- CI tests and releases now use the shared workflows repository.
- Signed bundles are still never renamed automatically; documentation now describes the reviewed `signed-apply` rename path, and its CLI messages report moves or renames.
- `bin/vault` re-executes itself with the project `.venv/bin/python` when it exists, so recognition always has `pymupdf` and the other recognition dependencies; previously `/usr/bin/env python3` could pick a system interpreter where PDFs were silently not rendered and DIAL received nothing.
- `sync` logs are written via `common.report_path("sync_logs", ...)`; documentation now points at the categorized `reports/plan/` and `reports/audit/` paths.
- `./bin/vault plan` now optionally calls the DIAL batch classifier (`scripts/core/dial_api.py`, `classify_needs_llm_batch`) for the `needs_llm` tail when `dial_api.enabled` is set in `config.local.yaml`, merging its `suggested_target_rel_path`, `suggested_category`, `confidence`, and `rationale` fields into the matching `reports/needs_llm.json` rows; a DIAL failure is logged to stderr and never stops the rest of `plan`; the `never_send_to_llm` exclusion is enforced by one shared filter function (`_needs_llm_candidates`) feeding both the DIAL request body and the report file, so the predicate is defined in exactly one place; items are currently classified from file name and source path alone, since nothing in this codebase extracts document text yet to fill the optional `text_excerpt` field `classify_needs_llm_batch` already accepts
- `./bin/vault plan --dial`/`--no-dial` and `./bin/vault intake --dial`/`--no-dial` override `dial_api.enabled` from config for one run only, without editing `config.local.yaml`; the `vault-scan` and `vault-intake` Claude Code skills now ask a plain yes/no question before each run and pass the matching flag explicitly, so an interactive session never silently falls back to whatever the static config flag happens to be
- Organization-specific example names and account-like test identifiers are generalized; machine-local paths and private reports remain excluded from version control.

### Fixed
- `content-apply` now moves a document together with its `duplicate`-status companion in the same bundle even when both already share a target folder, and updates the companion's `target_rel_path`, so DOCX/PDF pairs are no longer left behind when a folder is renumbered.
- Planned destinations are unique even when normalized names collide; protected bundles retain their shared base name and signature extension chain.

## [0.1.0] - 2026-12-21

### Added
- `./bin/vault init` — checks the target volume and free space, creates `_META/vault.db` and a `config/config.local.yaml` template
- `./bin/vault scan [--source ID]` — read-only walk of configured sources; computes SHA-256 and MD5, extracts `birthtime`/`mtime`, and detects File Bundling
- `./bin/vault gdrive-audit [--include-shared] [--download-unique]` — read-only audit of legacy Google Drive via `rclone`/Drive API; sorts files into 4 buckets and writes a CSV and HTML report
- `./bin/vault plan` — applies `config/rules.yaml` and `config/media_filter.yaml`, flags duplicates and `never_send_to_llm` files, writes `reports/migration_plan.csv`, `reports/needs_llm.json`, and `reports/taxonomy_diff.yaml`; `rules.yaml` and `taxonomy.yaml` are personal, git-ignored copies of the committed `config/rules.example.yaml`/`config/taxonomy.example.yaml` templates
- `./bin/vault apply [--mode clone|copy] [--execute]` — lays planned files out under the vault root, preserving macOS dates; dry-run unless `--execute` is passed, and never deletes or moves an original file
- `./bin/vault docs` — generates a `README.md` in each populated vault folder plus the self-contained `00_CATALOG_INDEX.html`
- `./bin/vault sync [--target gdrive|onedrive|ext250|nas] [--execute]` — dry-run-by-default wrapper around `rsync`/`rclone` to back up the vault to one target
- `./bin/vault intake` — incrementally scans inbox-like locations (`Downloads`, `00_INBOX`, `00_Inbox_Staging/from_gdrive_legacy`) and re-plans
- `./bin/vault status` — prints a summary of totals, duplicates, bundles, `needs_llm` size, `gdrive-audit` status, and free disk space
- SQLite-backed file catalog (`_META/vault.db`) recording dual SHA-256/MD5 hashes, `birthtime`/`mtime`, and File Bundling membership for every scanned file
- Taxonomy-driven classification (`config/taxonomy.yaml`, `config/rules.yaml`, `config/media_filter.yaml`) with File Bundling protection that keeps signed `.asice` containers, and `.p7s` signatures with their base file, together — never renamed, never split across target folders
- Dry-run-by-default safety model: `apply` and `sync` only write to disk or over the network when called with `--execute`, and no code path deletes or moves an original source file
- Four narrow, mostly read-only agents (`agents/*.md`): `taxonomy-architect`, `doc-classifier`, `safety-reviewer`, and `catalog-curator` (the one agent allowed to edit already-generated vault `README.md` files)
- Multi-harness adapters so the same four agents run under Claude Code (`CLAUDE.md`, `.claude/agents/*.md`), GitHub Copilot (`.github/copilot-instructions.md`, `.github/agents/*.agent.md`), and Google Antigravity (via the harness-agnostic `AGENTS.md`)
- Claude Code skills (`skills/vault-scan.md`, `skills/vault-apply.md`, `skills/vault-intake.md`) wrapping the matching `./bin/vault` workflows; `vault-apply` always shows a dry-run summary and waits for explicit confirmation before re-running with `--execute`
- `tests/test_vault.py` — unit tests (`unittest`) covering `scripts.core.bundle`, `scripts.core.common`, `scripts.core.db`, `scripts.core.gdrive_audit`, and `scripts.core.plan`, built entirely inside `tempfile.TemporaryDirectory` so no test touches real user data

### Documentation
- `README.md` rewritten with badges, a project-structure diagram, `bash`-fenced
  commands for every shell step, and a section on using the project via Claude Code
  skills and the four agents, not just the raw CLI
- This `CHANGELOG.md`, `CONTRIBUTING.md`, and `LICENSE` (Apache License 2.0)
- Column-aligned Markdown tables across `AGENTS.md`, `agents/*.md`, and the design docs
- `AGENTS.md` consolidated as the single source of truth for the hard safety rules,
  the CLI reference, and the agent roles; `CLAUDE.md` and
  `.github/copilot-instructions.md` now import it instead of restating it
- English translations of the three Russian-language design docs, with personal,
  legal, and financial specifics generalized for public publication: `architecture_and_taxonomy.en.md`,
  `project_spec_for_harness.en.md`, `migration_and_bootstrap_prompt.en.md` (the
  original `.ru.md` drafts are kept locally and are not published)

### Changed
- `.gitignore` extended to also exclude IDE/editor service files (`.idea/`, `*.iml`,
  `.vscode/`), plus the personal `config/rules.yaml` and `config/taxonomy.yaml`
- `config/rules.yaml` and `config/taxonomy.yaml` split into a personal, git-ignored
  file and a committed, generic `*.example.yaml` template (same pattern as
  `config.local.yaml`/`config.local.example.yaml`), after the first version of these
  files was found to contain real personal/legal/financial specifics baked into the
  example categories; `common.load_rules`/`load_taxonomy` now raise an actionable
  error pointing at the template if the personal copy is missing
- Generalized example data and removed machine-specific and organization-specific
  identifiers from published configuration and documentation.

[Unreleased]: https://github.com/KolyaMetallist/personal-vault-organizer/compare/v0.4.1...HEAD
[0.4.1]: https://github.com/KolyaMetallist/personal-vault-organizer/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/KolyaMetallist/personal-vault-organizer/compare/v0.3.3...v0.4.0
[0.3.3]: https://github.com/KolyaMetallist/personal-vault-organizer/compare/v0.3.2...v0.3.3
[0.3.2]: https://github.com/KolyaMetallist/personal-vault-organizer/compare/v0.3.1...v0.3.2
[0.3.1]: https://github.com/KolyaMetallist/personal-vault-organizer/compare/v0.3.0...v0.3.1
[0.3.0]: https://github.com/KolyaMetallist/personal-vault-organizer/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/KolyaMetallist/personal-vault-organizer/releases/tag/v0.2.0
[0.1.0]: https://github.com/KolyaMetallist/personal-vault-organizer/releases/tag/v0.1.0
