# 🗂️ Personal Vault Organizer

[![Tests](https://img.shields.io/github/actions/workflow/status/KolyaMetallist/personal-vault-organizer/tests.yml?branch=main&label=tests&style=flat-square)](https://github.com/KolyaMetallist/personal-vault-organizer/actions/workflows/tests.yml)
[![Release](https://img.shields.io/github/v/release/KolyaMetallist/personal-vault-organizer?style=flat-square&label=version&color=7E57C2)](https://github.com/KolyaMetallist/personal-vault-organizer/releases)
[![Python](https://img.shields.io/badge/python-3.11--3.14-306998?style=flat-square)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-Apache%202.0-2E7D32.svg?style=flat-square)](LICENSE)
[![AI Agents & Skills](https://img.shields.io/badge/AI-agents%20%26%20skills-8E24AA?style=flat-square)](docs/harness.md)
[![uv](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/uv/main/assets/badge/v0.json&style=flat-square)](https://github.com/astral-sh/uv)
[![Ruff](https://img.shields.io/endpoint?url=https://raw.githubusercontent.com/astral-sh/ruff/main/assets/badge/v2.json&style=flat-square)](https://github.com/astral-sh/ruff)
[![pytest](https://img.shields.io/pypi/v/pytest?label=pytest&style=flat-square&color=0A9EDC)](https://pypi.org/project/pytest/)
[![PyYAML](https://img.shields.io/pypi/v/PyYAML?label=PyYAML&style=flat-square&color=8C6D1F)](https://pypi.org/project/PyYAML/)
[![Pydantic](https://img.shields.io/pypi/v/pydantic?label=Pydantic&style=flat-square&color=E92063)](https://pypi.org/project/pydantic/)
[![xlrd](https://img.shields.io/pypi/v/xlrd?label=xlrd&style=flat-square&color=558B2F)](https://pypi.org/project/xlrd/)
[![PyMuPDF](https://img.shields.io/pypi/v/PyMuPDF?label=PyMuPDF&style=flat-square&color=C62828)](https://pypi.org/project/PyMuPDF/)
[![openpyxl](https://img.shields.io/pypi/v/openpyxl?label=openpyxl&style=flat-square&color=00897B)](https://pypi.org/project/openpyxl/)
[![python-docx](https://img.shields.io/pypi/v/python-docx?label=python-docx&style=flat-square&color=3949AB)](https://pypi.org/project/python-docx/)
[![python-pptx](https://img.shields.io/pypi/v/python-pptx?label=python-pptx&style=flat-square&color=EF6C00)](https://pypi.org/project/python-pptx/)
[![filetype](https://img.shields.io/pypi/v/filetype?label=filetype&style=flat-square&color=6A1B9A)](https://pypi.org/project/filetype/)
[![Pillow](https://img.shields.io/pypi/v/Pillow?label=Pillow&style=flat-square&color=D84315)](https://pypi.org/project/Pillow/)
[![pillow-heif](https://img.shields.io/pypi/v/pillow-heif?label=pillow-heif&style=flat-square&color=AD1457)](https://pypi.org/project/pillow-heif/)
[![OpenCV](https://img.shields.io/pypi/v/opencv-python-headless?label=OpenCV&style=flat-square&color=4527A0)](https://pypi.org/project/opencv-python-headless/)
[![ImageHash](https://img.shields.io/pypi/v/ImageHash?label=ImageHash&style=flat-square&color=00695C)](https://pypi.org/project/ImageHash/)
[![ExifRead](https://img.shields.io/pypi/v/ExifRead?label=ExifRead&style=flat-square&color=5D4037)](https://pypi.org/project/ExifRead/)
[![zxing-cpp](https://img.shields.io/pypi/v/zxing-cpp?label=zxing-cpp&style=flat-square&color=0277BD)](https://pypi.org/project/zxing-cpp/)
[![pyzbar](https://img.shields.io/pypi/v/pyzbar?label=pyzbar&style=flat-square&color=7B1FA2)](https://pypi.org/project/pyzbar/)
[![mrz](https://img.shields.io/pypi/v/mrz?label=mrz&style=flat-square&color=455A64)](https://pypi.org/project/mrz/)
[![pytesseract](https://img.shields.io/pypi/v/pytesseract?label=pytesseract&style=flat-square&color=8E24AA)](https://pypi.org/project/pytesseract/)
[![ONNX Runtime](https://img.shields.io/pypi/v/onnxruntime?label=ONNX%20Runtime&style=flat-square&color=283593)](https://pypi.org/project/onnxruntime/)
[![RapidOCR](https://img.shields.io/pypi/v/rapidocr?label=RapidOCR&style=flat-square&color=BF360C)](https://pypi.org/project/rapidocr/)
[![Last Commit](https://img.shields.io/github/last-commit/KolyaMetallist/personal-vault-organizer?style=flat-square&color=546E7A)](https://github.com/KolyaMetallist/personal-vault-organizer/commits/main)
[![Stars](https://img.shields.io/github/stars/KolyaMetallist/personal-vault-organizer?style=social)](https://github.com/KolyaMetallist/personal-vault-organizer)

PyPI badges show the latest available package releases, not necessarily the
versions installed locally.

A local-first, dry-run-by-default command-line tool that inventories personal files
scattered across several machines and cloud drives, deduplicates them by hash, and
lays out a single organized archive (`MyVault/`) without ever touching the original
files. Everything runs through one CLI, `./bin/vault`, and the double-clickable
wrappers in `scripts/shortcuts/`.

## 📖 Overview

- **Script-first, LLM-second.** Scanning, hashing, deduplication, bundling,
  classification and copying are deterministic Python; four narrow, mostly
  read-only agents handle the rest.
- **Zero data loss.** Originals are only cloned or copied, never moved, renamed
  or deleted.
- **Dry-run by default.** Every command that writes needs an explicit `--execute`.
- **Configurable AI recognition.** Local OCR and metadata extraction run first;
  EPAM DIAL or a compatible configured AI provider can help classify eligible files.
- **Multi-harness.** Claude Code, GitHub Copilot and Google Antigravity share one
  set of rules, skills and agents.

## 📚 Documentation

| Document                                                                                 | Contents                                                 |
| ---------------------------------------------------------------------------------------- | -------------------------------------------------------- |
| [Usage](docs/usage.md)                                                                   | CLI workflows: scan, review, rename, move, reconcile     |
| [Harness agents and skills](docs/harness.md)                                             | How Claude Code, Copilot and Antigravity use one source  |
| [Safety and DIAL](docs/safety_and_dial.md)                                               | Guarantees, secret handling, DIAL recognition and limits |
| [`AGENTS.md`](AGENTS.md)                                                                 | Canonical rules, full CLI reference and agent roles      |
| [`docs/architecture_and_taxonomy.en.md`](docs/architecture_and_taxonomy.en.md)           | `MyVault` taxonomy, bundling rules, 4-agent strategy     |
| [`docs/project_spec_for_harness.en.md`](docs/project_spec_for_harness.en.md)             | Technical specification this repository implements       |
| [`docs/migration_and_bootstrap_prompt.en.md`](docs/migration_and_bootstrap_prompt.en.md) | Migration plan and original bootstrap prompt             |
| [`CONTRIBUTING.md`](CONTRIBUTING.md)                                                     | Dev setup, tests, taxonomy and rules changes             |
| [`CHANGELOG.md`](CHANGELOG.md)                                                           | Notable changes                                          |

The design docs were written in Russian; the maintainer's `.ru.md` drafts stay
local because they contain personal details that the English versions generalize.

## 🚀 Quickstart

Run these in order - double-click each `.command` file in Finder, or run the
equivalent from a terminal:

1. Install the project and document-recognition dependencies in `.venv`, then
   create the config/database template:

   ```bash
   ./scripts/shortcuts/00_setup.command
   ```

2. Copy the two other templates, since both reference real personal details once
   you customize them and are git-ignored on purpose:

   ```bash
   cp config/rules.example.yaml config/rules.yaml
   cp config/taxonomy.example.yaml config/taxonomy.yaml
   ```

3. Edit `config/config.local.yaml`: set `vault_root` and the `sources` you want
   scanned.

4. Read-only scan of the configured sources, then build a migration plan (nothing is
   written to `MyVault/` yet):

   ```bash
   ./scripts/shortcuts/01_scan_and_dry_run.command
   ```

5. Review the generated reports before changing anything:
   - `reports/plan/migration_plan.csv` - every file, its proposed destination, and why.
   - `reports/plan/taxonomy_diff.yaml` - suggested additions to `config/taxonomy.yaml`
     based on what was actually found.

6. Clone/copy files into `MyVault/` and generate `README.md` files plus
   `MyVault/00_CATALOG_INDEX.html` (asks for an explicit `y/N` confirmation first):

   ```bash
   ./scripts/shortcuts/02_apply_and_catalog.command
   ```

7. Dry-run only: see what a backup sync to Google Drive / OneDrive / the external
   disk / the NAS would transfer:

   ```bash
   ./scripts/shortcuts/03_sync_check.command
   ```

Run as needed, alongside the steps above:

```bash
# Read-only audit of the legacy Google Drive against the local index.
# Run this *after* 01_scan_and_dry_run, so local SHA-256/MD5 hashes already exist.
./scripts/shortcuts/01b_gdrive_audit.command

# Incrementally scan inbox-like folders (Downloads, 00_INBOX, ...) for files
# that arrived after the initial migration.
./scripts/shortcuts/04_intake_new_files.command
```

## 📥 Adding new files

Save a new file in `Downloads` or `MyVault/00_INBOX/`, then run:

```bash
./bin/vault intake             # scan inboxes and rebuild the plan; uses configured AI setting
./bin/vault apply              # dry-run; review all pending rows in reports/plan/migration_plan.csv
./bin/vault apply --execute    # copy the reviewed plan into MyVault
./bin/vault docs               # regenerate folder READMEs and 00_CATALOG_INDEX.html
./bin/vault sync --target ext250              # backup dry-run
./bin/vault sync --target ext250 --execute    # back up after reviewing
```

`intake` updates the index and plan but does not file documents; `apply` copies
them and leaves the originals in place, including any file placed in `00_INBOX`.
Do not put files directly into a final vault category expecting the index or
catalog to update automatically. Use the review/apply workflows to move or
rename indexed vault files.

The configured AI provider is used when `ai_api.enabled` is true (legacy
`dial_api.enabled` is also supported); `--ai` and `--no-ai` override it for one
run. AI requests may send eligible file names, paths and extracted text to the
provider. Files flagged `never_send_to_llm` stay local. More details, including
Google Drive staging and AI settings: [Usage](docs/usage.md) and
[Safety and DIAL](docs/safety_and_dial.md).

## 🧰 Command cheat sheet

| Command                                           | Purpose                                                |
| ------------------------------------------------- | ------------------------------------------------------ |
| `scan`, `plan`, `apply [--execute]`               | Index sources, plan destinations, copy into `MyVault/` |
| `intake`                                          | Scan and plan files that arrived after the migration   |
| `content-review`, `content-plan`, `content-apply` | Rename or move vault copies after review               |
| `passport-review`, `passport-apply`               | Local OCR naming of passport scans (macOS)             |
| `signed-review`, `signed-apply`                   | Move signed bundles as a whole                         |
| `folder-move`                                     | Move a directory record (DICOM set, unpacked `.asice`) |
| `duplicates [--perceptual] [--execute]`           | Find and remove duplicate copies inside `MyVault/`     |
| `content-review --retry-dial`, `dial-usage`       | Retry failed DIAL calls, check DIAL limits             |
| `docs`, `status`, `sync --target …`               | Regenerate catalog, show index summary, back up        |

Details: [Usage](docs/usage.md) and the command table in [`AGENTS.md`](AGENTS.md).

## 🌳 Project structure

```text
personal-vault-organizer/
├── bin/
│   └── vault                        # CLI entry point (./bin/vault <command>)
├── scripts/
│   ├── core/
│   │   ├── domain/                  # pure enums, Pydantic schemas, naming, classify
│   │   ├── infra/                   # db, fs_safe, common, ai/ (provider, dial_api, dial_usage)
│   │   ├── services/                # scan, plan, apply, recognize, review, move, sync, catalog
│   │   ├── cli/                     # parser and subcommand handlers
│   │   └── *.py                     # backward-compatible alias shims for legacy imports
│   └── shortcuts/                   # 00_setup.command … 04_intake_new_files.command
├── config/
│   ├── taxonomy.example.yaml        # template → taxonomy.yaml (git-ignored): the
│   │                                #  MyVault/ folder tree (00-99)
│   ├── rules.example.yaml           # template → rules.yaml (git-ignored):
│   │                                #  classification rules, never_send_to_llm,
│   │                                #  never_sync_to_onedrive
│   ├── routes.example.yaml          # template for `content-plan` routes (personal
│   │                                #  copies go to git-ignored config/routes/)
│   ├── media_filter.yaml            # regular-media exclusion rules
│   └── config.local.example.yaml    # template → config.local.yaml (git-ignored)
├── .agents/
│   ├── skills/<name>/SKILL.md       # canonical skills (Antigravity, Copilot read them directly)
│   └── agents/<name>.md             # canonical agents (Antigravity reads them directly)
├── .claude/
│   ├── skills/<name>                # symlinks to .agents/skills/<name> for Claude Code
│   └── agents/                      # Claude Code subagent adapters
├── .github/
│   ├── agents/                      # Copilot custom-agent adapters
│   ├── workflows/                   # tests.yml, release.yml
│   ├── scripts/                     # extract_changelog.py
│   └── copilot-instructions.md
├── docs/                            # usage, harness, safety/DIAL and design docs
├── tests/                           # unittest suite
├── reports/                         # generated reports by category (git-ignored
│                                    #  except this folder's own README.md)
├── AGENTS.md                        # canonical cross-harness rules (single source
│                                    #  of truth for CLAUDE.md and copilot-instructions.md)
├── CLAUDE.md                        # Claude Code adapter
├── README.md
├── CHANGELOG.md
├── CONTRIBUTING.md
├── LICENSE
├── pyproject.toml                   # package metadata, Python range, dependencies, Ruff config
└── uv.lock                          # locked dependency graph for reproducible uv installs
```

## 🧪 Testing & Linting

```bash
uv sync --extra recognition --extra dev
uv run pytest
uv run ruff check scripts tests
```

Or with standard `venv` and `unittest`:

```bash
python3.14 -m venv .venv && source .venv/bin/activate
pip install -e ".[recognition,dev]"
python -m unittest discover -s tests -v
```
