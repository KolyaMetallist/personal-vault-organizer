---
name: vault-content-review
description: Review a vault folder by content and safely apply descriptive date-prefixed file names, with passport OCR as a specialized option.
---

1. From the repository root, create a private review manifest for one vault folder.
   Prefer `--recognize` so local Python/OCR tools and the configured AI provider,
   when enabled, handle recognition before the assistant reads files (files flagged
   `never_send_to_llm` are never sent to the provider):
   `./bin/vault content-review --folder '<vault-relative-folder>' --report reports/content-review-YYYYMMDD.json --recognize`.
   Pass `--no-ai` to run only local extraction. Use a new report name. For Ukrainian
   passports, use [the passport workflow](../vault-passport-review/SKILL.md) to prefill
   proposals with local OCR (and fall back to `content-review --recognize` for
   ambiguous non-`never_send_to_llm` scans).
   The private `reports/plan/needs_content_review.csv` flags generic names across the
   index; it is a heuristic queue, not proof that other names are meaningful.
2. Inspect the private sibling `<report-stem>-recognition.json` (`0600`). Local
   extraction (PDF/Office text layer, EXIF/exiftool metadata, QR/barcodes, MRZ,
   perceptual hashes for grouping duplicate/resized photos, and Tesseract/RapidOCR/
   Apple Vision OCR) runs first; the configured AI vision + text then classifies every
   eligible file that is not flagged `never_send_to_llm` (recovery codes, keys, and
   other restricted secrets must stay local-only). Visually identical images reuse
   the first AI result (`dial_reused_from`) to save tokens. Only open and inspect
   files flagged `needs_agent_review` (low confidence, missing text/image, or AI
   error) directly with the assistant. If content is unclear or unavailable, leave
   the name unchanged and flag it for human review. For archives,
   compare every regular payload member by SHA-256 to separately indexed files outside
   the archive; filenames and partial matches do not establish duplication. Encrypted,
   unreadable, signed/protected, nested, or otherwise unverified archives stay in place.
   A fully matched in-vault archive is only a removal candidate: preserve its source
   archive and all source files, obtain explicit confirmation, then reconcile the
   missing indexed copy with the supported `reconcile-missing` workflow.
   To find duplicate copies already in the vault, use `duplicates --perceptual
   --report PATH`; fill `remove` for similar images only after viewing them and
   run `--execute` only after explicit confirmation.
3. Update only `suggested_file_name`, `suggested_folder` (vault-relative folder to move
   a file into, e.g. out of `99_QUARANTINE_AND_REVIEW`; `null` keeps it in place) and,
   for a verified folder rename, `suggested_folder_name`. Moves and folder renames go
   in separate reports. `reports/plan/needs_llm.json` lists quarantined files and any AI
   suggestions for them. Use `YYYY-MM-DD_ShortDescription.ext` with the manifest's
   `date_prefix`, or `ShortDescription.ext` if no reliable date exists. When the content
   proves a different document date (e.g. the prefix is a scan date), set the entry's
   `document_date` (`YYYY-MM-DD`, not in the future) and use that prefix instead; drop
   trailing dates such as `_071226` that duplicate the prefix. Describe the
   document's substance, keep the extension, drop generic scanner/camera labels, and
   add a short distinguishing label or suffix when necessary. Do not name files after
   private identifiers. Bare scanner labels, `заява2` and `шаблон` are not substantive
   descriptions; if content is unclear, keep the name and list its path for review.
   Use `null` to leave a file unchanged.
   For many files, write routes, renames and dates into a git-ignored
   `config/routes/<area>.yaml` (format: `config/routes.example.yaml`) and run
   `./bin/vault content-plan --report <report> --routes <yaml> [--recognition <recognition-json>]`;
   check the printed plan, then add `--write`. Do not write one-off Python scripts
   for this. If AI calls failed (for example HTTP 429), run
   `./bin/vault content-review --report <review-json> --retry-ai` before planning.
   Where a topic spans countries, prefer `01_UA`, `02_BG` and `03_AT` country
   subfolders when the country is supported by evidence; do not guess the country
   of ambiguous files or split an existing case or protected bundle.
4. Run `./bin/vault content-apply --report <report>` and show the dry-run counts and
   every folder it would create (check them for typos).
   Only after explicit confirmation, repeat with `--execute`. Files may be renamed
   selectively; a folder may be renamed only if all its contents are covered by the
   manifest. Complete, unsigned DOCX/PDF pairs must stay in one folder. Rename
   both together with the same description and each file's own date prefix, or
   keep both names. If a bundle has exactly one applied Vault copy and its other
   member is indexed as a duplicate with no Vault target, the applied copy may
   be moved alone; this does not split two stored files. Signed documents and other bundles remain excluded from
   general review. Archive-format `.adoc` files are treated as signed containers
   even when an older index does not flag them; plain-text AsciiDoc is unaffected.
   PDFs with visible signature markers, and any paired DOCX, are also excluded.
   Marker detection is conservative and does not prove that other PDFs are unsigned
   or that a detected signature is valid. New scans protect PDFs with visible
   markers; use `signed-review` followed by `signed-flags` to review and
   explicitly strengthen flags on already-applied index records.
   To move supported protected files, use `signed-review`, manually verify every
   case and set the same `case_id` and `suggested_folder` for all of its members.
   Explicitly identified ordinary companions can be included with repeatable
   `--include <vault-relative-path>` options. They must share a source folder,
   case and destination with a protected member; indexed bundle partners are
   included automatically. To require a manually confirmed case to move
   together, add `required_cases` mapping its `case_id` to the complete list of
   member `record_id` values in the manifest.
   A fully reviewed flat protected folder may be renamed as one unit by setting
   `rename_folder_to` to a new sibling path and assigning every entry to it.
   Unreviewed files, nested directories and symlinks block the rename; the
   operation records a folder alias and supports journal recovery.
   Run `signed-apply` without `--execute`, review its report and new folders, and
   obtain explicit confirmation before executing. It preserves current vault
   names unless an entry sets `suggested_file_name` (keep the signature extension
   chain such as `.pdf.asice`; bundle members with one base name keep sharing it); it does not validate
   signatures or infer all relationships between files. Files whose case is unclear
   must remain unassigned. If interrupted, inspect the private pending journal and
   use `signed-recover` in dry-run mode before confirming recovery. Directory
   records (DICOM sets, unpacked `.asice` folders) are moved with
   `./bin/vault folder-move --id <record-id> --to <folder>`: dry-run first, then
   `--execute` after confirmation.
5. Check the private `-applied.json`, migration CSV, vault README and catalog. If a
   generated output failed to refresh, run `./bin/vault docs`; do not rerun the rename.
   Do not run `plan` merely to refresh an export. The index is authoritative for
   applied paths; a later `scan`, `plan` or `intake` must preserve them.
   A folder rename is also recorded in the index (`folder_aliases`), so new files
   whose rule still targets the old folder are planned into the renamed one; update
   the local `config/rules.yaml` target too, to keep the rules readable. Moved files
   are marked `manual`; new files from a source folder whose applied files were all
   moved to one folder are planned there (`learned`). Never move vault files by hand.
