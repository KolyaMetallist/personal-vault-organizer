# Usage

Every `.command` shortcut in `scripts/shortcuts/` is a thin wrapper around
`./bin/vault`. The full command table with all flags is in
[`AGENTS.md`](../AGENTS.md); this page explains the workflows.

- [Core commands](#core-commands)
- [Adding new files](#adding-new-files)
- [AI provider](#ai-provider)
- [Selected Google Drive folders](#selected-google-drive-folders)
- [Scan selected files](#scan-selected-files)
- [Review and rename vault copies](#review-and-rename-vault-copies)
- [Protected and signed files](#protected-and-signed-files)
- [Directory records](#directory-records)
- [Reconcile manually deleted copies](#reconcile-manually-deleted-copies)
- [Find duplicates inside the vault](#find-duplicates-inside-the-vault)
- [Retire migrated sources](#retire-migrated-sources)
- [Recover the index](#recover-the-index)
- [Recognition stack](#recognition-stack)

## Core commands

```bash
./bin/vault init
./bin/vault scan
./bin/vault plan
./bin/vault apply              # dry-run
./bin/vault apply --execute    # clones/copies into MyVault/
./bin/vault docs
./bin/vault sync --target gdrive
./bin/vault intake
./bin/vault status
```

Set `db_path` in `config/config.local.yaml` to a path relative to `vault_root`
(default `_META/vault.db`). The index path cannot use parent traversal or
symlinked components inside the vault.

The `ext250` sync target checks file contents and does not preserve POSIX
permission bits, which avoids false re-transfers on external filesystems such
as ExFAT.

Any rclone target under `sync_targets` can set `source_path` to mirror a
standalone directory without scanning or copying it into `MyVault`. Its target
name is the YAML key and can be passed to `vault sync --target NAME`; no
per-target code change is needed. Rclone targets with `source_path` are omitted
from an implicit `vault sync` unless `include_in_all: true` is set. Google
Drive paths are relative to the rclone remote root, so `target_root: "LABS"`
places the copy in `My Drive/LABS`. A configured source directory must exist
and be non-empty before sync starts, preventing an unmounted disk from
erasing the cloud copy.

Rclone targets can also set `ignore_case: true` and `exclude_rules` to a list
of rule keys from `rules.yaml`. An executed `rclone sync` mirrors the source
and can delete remote files no longer present locally. Inspect the proposed
transfers and deletions before executing.

## Adding new files

Place incoming documents in `~/Downloads` or `<vault_root>/00_INBOX`, then:

```bash
./bin/vault intake
./bin/vault apply              # dry-run: inspect every pending row, including prior runs
./bin/vault apply --execute    # only after reviewing the plan
./bin/vault docs
./bin/vault sync --target ext250
./bin/vault sync --target ext250 --execute  # only after reviewing the dry-run
```

`intake` scans the configured inbox paths, updates the index and rebuilds the
plan; it does not copy files to their final destinations. `apply` copies the
reviewed planned files, without removing originals, and `docs` refreshes the
folder READMEs and catalog. Both refuse symlinked vault destinations. The
`needs_llm.json` queue is written privately (`0600`). Media filters can exclude
files; inspect the plan and excluded-media report before retiring originals. Applied vault copies
should be moved or renamed through the review/apply commands, not manually.
Files dropped straight into a final category are not automatically indexed.

Default inboxes are `~/Downloads`, `<vault_root>/00_INBOX`, and
`<vault_root>/00_Inbox_Staging/from_gdrive_legacy` when those paths exist.
An explicit `inbox_paths` list replaces those defaults.

## AI provider

Configure `ai_api` in `config/config.local.yaml`; `provider: dial` uses EPAM
DIAL, while `provider: openai_compatible` uses a supported OpenAI-style API.
See `config/config.local.example.yaml`. Existing `dial_api` settings continue
to work; `ai_api` takes precedence when both blocks exist.

`plan`, `intake`, and `content-review --recognize` follow the configured
`enabled` value. Use `--ai` or `--no-ai` to override it for a single run;
`--dial` and `--no-dial` remain compatible aliases. The example configuration
is disabled until configured, while a local configuration can enable AI by
default. Eligible filenames, source paths and text excerpts can be sent to the
configured provider; recognition can also send images. Rules marked
`never_send_to_llm` must remain local.

## Selected Google Drive folders

`gdrive-audit` walks the whole configured remote. For selected folders or files,
use `gdrive-import`, then run intake only on the imported folder:

```bash
./bin/vault gdrive-import --path "Folder/Sub" --path "Folder/file.pdf"
./bin/vault gdrive-import --path "Folder/Sub" --path "Folder/file.pdf" --execute
./bin/vault intake --path "<vault_root>/00_INBOX/gdrive_import_<date>"
```

The import copies only files from the validated Drive listing, refuses
symlinked local destinations, checks size and MD5 of regular files, and writes
a private ledger to `reports/gdrive_import/`. Existing files are not copied
over. Preserve the originals until every item is accounted for; shortcuts, versions and sharing
need separate review. If a vault file still has a wrong date, fix it with
`./bin/vault set-date --path RELATIVE_PATH --date ISO` (dry-run, then
`--execute`), which also updates the index.
The older `<vault_root>/00_Inbox_Staging/from_gdrive_legacy` path is a separate,
optional staging location used by `gdrive-audit --download-unique`; it is not
created until needed. The audit skips unsafe listing names and symlinked
staging paths, exports, or sidecars. Exported Google Docs, Sheets and Slides get the
document's Drive modification date as their modification and creation date, so
`scan` records the real document date rather than the export time; `gdrive-import`
does the same. A raw Drive API export does not keep the date.

Google Drive sync uses `rclone sync` and can remove destination items that are
absent locally. Inspect the dry-run and target path before executing it.

If `rclone.conf` is encrypted (`rclone config encryption set`), store its
password in the macOS Keychain and name that entry in `config.local.yaml`:

```yaml
rclone:
  password_keychain_service: "shell.RCLONE_CONFIG_PASS"
  password_keychain_account: "shell"  # optional
```

`sync` and `gdrive-audit` then pass `--password-command "security
find-generic-password ..."` to rclone, so they also work without a shell
environment, for example from launchd. Without this section rclone falls back
to `RCLONE_PASSWORD_COMMAND` or an interactive prompt.

## Scan selected files

Source entries in `config/config.local.yaml` are recursive by default. To scan
only regular files directly inside one source directory, set `recursive: false`
on that entry. The scan does not follow symlinks or inspect subdirectories of
that entry, including opaque directory bundles. Add separate entries with the
same `source_id` for any subdirectories that should be scanned recursively.

To scan particular files without scanning all paths that share a source ID,
pass their paths individually:

```bash
./bin/vault scan --source SOURCE_ID --path /path/to/first.docx --path /path/to/second.pdf
./bin/vault plan --no-ai
./bin/vault apply  # dry-run: includes every planned file, not just selected files
```

- Files must be inside an enabled source and directly under its root if it is
  non-recursive. Bundle partners are included automatically.
- Symlinks and files inside opaque folder bundles cannot be selected individually.
- If a partner was already applied with different bundle membership, the scan
  stops for review.

Planning updates the global index and reports. Review all pending rows before
any `apply --execute`. Originals remain untouched.

## Review and rename vault copies

All review commands work only on copies inside `MyVault/`, write a private
(`0600`) report, and change nothing until a separate apply step with `--execute`.
Applied destinations stay unchanged on later `scan`, `plan` and `intake` runs.

### Content review

The typical cycle is review → plan → dry-run → execute:

```bash
./bin/vault content-review --folder 04_MEDICAL --report reports/reviews/medical.json --recognize
./bin/vault content-plan --report reports/reviews/medical.json --routes config/routes/medical.yaml \
  --recognition reports/reviews/medical-recognition.json --write
./bin/vault content-apply --report reports/reviews/medical.json
./bin/vault content-apply --report reports/reviews/medical.json --execute
```

- **`--recognize`** runs the layered pipeline (`scripts/core/recognize.py`) and writes
  `<report-stem>-recognition.json`: text layer, metadata, barcodes/QR, MRZ,
  perceptual hashes, OCR and — for files not flagged `never_send_to_llm` — DIAL
  vision when configured. Use `--ai` / `--no-ai` to override the AI setting.
- **`content-review --report <review.json> --retry-ai`** re-sends only items of
  `<review>-recognition.json` whose AI call failed (for example on HTTP 429),
  one at a time. Keep the original private review report: retry checks it
  against the current vault index and refuses stale files or files now blocked
  by `never_send_to_llm`. No new review is created.
- **`content-plan`** fills `suggested_folder`, `suggested_file_name` and
  `document_date` from a declarative routes file instead of a one-off script. See
  [`config/routes.example.yaml`](../config/routes.example.yaml); keep personal route
  files in the git-ignored `config/routes/`. You can also edit the report by hand.
  Route folders must be vault-relative without `..` or hidden/`_`-prefixed
  segments. The review report and the optional `--recognition` report must be
  `0600` files in a directory path without symlinks.
- **`content-apply`** can move a file to another folder (for example out of
  quarantine). New files from the same source folder then follow that decision
  when all applied standalone files from that folder share the destination.

Naming rules:

- names use a `YYYY-MM-DD_` prefix from the document date;
- complete unsigned DOCX/PDF pairs move and rename only together, with one description;
- recognized signed documents and other bundle types are excluded;
- folder renames are recorded in the index, so rules that still target an old
  folder plan new files into the renamed one.

See the [content-review skill](../.agents/skills/vault-content-review/SKILL.md) for
the full procedure.

### Passport review (macOS)

```bash
./bin/vault passport-review --folder 01_IDENTITY_AND_PERSONAL/01_Passports_UA \
  --report reports/reviews/passport-review.json
./bin/vault passport-apply --report reports/reviews/passport-review.json
./bin/vault passport-apply --report reports/reviews/passport-review.json --execute
```

- macOS Vision and PDFKit run locally; the report has no OCR text.
- Proposals drop opaque camera/scanner identifiers and add numeric suffixes on
  collisions. Verify issue years and page labels against the scans.
- Apply checks report privacy, hashes, paths and index records, writes a private
  `-applied.json` mapping, and regenerates README files, the catalog and
  `reports/plan/migration_plan.csv`. If regeneration fails, run `./bin/vault docs`.
- Apply leaves entries with review errors untouched. It refuses a folder rename
  if that rename would also move a skipped file.

See the [passport-review skill](../.agents/skills/vault-passport-review/SKILL.md).

### Generic names

`reports/plan/needs_content_review.csv` lists generic names among applied and
planned files. It contains paths, not document text. Uncertain names are never
replaced automatically, and signed names remain immutable.

Precise classification rules can set `override_learned_route: true` to win over a
learned source-folder destination; already applied files remain unchanged.

## Protected and signed files

```bash
./bin/vault signed-review --folder <relative-folder> --report reports/reviews/signed.json
# fill case_id and suggested_folder for each complete case, keep the file 0600
./bin/vault signed-apply --report reports/reviews/signed.json
./bin/vault signed-apply --report reports/reviews/signed.json --execute
```

- Optional `suggested_file_name` must keep the signature extension chain
  (`.pdf.asice`, `.pdf.p7s`, `.p7s.pdf`); bundle members sharing a base name must
  keep sharing it.
- Repeatable `--include <vault-relative-path>` adds verified ordinary companions
  from the same source folder and case.
- The command checks hashes and bundles and keeps a private recovery journal;
  `signed-recover --journal <pending-json>` finishes or rolls back an interrupted move.
- PDF markers do not validate signatures or prove that a file is unsigned.

## Directory records

Some index records point at a whole directory instead of a file: a DICOM MRI/CT
export or an already unpacked `.asice` container. Move such a record as one unit:

```bash
./bin/vault folder-move --id <record-id> --to 04_MEDICAL/01_Knee_and_Legs/01_DICOM_2026-02-19_Right_Knee_MRI
./bin/vault folder-move --id <record-id> --to <folder> --execute
```

The command refuses symlinks inside the directory, a size that no longer matches
the index, and any existing destination (case-insensitive). It renames atomically,
updates the index, writes a private journal under `reports/reviews/` and refreshes
README files and the catalog.

## Reconcile manually deleted copies

Use this only for an intentionally removed redundant copy inside `MyVault`; never
remove source originals. An archive counts as a duplicate only if every payload
member has an exact SHA-256 match outside it.

```bash
./bin/vault reconcile-missing --folder 99_QUARANTINE_AND_REVIEW --report reports/reviews/missing.json
./bin/vault reconcile-missing --report reports/reviews/missing.json --execute
```

- Check every entry: a missing file may have been moved or be temporarily unavailable.
- Keep the review file at mode `0600` in a directory path without symlinks.
- Execution rechecks the report, records content-based tombstones and suppresses
  pending or later scanned copies with the same SHA-256, including bundle partners.
- Missing opaque folder bundles, unavailable directories and incomplete applied
  bundles need manual review.
- After tombstones exist, `apply --execute` re-hashes pending files and stops if
  their content changed since scanning.
- The command does not refresh vault README files or the catalog; run
  `./bin/vault docs` afterwards. There is no CLI undo for tombstones.
- Google Drive and OneDrive use `rclone sync`, so a later executed sync can
  propagate local deletions.

## Find duplicates inside the vault

`plan` stops identical sources from being imported twice, but copies can still
pile up inside `MyVault` (manual drops, HEIC and JPEG exports of one photo,
resized `_Large` copies). `duplicates` reviews the vault itself:

```bash
./bin/vault duplicates --perceptual --report reports/duplicates/duplicates-YYYYMMDD.json
./bin/vault duplicates --report reports/duplicates/duplicates-YYYYMMDD.json --execute
./bin/vault docs
```

- `exact_groups` are byte-identical files (SHA-256 read from disk). Each group
  proposes one `keep` and lists the rest in `remove`: signed or bundled copies are
  kept first, then indexed, non-quarantine and shallower paths.
- `--perceptual` adds `similar_images` clusters (256-bit perceptual hash, default
  `--max-distance 10`). Distance 0–4 is usually the same image; 6–10 can be
  different pages of a similar form. `keep` suggests the largest image and
  `remove` stays empty until you fill it after review.
- `--folder RELATIVE_PATH` limits the review. Indexed directory units (DICOM
  exports, unpacked `.asice`) are skipped; signed and bundled files are never
  removed.
- `--execute` re-hashes every listed path, refuses changed content, deletes the
  `remove` paths and records the same content tombstones as `reconcile-missing`,
  so later scans do not bring the copies back. Files are first renamed to hidden
  `.<name>.pending-delete-*` siblings and deleted only after the index commits;
  if the index update fails they are restored. If the final delete fails, the
  error lists the hidden files to remove by hand. There is no undo.

## Retire migrated sources

Before deleting original folders, confirm by SHA-256 that every file is either in
`MyVault/` or a recorded deleted duplicate; media and junk excluded by the filter
are not copied. Move originals to the Trash rather than deleting them, then set
`enabled: false` for those sources in `config/config.local.yaml` so `scan` does
not report missing paths. Applied rows, tombstones and directory records stay in
the index, so later `plan` runs keep their state.

To keep a file that the media filter excluded, for example an HTML report in
`Downloads`, copy it into `MyVault/00_INBOX/` and run `intake`, then `apply`.
The kept copy wins over the excluded one with the same content; move it out of
`99_QUARANTINE_AND_REVIEW` with `content-review` and `content-apply`.

## Recover the index

After a legacy replan that reset applied rows, `recover-index` takes the
pre-replan `--catalog` and a private `--mapping`. Start with a dry run; it verifies
the snapshot against the vault and restores only the index, not files.

## Recognition stack

`./scripts/shortcuts/00_setup.command` installs the project with the `recognition`
extra by default. On macOS, also install `tesseract`, `tesseract-lang`, `zbar` and
`exiftool` with Homebrew.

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

Badges show the latest PyPI releases, not necessarily the installed versions.
