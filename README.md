# 🗂️ Personal Vault Organizer

[![Release](https://img.shields.io/github/v/release/KolyaMetallist/personal-vault-organizer?style=flat-square&label=version&color=7E57C2)](https://github.com/KolyaMetallist/personal-vault-organizer/releases)
[![Python](https://img.shields.io/badge/python-3.11--3.13?style=flat-square&color=306998)](https://www.python.org/)
[![Tests](https://img.shields.io/github/actions/workflow/status/KolyaMetallist/personal-vault-organizer/tests.yml?branch=main&label=tests&style=flat-square)](https://github.com/KolyaMetallist/personal-vault-organizer/actions/workflows/tests.yml)
[![License](https://img.shields.io/badge/license-Apache%202.0?style=flat-square&color=2E7D32)](LICENSE)
[![PyYAML](https://img.shields.io/pypi/v/PyYAML?label=PyYAML&style=flat-square&color=8C6D1F)](https://pypi.org/project/PyYAML/)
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
[![Stars](https://img.shields.io/github/stars/KolyaMetallist/personal-vault-organizer?style=flat-square&color=8C6D1F)](https://github.com/KolyaMetallist/personal-vault-organizer/stargazers)

PyPI badges show the latest available package releases, not necessarily the
versions installed locally.

A local-first, dry-run-by-default command-line tool that inventories personal files
scattered across several machines and cloud drives, deduplicates them by hash, and
lays out a single organized archive (`MyVault/`) without ever touching the original
files. Everything runs through one CLI, `./bin/vault`, and the double-clickable
wrappers in `scripts/shortcuts/`.

## 📖 Overview

- **Script-first, LLM-second.** About 80% of the work (scan, hash, dedup, bundle,
  classify, copy) is deterministic Python; the remaining 20% is handled by four
  narrow, mostly read-only agents - see [`AGENTS.md`](AGENTS.md).
- **Zero data loss.** Originals are only ever cloned or copied, never moved, renamed,
  or deleted.
- **Dry-run by default.** `apply` and `sync` print what they would do until you
  explicitly pass `--execute`.
- **Multi-harness.** The same rules and agents drive Claude Code, GitHub Copilot, and
  Google Antigravity - see [Working with harness agents and skills](#-working-with-harness-agents-and-skills).

## 🌳 Project structure

```text
personal-vault-organizer/
├── bin/
│   └── vault                        # CLI entry point (./bin/vault <command>)
├── scripts/
│   ├── core/                        # the 9 commands: common, db, cli, scan, bundle,
│   │                                #  dedup, gdrive_audit, plan, dial_api, apply,
│   │                                #  catalog, sync
│   └── shortcuts/                   # 00_setup.command … 04_intake_new_files.command
├── config/
│   ├── taxonomy.example.yaml        # template → taxonomy.yaml (git-ignored): the
│   │                                #  MyVault/ folder tree (00-99)
│   ├── rules.example.yaml           # template → rules.yaml (git-ignored):
│   │                                #  classification rules, never_send_to_llm,
│   │                                #  never_sync_to_onedrive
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
├── tests/                           # unittest suite
├── reports/                         # generated by `plan` / `gdrive-audit` (git-ignored
│                                    #  except this folder's own README.md)
├── AGENTS.md                        # canonical cross-harness rules (single source
│                                    #  of truth for CLAUDE.md and copilot-instructions.md)
├── CLAUDE.md                        # Claude Code adapter
├── README.md
├── CHANGELOG.md
├── CONTRIBUTING.md
├── LICENSE
└── pyproject.toml                    # package metadata, Python range, and dependencies
```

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

## 🧰 Usage

### Directly via the CLI

Every `.command` shortcut is a thin wrapper around `./bin/vault`. You can call the
same subcommands yourself:

```bash
./bin/vault init
./bin/vault scan
./bin/vault plan
./bin/vault apply              # dry-run
./bin/vault apply --execute    # actually clones/copies into MyVault/
./bin/vault docs
./bin/vault sync --target gdrive
./bin/vault intake
./bin/vault status
```

To scan particular files without scanning all paths sharing a source ID, specify
their paths individually. Files must be inside an enabled source; bundle partners
are included automatically. Symlinks and files inside opaque folder bundles cannot
be selected individually. If a partner was already applied with different bundle
membership, the scan stops for review.

```bash
./bin/vault scan --source SOURCE_ID --path /path/to/first.docx --path /path/to/second.pdf
./bin/vault plan --no-dial
./bin/vault apply  # dry-run: includes every planned file, not just selected files
```

Planning updates the global index and reports; review all pending rows before
confirming any `apply --execute`. Originals remain untouched.

### Reconcile manually deleted copies

Use this only for an intentionally removed redundant copy inside `MyVault`; never
remove the original source files. An archive qualifies as a duplicate only if every
regular payload member has an exact SHA-256 match to a separately indexed file
outside it. Partial matches, encrypted or unreadable archives, signed/protected
containers, and nested or otherwise unverified content must be retained. After
removing a confirmed duplicate vault copy, review its indexed paths in an existing
vault folder and save a new private report:

```bash
./bin/vault reconcile-missing --folder 99_QUARANTINE_AND_REVIEW --report reports/missing-review.json
```

Check every entry: a missing file might have been moved or temporarily
unavailable rather than intentionally deleted. The report contains paths and
SHA-256 digests, not document contents. If it is correct, apply that same report:

```bash
./bin/vault reconcile-missing --report reports/missing-review.json --execute
```

The command rechecks the report against the index and filesystem and aborts
if the review changed. It records content-based tombstones and suppresses
pending or subsequently scanned copies with the same SHA-256, including their
bundle partners. Existing vault copies and all source files are left untouched.
Changed content has a different hash and may be planned normally. Missing
unhashed opaque folder bundles, unavailable directories, and incomplete applied
bundles require manual review and are not reconciled automatically. The tool
does not inspect individual files inside opaque folder bundles.
Once tombstones exist, an executed `apply` re-hashes pending ordinary files
before copying and stops if their contents changed since scanning.

The command refreshes index-derived reports, but does not overwrite vault
README files or the HTML catalog. Run `./bin/vault docs` separately after
reviewing its README-overwrite behavior. There is currently no CLI undo for
tombstones. Google Drive and OneDrive sync use `rclone sync`, so a later
executed sync can propagate local deletions to those targets.

For a local, review-only passport naming proposal on macOS:

```bash
./bin/vault passport-review --folder 01_IDENTITY_AND_PERSONAL/01_Passports_UA \
  --report reports/passport-review.json
```

The command uses macOS Vision and PDFKit locally and writes a private JSON report;
it does not include OCR text or rename files. Proposals omit opaque camera/scanner
identifiers, retain meaningful source labels, and add numeric suffixes if otherwise
identical names would collide. Every suggestion, including detected page numbers and
issue years, requires human verification. Unrecognized pages, signed files, and files
without a unique applied database record are left for review. The report must not
already exist. This command does not apply the report.

Apply a reviewed report with a separate dry-run-first command:

```bash
./bin/vault passport-apply --report reports/passport-review.json
./bin/vault passport-apply --report reports/passport-review.json --execute
```

Before applying, verify the proposed issue year against each passport identity page
and check page labels against the scans. `passport-apply` checks report privacy,
current file hashes, vault paths, and index records before renaming. On execution it
updates the vault index, writes a private `-applied.json` report mapping reviewed
paths to their applied paths, and regenerates the vault's generated README files and
`00_CATALOG_INDEX.html` and refreshes `reports/plan/migration_plan.csv` from the index. It
only renames copies inside `MyVault/`; source originals
outside the vault are never changed. If documentation regeneration fails, retry with
`./bin/vault docs`. See [`.agents/skills/vault-passport-review/SKILL.md`](.agents/skills/vault-passport-review/SKILL.md)
for the complete review procedure.

For other folders, use `vault content-review --folder <relative-folder> --report <new-json>`
and `vault content-apply --report <json>`. Pass `--recognize --dial` (or `--no-dial`
for local-only) to run the layered recognition pipeline (`scripts/core/recognize.py`)
and write a private `<report-stem>-recognition.json` (`0600`) with local extraction
(text layer, metadata, barcodes/QR, MRZ, perceptual hashing, OCR) and, for files not
flagged `never_send_to_llm`, DIAL vision classification. Optional Python
dependencies are available with the `recognition` extra in `pyproject.toml`; on
macOS, `tesseract`, `tesseract-lang`,
`zbar`, and `exiftool` are recommended via Homebrew. See the
[content-review skill](.agents/skills/vault-content-review/SKILL.md) for date-prefixed names,
selective review and the confirmed apply procedure. Applied destinations remain
unchanged on subsequent `scan`, `plan` and `intake` runs. `apply` refuses to overwrite
existing destinations. Folder renames are recorded in the index, so newly
scanned files whose rule still targets an old folder are planned into the renamed one.
`content-apply` can also move a reviewed file into another folder (for example out of
quarantine); new files from the same source folder then follow that decision when
all applied standalone files from that source folder have the same destination.
Complete unsigned DOCX/PDF pairs may be moved together and renamed only as a pair,
using the same description and each file's own date prefix.
Recognized signed documents and other bundle types are excluded from content review.
For protected file copies, `vault signed-review` with `--folder <relative-folder>`
and `--report <new-json>` creates a private manifest. Manually verify case
membership, assign each complete case a `case_id` and `suggested_folder`, then run
`vault signed-apply --report <json>` as a dry-run. Execute only after confirmation. An optional
`suggested_file_name` renames a file; it must keep the signature extension chain
(`.pdf.asice`, `.pdf.p7s`, `.p7s.pdf`) and bundle members sharing a base name must
keep sharing it. The command checks hashes and indexed bundles, and leaves a private
recovery journal. `vault signed-recover --journal <pending-json>` reviews an
interrupted move; confirm its dry-run before adding `--execute`. Directory
containers are not supported. PDF markers do not validate signatures or prove
that a file without markers is unsigned.
Use repeatable `--include <vault-relative-path>` options in `signed-review` for
explicitly verified ordinary companions in the same source folder and case.
Precise classification rules can set `override_learned_route: true` to take priority
over a learned source-folder destination; existing applied files remain unchanged.
The Bulgarian dossier rules cover only specific filenames directly inside `docs/bc/`;
ambiguous names and specialised subfolders retain their existing handling.
`reports/plan/needs_content_review.csv` lists generic names for local inspection across
applied and planned files. It contains paths, not document text; uncertain names are
never automatically replaced with guesses, and signed names remain immutable.

For recovery from a legacy replan that reset applied rows, `vault recover-index`
takes the pre-replan `--catalog` and a private `--mapping`. Start with a dry run.
It verifies the snapshot against the vault and restores only the index, not files.

See the full command table (flags, exact behavior) in [`AGENTS.md`](AGENTS.md).

### 🤖 Working with harness agents and skills

You don't have to type raw CLI commands - this repository also defines a thin layer
for AI coding harnesses:

- **Skills** (`.agents/skills/*/SKILL.md`) wrap the common workflows in plain language:
  ask for "scan my files" or "apply the plan" and the assistant runs the matching
  `./bin/vault` command(s) and summarizes the result. `vault-apply` always shows the
  dry-run summary first and waits for your explicit confirmation before it re-runs
  with `--execute`.
  - `vault-scan` → `./bin/vault scan` + `./bin/vault plan`
  - `vault-apply` → dry-run summary, then `./bin/vault apply --execute` on confirmation
  - `vault-intake` → `./bin/vault intake`
  - `vault-passport-review` → local OCR proposal, human verification, dry-run,
    confirmed apply, and generated-document refresh
  - `vault-content-review` → private manifest and selective semantic renames in other folders

  Antigravity and GitHub Copilot read `.agents/skills/` directly; Claude Code sees the
  same folders through the `.claude/skills/<name>` symlinks.
- **The four agents** (`.agents/agents/*.md`, read directly by Antigravity, with thin
  adapters in `.claude/agents/*.md` for Claude Code and `.github/agents/*.agent.md` for
  Copilot) are narrow, mostly
  read-only helpers you can invoke by name - `taxonomy-architect`, `doc-classifier`,
  `safety-reviewer`, `catalog-curator` - each described fully in `AGENTS.md`.
- **`AGENTS.md`** is the single, harness-agnostic source of truth for the hard safety
  rules, the CLI reference, and the agents. Claude Code (`CLAUDE.md`) and GitHub
  Copilot (`.github/copilot-instructions.md`) both import it rather than restating
  it; Google Antigravity reads `AGENTS.md` directly, with no extra file needed.

## 🔒 Safety

> [!IMPORTANT]
> `apply` and `sync` only write to disk or the network when you pass `--execute`
> yourself from a terminal. Every `.command` shortcut either runs in dry-run mode or
> asks for an explicit `y/N` confirmation first.

- **Dry-run by default.** `vault apply` and `vault sync` print what they would do and
  change nothing until re-run with `--execute`.
- **Zero data loss.** Original source files are never deleted, renamed, or moved.
  `apply` only clones (`cp -c -p` on APFS) or copies into `MyVault/`.
- **Bundle integrity.** Cryptographically signed bundles (`.asice` containers, `.p7s`
  signatures with their base file) always travel as a whole - never split across
  folders and never automatically renamed (a reviewed `signed-apply` may rename them
  while keeping the signature extension chain and the bundle's shared base name).
- **Secret handling.** Files matched by `never_send_to_llm` in `config/rules.yaml`
  never reach `reports/plan/needs_llm.json` or the DIAL classifier; files matched by
  `never_sync_to_onedrive` are excluded from the OneDrive sync target. OneDrive
  exclusions use the current database's planned destination paths for both security
  flags, plus the rule-based filters. Rebuild and review the plan after changing
  rules or vault contents: unindexed or stale files cannot be protected by the
  database. Existing excluded files on OneDrive are not removed automatically.
  Google Drive uses a separate root and does not apply the OneDrive exclusions.
  The optional DIAL API key is read only from the macOS Keychain and is never logged,
  printed, or hardcoded.

### DIAL usage and limits

Run `./bin/vault dial-usage` to query DIAL for user limits, usage, and the configured
model's limits (including usage where supported). It uses the active DIAL settings
and Keychain service from `config/config.local.yaml`, without requiring the vault
database. The snapshot is saved as a new private `reports/dial/dial_usage_<timestamp>.json`
file (`0600`); use `--report /path/to/new-report.json` to choose another path.
Existing files are never overwritten. The command exits unsuccessfully if the
configured model's limits cannot be retrieved; individual endpoint errors are
recorded in the report. API availability depends on the DIAL server version and
permissions.

## 🧪 Testing

```bash
python3.11 -m venv .venv && source .venv/bin/activate
pip install -e ".[recognition,dev]"
python -m unittest discover -s tests -v
```

## 📚 Further reading

- [`AGENTS.md`](AGENTS.md) - the canonical, harness-agnostic rules, CLI reference, and
  agent roles.
- [`CLAUDE.md`](CLAUDE.md) - Claude Code adapter.
- [`CONTRIBUTING.md`](CONTRIBUTING.md) - dev setup, tests, and how to propose a
  taxonomy/rules change.
- [`CHANGELOG.md`](CHANGELOG.md) - notable changes, in Keep a Changelog format.
- [`architecture_and_taxonomy.en.md`](architecture_and_taxonomy.en.md) - the
  `MyVault` taxonomy, file-bundling rules, and the 4-agent strategy.
- [`project_spec_for_harness.en.md`](project_spec_for_harness.en.md) - the full
  technical specification this repository implements.
- [`migration_and_bootstrap_prompt.en.md`](migration_and_bootstrap_prompt.en.md) -
  the step-by-step personal migration plan and the original bootstrap prompt.

These three design docs were originally written in Russian; the maintainer's own
`.ru.md` drafts are kept locally and are intentionally not published, since the
original drafts reference specific personal/financial details that the English
versions above generalize.
