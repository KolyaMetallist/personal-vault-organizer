# Technical Specification: `personal-vault-organizer` (v1.2)

## 1. Project Goal

Build a portable, safe (`dry-run` by default), modular CLI tool in **Python 3.11–3.13 / Bash** with a single entry point, **`./bin/vault`**, and parameterless wrappers, **`scripts/shortcuts/*.command`**, controlled by any of three harnesses (**Claude Code**, **Antigravity**, **GitHub Copilot**), that handles the following tasks:

1. Inventory of scattered sources (`docs`, `bank`, `Documents`, `Downloads`, `property_a`, `med`, `utility_bills`, `LABS`, the external drive, Google Drive, the future `family_member_laptop`).
2. Deduplication by **SHA-256** (locally) and **MD5** (cross-checked against the Google Drive API without downloading files), separating ordinary media from documents/diagrams/renovation photos.
3. Linking inseparable pairs (`File Bundling`: `.asice`, `.p7s` + base file, `.docx` + `.pdf` / `_compressed`).
4. Read-only audit of the old Google Drive (`gdrive-audit`), with native Google documents (Docs/Sheets/Slides) exported to offline copies.
5. Building a migration plan and proposals for evolving the schema (`reports/plan/taxonomy_diff.yaml`).
6. Safe file layout with macOS date preservation (`birthtime`, `mtime`), `disk_space_guard`, and an **APFS-clone mode (`cp -c -p`)** on the same volume.
7. Generating `README.md` in every folder and a fully self-contained **`00_CATALOG_INDEX.html`**.
8. Incremental parsing of new files (`intake`) and isolated synchronization (`sync`).

---

## 2. Repository Structure

```text
personal-vault-organizer/
├── bin/
│   └── vault                       # Single executable CLI (init | scan | gdrive-audit | plan | apply | docs | sync | intake | status)
├── AGENTS.md                       # Universal rules for all harnesses
├── CLAUDE.md                       # Adapter for Claude Code
├── .agents/                        # Single source of truth for skills and agents
│   ├── skills/<name>/SKILL.md      # vault-scan, vault-apply, vault-intake, vault-content-review, vault-passport-review
│   └── agents/<name>.md            # taxonomy-architect, doc-classifier, safety-reviewer, catalog-curator
├── .claude/
│   ├── skills/<name>               # Symlinks to .agents/skills/<name> for Claude Code
│   └── agents/                     # Thin adapters to .agents/agents/*.md (read-only permissions)
├── .github/
│   ├── copilot-instructions.md     # Instructions for GitHub Copilot
│   └── agents/*.agent.md           # Thin agent adapters for Copilot
├── config/
│   ├── taxonomy.yaml               # Versioned MyVault tree (00-99)
│   ├── rules.yaml                  # Deterministic rules, never_send_to_llm, never_sync_to_onedrive
│   ├── media_filter.yaml           # Heuristics for separating ordinary photos/videos from diagrams/docs
│   └── config.local.example.yaml   # Example of machine-specific paths (config.local.yaml is in .gitignore!)
├── scripts/
│   ├── core/                       # Python modules (scan, gdrive_audit, bundle, dedup, plan, dial_api, apply, catalog, sync)
│   └── shortcuts/                  # Executable, parameterless .command files (double-click on macOS)
│       ├── 00_setup.command
│       ├── 01_scan_and_dry_run.command
│       ├── 01b_gdrive_audit.command
│       ├── 02_apply_and_catalog.command
│       ├── 03_sync_check.command
│       └── 04_intake_new_files.command
├── reports/                        # Generated reports (migration_plan.csv, gdrive_audit.csv, taxonomy_diff.yaml, excluded_media_report.csv)
└── tests/
    └── test_vault.py               # Tests: bundling (.p7s/.asice), md5/sha256, gdrive-audit buckets, rules, secret-guard, date preservation
```

---

## 3. Commands of the Unified CLI (`./bin/vault`)

* `./bin/vault init` — checks APFS and free space (`disk_space_guard`), creates the SQLite database `_META/vault.db` and a `config/config.local.yaml` template.
* `./bin/vault scan [--source ID]` — read-only walk of the sources listed in `config.local.yaml`: computes **SHA-256 and MD5**, extracts `birthtime`/`mtime`, detects `File Bundling`.
* `./bin/vault gdrive-audit [--include-shared] [--download-unique]` — read-only audit of the old Google Drive via `rclone lsjson --hash -R` or the Google Drive API (`drive.readonly`). It is **forbidden** to recursively hash local Google Drive for Desktop Streaming folders. Sorts cloud files into 4 buckets:
  * `EXACT_DUP_LOCAL` — MD5 matches `vault.db` (do not download);
  * `BINARY_UNIQUE_IN_DRIVE` — binary file is not present locally (downloaded to `00_Inbox_Staging/from_gdrive_legacy/` when `--download-unique` is passed);
  * `GOOGLE_NATIVE_UNIQUE` — native Google Doc/Sheet/Slide (exported to `.docx`/`.pdf` or `.xlsx` plus a sidecar JSON/MD file with the `webViewLink` and `modifiedTime`);
  * `NAME_COLLISION_DIFF_HASH` — name matches but the MD5 differs (flagged in the report for manual review).

  Produces `reports/audit/gdrive_audit.csv` and a short HTML report. `sharedWithMe` files are skipped by default.
