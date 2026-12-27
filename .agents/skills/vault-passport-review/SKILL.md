---
name: vault-passport-review
description: Review and apply meaningful local names for passport scans in MyVault, including passport issue-year folders and regenerated catalog documentation.
---

Run this workflow with the `Bash` tool from the repository root:

1. Create a fresh private review report for the current vault paths:

   ```bash
   ./bin/vault passport-review \
     --folder 01_IDENTITY_AND_PERSONAL/01_Passports_UA \
     --report reports/passport-review-YYYYMMDD.json
   ```

   Use a new report filename that does not already exist. OCR runs locally with
   macOS Vision/PDFKit; the report contains page classifications and paths, not
   recognized text. It does not rename files. If pages remain ambiguous and are not
   flagged `never_send_to_llm`, run `content-review --recognize` so local
   Python tools (including MRZ validation and perceptual hashing) and, when enabled,
   the configured AI provider assist before falling back to manual/assistant review. Legacy folder
   labels such as old scan-folder names are read from the private
   `passport_review.legacy_folders` mapping in `config/config.local.yaml`; never
   hardcode them in code or docs.

2. Review every proposed file and folder name. Verify the passport issue year from
   the identity page, not from travel stamps, visas, or scan dates. Correct a report
   proposal when the document itself confirms another year. Check page numbers,
   cover/identity-page labels, and repeated scans; opaque camera/scanner names should
   not be preserved unless the original label is meaningful. Entries without a
   proposal keep their current file name. Stop if a report entry has an error or any
   proposed change is ambiguous.

3. Run `./bin/vault passport-apply --report <report>` without `--execute`. Show the
   file/folder rename counts to the user and ask for explicit confirmation before
   applying. If the dry-run fails or the counts are unexpected, stop and investigate.

4. Only after explicit confirmation in the current conversation, run the exact same
   command with `--execute`. This changes only indexed copies inside the vault,
   updates the database, and writes a private sibling `<report-stem>-applied.json`.
   That applied report keeps each pre-apply `current_path` for audit and records its
   resulting `applied_path`.

5. A successful apply also regenerates all database-backed `README.md` files and
   `00_CATALOG_INDEX.html`, and exports the updated migration CSV from the index.
   If refresh fails after the renames, retry with `./bin/vault docs`; do not rerun
   the applied report.

6. Summarize the renamed counts, generated documentation, applied-report path, and
   any failures. Treat older passport reports as historical snapshots when their
   paths no longer match the current vault. Never replace or delete source originals.

For other vault folders, use [the general content-review workflow](../vault-content-review/SKILL.md).
