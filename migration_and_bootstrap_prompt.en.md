# Step-by-Step Migration Plan and Master Prompt (v1.2)

## Part 1. Your Personal Instructions (safe migration)

### Step 0. Preparation and Checks (15 minutes)

1. **Don't delete or rename anything manually.** The source folders stay untouched.
2. **Check the NAS vendor's desktop sync client:** make sure exactly which folders it is already syncing with the home NAS, so you don't end up with a double sync.
3. **External 250 GB drive:** make sure you've copied the unique `LABS` folder, then reformat the drive to **APFS** (GUID Partition Map) using *Disk Utility*.
4. **Encrypt the tax keys:** create an encrypted `.dmg` image (`Tax_Keys_Encrypted.dmg`, 50 MB, AES-256) for the digital-signature keys (EDS/QES) from the `bank` folder.
5. **Don't scan Google Drive via Finder/the Streaming folder:** the cloud audit will use `rclone` or the Google Drive API (`drive.readonly`) instead, so as not to fill up the ~74 GB of free space on the work Mac.

### Step 1. Assembling the Project on the Work MacBook (Claude Code)

1. Create the folder `~/Projects/personal-vault-organizer`.
2. Put `architecture_and_taxonomy.md` (v1.1) and **`project_spec_for_harness.md`** (v1.2) into it.
3. Launch **Claude Code** inside the folder and paste in the **Master Prompt** from Part 2 below.

### Step 2. Local Scan and Dry Run (no file changes)

* **Option A (via CLI / double-click):** run `scripts/shortcuts/01_scan_and_dry_run.command`.
* **Option B (via skill):** run `/vault-scan` in the harness.
* Review `reports/migration_plan.csv`, `reports/taxonomy_diff.yaml` (suggestions for splitting `DeceasedFamilyMember/death`, breaking out `PropertyB`, etc.), and `reports/excluded_media_report.csv`.
* For the `reports/needs_llm.json` tail (files like `42563.pdf`, `mpdf.pdf`), run the `doc-classifier` agent. Before laying out files for real, run **`safety-reviewer`**.

### Step 2b. Read-Only Audit of the Old Google Drive (`gdrive-audit`)

* Run **`scripts/shortcuts/01b_gdrive_audit.command`** (strictly after the local scan, so that `vault.db` already has the `md5` of every local file).
* Review `reports/gdrive_audit.csv` and the HTML report with its 4 buckets (`EXACT_DUP_LOCAL`, `BINARY_UNIQUE_IN_DRIVE`, `GOOGLE_NATIVE_UNIQUE`, `NAME_COLLISION_DIFF_HASH`).
* Unique binary files and Google Docs/Sheets exports (e.g., travel packing lists) get downloaded to `00_Inbox_Staging/from_gdrive_legacy/` and enter the triage plan via `intake`. The old Google Drive itself remains untouched throughout.

### Step 3. Apply, Catalog, and Isolated Synchronization

* Run `scripts/shortcuts/02_apply_and_catalog.command` (the script will ask for `y/N` confirmation, and, within a single APFS volume, will make lightweight `cp -c -p` clones without eating into the ~74 GB free).
* Open `MyVault/00_CATALOG_INDEX.html` and check that navigation is convenient.
* Run `03_sync_check.command` (dry-run first!) for Google Drive (**into the new, isolated root `My Drive/PersonalVault_v1/`**), the external 250 GB drive, OneDrive (no keys), and the home NAS.

### Step 4. Personal MacBook and the Deceased Family Member's Future Laptop

1. Copy the repository and `_META/vault.db` to the personal MacBook (along with the external 250 GB drive).
2. Fill in the paths in `config/config.local.yaml` and run the `.command` files by double-clicking them — they require neither Claude Code nor Copilot.
3. Later, connect the deceased family member's laptop as `source_id: family_member_laptop` — duplicates will be filtered out by SHA-256, and unique documents will enter the plan and `taxonomy_diff.yaml`.

---

## Part 2. Master Prompt for the Harness (paste into Claude Code or Antigravity)