* `./bin/vault plan` — applies `rules.yaml` and `media_filter.yaml`, flags duplicates, excludes `never_send_to_llm` files, and writes `reports/plan/migration_plan.csv`, `reports/plan/needs_llm.json`, and `reports/plan/taxonomy_diff.yaml`.
* `./bin/vault apply [--mode clone|copy] [--execute]` — **dry-run** by default. With `--execute`, lays out files while preserving macOS dates (`cp -c -p` for an APFS clone on the same volume, otherwise a copy with SHA-256 verification). **Never deletes or moves originals.**
* `./bin/vault docs` — generates `README.md` in every folder and the self-contained `00_CATALOG_INDEX.html` (inline CSS + JS, no CDN).
* `./bin/vault sync [--target gdrive|onedrive|ext250|nas] [--execute]` — a wrapper around `rsync`/`rclone` (dry-run by default). For Google Drive it writes **strictly into a new, isolated root, `My Drive/PersonalVault_v1/`**, without mixing with the old snapshot; for OneDrive it excludes `never_sync_to_onedrive`; when the NAS is offline it skips gracefully with a log entry.
* `./bin/vault intake` — incremental parsing of fresh files from `Downloads` / `00_INBOX` / `00_Inbox_Staging/from_gdrive_legacy/`.
* `./bin/vault status` — a brief summary: total files, duplicates, bundles, `needs_llm` size, `gdrive-audit` status, free disk space.

---

## 4. SQLite Schema (`_META/vault.db`)

Table `files`:

* `id` (INTEGER PK), `source_id` (TEXT: `work_mac`, `personal_mac`, `family_member_laptop`, `ext_250gb`, `gdrive_legacy`)
* `source_path` (TEXT), `file_name` (TEXT), `ext` (TEXT), `size_bytes` (INTEGER)
* `sha256` (TEXT, indexed), **`md5` (TEXT, indexed — for cross-checking against Google Drive's `md5Checksum`)**
* `created_at_orig` (TEXT ISO — `st_birthtime`), `modified_at_orig` (TEXT ISO — `st_mtime`)
* `bundle_id` (TEXT NULL — links `.p7s` + file, `.asice`, `.docx`+`.pdf`), `is_signed_immutable` (INTEGER 0/1)
* `media_class` (TEXT: `document`, `diagram_or_repair_photo`, `regular_media`, `system_junk`)
* `security_flag` (TEXT: `normal`, `never_send_to_llm`, `never_sync_to_onedrive`)
* `target_rel_path` (TEXT), `target_file_name` (TEXT), `classification_source` (TEXT), `confidence` (REAL), `status` (TEXT)

---

## 5. Key Security and Performance Requirements

1. **Zero Data Loss:** no `os.remove()` or `mv` on source files; `apply` and `sync` are dry-run only, without an explicit `--execute`.
2. **Protection against double-downloading and double-syncing on Google Drive:**
   * `gdrive-audit` works only through API metadata / `rclone` (`drive.readonly`), without touching the Google Drive for Desktop Streaming mount.
   * The reverse `sync` to Google Drive writes only to a separate root, `My Drive/PersonalVault_v1/`; the old snapshot is never overwritten.
3. **Disk protection (`disk_space_guard`):** check free space before `apply` and `--download-unique`. When operating within a single APFS volume, use `cp -c -p` (an APFS clone).
4. **Digital-signature protection (`File Bundling`):** if `is_signed_immutable = 1` (`.asice`, `.p7s` and the base file), the file name is **never changed automatically** and the pair is **never split**; a rename is allowed only through a reviewed `signed-apply` that keeps the signature extension chain and the pair's shared base name.
5. **Secret protection:** paths/patterns from `never_send_to_llm` never end up in `reports/plan/needs_llm.json` or in any API call. The `DIAL_API_KEY` key is read only from the macOS Keychain (`security find-generic-password -s DIAL_API_KEY -w`) and is never hardcoded.
6. **Optional DIAL batch classifier:** sends only the file name, old path, and up to 1000 characters of text from the `needs_llm` tail to cheap models (`claude-haiku-5-5`, `gemini-3.5-flash-lite`, or `DeepSeek-V4.1-Flash-1017`).
7. **`.command` wrappers:** each one contains `set -euo pipefail`, `cd "$(dirname "$0")/../.."`, and runs the corresponding `./bin/vault ...` command with no arguments (for `apply`, an interactive `y/N` confirmation).
