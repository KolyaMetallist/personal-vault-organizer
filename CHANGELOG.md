# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added
- `./bin/vault plan` now optionally calls the DIAL batch classifier (`scripts/core/dial_api.py`, `classify_needs_llm_batch`) for the `needs_llm` tail when `dial_api.enabled` is set in `config.local.yaml`, merging its `suggested_target_rel_path`, `suggested_category`, `confidence`, and `rationale` fields into the matching `reports/needs_llm.json` rows; a DIAL failure is logged to stderr and never stops the rest of `plan`; the `never_send_to_llm` exclusion is enforced by one shared filter function (`_needs_llm_candidates`) feeding both the DIAL request body and the report file, so the predicate is defined in exactly one place; items are currently classified from file name and source path alone, since nothing in this codebase extracts document text yet to fill the optional `text_excerpt` field `classify_needs_llm_batch` already accepts
- `./bin/vault plan --dial`/`--no-dial` and `./bin/vault intake --dial`/`--no-dial` override `dial_api.enabled` from config for one run only, without editing `config.local.yaml`; the `vault-scan` and `vault-intake` Claude Code skills now ask a plain yes/no question before each run and pass the matching flag explicitly, so an interactive session never silently falls back to whatever the static config flag happens to be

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
- Every real personal/legal/financial specific found in config files, code comments,
  and docstrings (not just the three translated design docs) generalized the same
  way: a deceased family member's name and case number, both banks, both property
  nicknames, and the insurer
- A second, independent audit pass found further specifics the first redaction round
  missed, since generalized the same way and renamed consistently across code, config,
  and docs: the specific city tied to the two already-pseudonymized properties,
  dropped from their folder IDs and from prose; the specific alma mater, generalized
  to a descriptive placeholder; and specific relocation-country and war-displacement
  status wording, generalized to neutral terms
- Narrowed the DIAL/CodeMie naming above after further review: `DIAL` stays a real
  product name (the `dial_api` config key and module, Keychain service name, and
  API references) - an independently confirmable, vendor-authored open-source
  project, so naming it exposes nothing not already public - but every other
  mention of the employer reverts back to a generic "the employer" placeholder,
  since that is personal employment history rather than a product name; `CodeMie`
  likewise reverts to plain `Claude Code`, since in this project it is only an
  access proxy and not a meaningful harness distinction

[Unreleased]: https://github.com/KolyaMetallist/personal-vault-organizer/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/KolyaMetallist/personal-vault-organizer/releases/tag/v0.1.0