```text
You are a senior Python developer and architect of personal-data-management systems.
The current directory contains the up-to-date documents:
1. `architecture_and_taxonomy.md` (v1.1) — the living taxonomy of MyVault (00-99), the split of
   `DeceasedFamilyMember/death`, `PropertyA` / `PropertyB`, the File Bundling
   rules (`.asice`, `.p7s`), the role of Obsidian, the 4 agents, and the synchronization strategy.
2. `project_spec_for_harness.md` (v1.2) — the updated technical specification of the
   `personal-vault-organizer` repository, v1.2 (including `gdrive-audit`, dual SHA-256 + MD5
   hashing, Google Docs export, and isolated synchronization to Google Drive).

Your task is to create the entire project scaffold strictly per the v1.2 specification:
1. Create the unified CLI `./bin/vault` (`init | scan | gdrive-audit | plan | apply | docs | sync | intake | status`)
   and the executable, parameterless wrappers `scripts/shortcuts/00..04_*.command`, including
   `01b_gdrive_audit.command` (`set -euo pipefail`, `cd "$(dirname "$0")/../.."`, an interactive
   confirmation for `apply`).
2. Create the configs: `config/taxonomy.yaml`, `config/rules.yaml` (accounting for the real
   folders and patterns: `ownership`, `bc`, `auto`, `DeceasedFamilyMember`, `death`, `court_case`,
   `PFU_appeal`, `GUGNS`, `property_a`, `property_b`, `bank_a`, `bank_b`, `LABS`, `chgk`, as
   well as the `never_send_to_llm` and `never_sync_to_onedrive` lists), `config/media_filter.yaml`,
   `config/config.local.example.yaml` (and add `config/config.local.yaml` to `.gitignore`).
3. Create canonical descriptions of the 4 narrow agents in `agents/*.md` (`taxonomy-architect`,
   `doc-classifier`, `safety-reviewer`, `catalog-curator`), plus thin adapters in `.claude/agents/`,
   `.github/agents/`, `AGENTS.md`, `CLAUDE.md`, `.github/copilot-instructions.md`, and skills in
   `skills/` (calling `./bin/vault`). Do not delegate file operations to the agents!
4. Implement Python modules in `scripts/core/` (maximum use of the Python standard library):
   - Dual hashing in SQLite (`sha256` and `md5` — for cross-checking against the Google Drive
     API's `md5Checksum` without downloading duplicates).
   - A `gdrive_audit.py` module: read-only audit of the old Google Drive via
     `rclone lsjson --hash -R` or the Drive API (`drive.readonly`); a ban on recursively hashing
     local Google Drive for Desktop Streaming folders; classification into 4 buckets
     (`EXACT_DUP_LOCAL`, `BINARY_UNIQUE_IN_DRIVE`, `GOOGLE_NATIVE_UNIQUE`, `NAME_COLLISION_DIFF_HASH`);
     export of `application/vnd.google-apps.*` (Docs/Sheets/Slides) to `.docx`/`.pdf` or `.xlsx`
     plus a sidecar file with `webViewLink` and `modifiedTime`; skipping `sharedWithMe` by default.
   - Mandatory `File Bundling` (`.asice`, including unpacked macOS folders, `.p7s` + base-file
     pairs, `.docx` + `.pdf` / `_compressed`): a ban on breaking up bundles, and freezing the
     original file names for cryptographically signed files.
   - `disk_space_guard` plus a `--mode clone` mode (`cp -c -p`) for an APFS volume, and copying
     with `birthtime`/`mtime` preservation and SHA-256 verification.
   - Isolation of the Google Drive sync root (`sync --target gdrive` writes strictly into
     `My Drive/PersonalVault_v1/`, without touching the old snapshot).
   - Generation of `reports/taxonomy_diff.yaml`, `reports/gdrive_audit.csv`, and
     `reports/needs_llm.json` (filtered for `never_send_to_llm`).
   - An optional call to an LLM proxy API (key only from the macOS Keychain, service name configured locally).
   - Generation of `README.md` in every folder and a fully self-contained `00_CATALOG_INDEX.html`
     (a single file, no CDN) with a tree view, live search, and tooltips.
5. Write and run tests in `tests/test_vault.py` (checking `File Bundling`, dual `sha256`+`md5`
   hashing, the `gdrive-audit` buckets, `rules.yaml`, the secrets filter, and date preservation).

Do not touch or scan my real personal folders without an explicit command — right now we are
only building and testing the tool.
```
