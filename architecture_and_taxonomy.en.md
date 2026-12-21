# Architecture of the Personal Digital Archive (`MyVault`) — v1.1

## 1. Infrastructure and Hardware Inventory

*(Baseline register of hardware, storage, and constraints)*

| Node / Hardware                                                          | Role in the system                        | Features and constraints                                                                                                                                                                                                                                   |
| ------------------------------------------------------------------------ | ----------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Work MacBook (employer-issued)**                                       | Primary processing and agent-running node | `Claude Code` ($120/mo on Sonnet), `GitHub Copilot` (1900 tokens/mo), an LLM proxy API ($40/mo, key read from the macOS Keychain). **Note:** `Macintosh HD` has ~74 GB free out of 494 GB — we use `disk_space_guard` and APFS clones (`cp -c -p`).        |
| **Personal MacBook**                                                     | Secondary node and archive mirror         | `Antigravity` (AI Plus, weekly limit). All routine operations run through the single `./bin/vault` CLI and parameterless `.command` files (no SSO/AI required).                                                                                            |
| **External 250 GB drive**                                                | Cold local copy / migration buffer        | Currently NTFS — **reformat to APFS** (GUID Partition Map) after verifying/copying the unique `LABS` folder.                                                                                                                                               |
| **Home NAS**                                                             | Secondary remote backup (3-2-1)           | A static public IP via the router, a forwarded port, SFTP. A NAS vendor's desktop sync client was also found on the Mac — before setting up a new sync, check exactly what it's already syncing, to avoid conflicts. **Risk:** power/internet outages.     |
| **Google Drive (personal)**                                              | Primary cloud mirror and source           | High availability. Contains old snapshots plus unique Google Docs (e.g., travel packing lists).                                                                                                                                                            |
| **Employer OneDrive**                                                    | Backup cloud mirror                       | Archive snapshot **strictly without** unencrypted digital-signature keys, passwords, and sensitive files from `bank` (`never_sync_to_onedrive`).                                                                                                           |
| **Future laptop of the deceased family member (`family_member_laptop`)** | Additional source (read-only)             | Connects later via `source_id: family_member_laptop`. Duplicates are filtered out by SHA-256; unique topics suggest a patch to `taxonomy_diff.yaml`.                                                                                                       |

---

## 2. The Living Taxonomy Principle (`taxonomy.yaml` v0.1 → evolution)

The starting tree below is a **draft**, not a rigid schema. The hierarchy is stored in `config/taxonomy.yaml` and evolves through the cycle:
*scan → recognition and clustering → proposed patch (`reports/taxonomy_diff.yaml`) → your confirmation → schema update.*

### Base structure of `MyVault/` (00–99)

```text
MyVault/
├── 00_INBOX/                       # Incoming items (Downloads, Viber, email) for regular triage
├── 00_README_START_HERE.md         # Main memo: what lives where (for emergencies)
├── 00_CATALOG_INDEX.html           # Auto-generated, self-contained HTML dictionary (search + tree + tooltips)
├── _META/                          # Internal files (SQLite vault.db, logs, configs)
│
├── 01_IDENTITY_AND_PERSONAL/       # STATIC PERSONAL DOCUMENTS
│   ├── 01_Passports_UA/            # Internal (InPass, NewInPass), international passports (2nd..5thPass, AusPass)
│   ├── 02_Bulgaria_EU/             # Blue Card, Bulgarian ID card, address registration, EGN/LNCh
│   ├── 03_Civil_Registry/          # Birth certificate (birth), military ID (army), certificates (Criminal)
│   ├── 04_Tax_IDs_and_Keys/        # Tax IDs (UA/BG), tax digital-signature keys (ENCRYPTED .dmg / 7z ONLY!)
│   └── 05_Photos_for_Docs/         # Official photos for documents
│
├── 02_FINANCE_AND_TAX/             # FINANCE, BANKS, TAXES
│   ├── 01_Bank_Statements/         # Statements by year (Bank A, Bank B, UA banks)
│   ├── 02_Salary_and_Income/       # Income certificates, payslips, invoices (from `bank`)
│   ├── 03_Taxes_UA/                # Tax returns, sole-proprietor filings (FOP/SPD), correspondence with GUGNS (State Tax Service directorate), tax-residency certificates
│   ├── 04_Taxes_BG/                # Bulgarian tax returns, NAP (Bulgarian National Revenue Agency)
│   ├── 05_Insurance/               # Insurance policies (Insurer A, GreenCard, medical/auto)
│   └── 06_Receipts_and_Invoices/   # Receipts, large purchases (Amazon, warranties)
│
├── 03_PROPERTY_AND_AUTO/           # REAL ESTATE AND TRANSPORT (split by property!)
│   ├── 01_PropertyA/               # Apartment at "Property A" (Documents/property_a)
│   │   ├── 01_Ownership_and_Docs/  # Contracts, technical passport, OSMD (homeowners' association)
│   │   ├── 02_Renovation_and_Plan/ # Design plan, the design studio, diagrams, renovation photos (count as data!)
│   │   ├── 03_Utilities_and_Gov/   # Utilities, KhTS (utility company), GUGNS, Ukrtelecom, requests
│   │   └── 04_Messages_and_Logs/   # Correspondence and screenshots of applications
│   ├── 02_PropertyB/               # Apartment at "Property B" (correspondence, utilities, complaints)
│   ├── 03_Other_Property/          # Other property (ownership), land plots
│   └── 04_Auto/                    # Car, inspections, GreenCard, fines
│
├── 04_MEDICAL/                     # MEDICAL (by area)
│   ├── 00_General_and_Checkups/    # General tests, vaccinations, COVID
│   ├── 01_Knee_and_Legs/           # Knee (MRI, CT, reports)
│   ├── 02_Arm_and_Shoulders/       # Arm
│   ├── 03_Abdomen_and_GI/          # Abdomen, ultrasound, GI
│   ├── 04_ENT_and_Nose/            # Nose, ENT, colds
│   ├── 05_Dental/                  # Dental
│   └── 06_Archive_DICOM_MRI_CT/    # Heavy raw MRI/CT archives
│
├── 05_FAMILY_AND_LEGACY/           # FAMILY, INHERITANCE, AND A DECEASED FAMILY MEMBER'S DOCUMENTS
│   ├── 01_DeceasedFamilyMember/    # Structured branch for the deceased family member (from docs/DeceasedFamilyMember and death)
│   │   ├── 00_Identity/            # Passports (nationalPass, internationalPass 2008/2017/2023), tax ID, TPS, Pension, covid, photoNsign
│   │   ├── 01_Estate_and_Death/    # will_DeceasedFamilyMember, Inheritance_start, [registration number redacted], certificates (incl. marriageCert, deathCert_Spouse)
│   │   ├── 02_Pension_PFU_Appeals/ # PFU_appeal (.asice!) [PFU = Pension Fund of Ukraine], burial assistance benefit, PFU_voluntary_review, displacement_status_cancellation
│   │   ├── 03_Court_Case/          # Court case against the Pension Fund of Ukraine (PFU): KASU (Cassation Administrative Court of Ukraine) rulings (.html + .p7s!), statements of claim, responses/objections, appeal, zip archives
│   │   ├── 04_Taxes_UA/            # Land/real-estate tax matters (GUGNS — regional State Tax Service directorate), Povtorna_zayava_DPS (repeat tax-service application), receipts
│   │   └── 05_Bulgaria_Admin/      # Bulgarian certificates and translations (SRS, IAMN, Molba [application], Otgovor [response])
│   ├── 02_FamilyMemberLaptop_Import/ # Future import from the deceased family member's laptop (after deduplication)
│   └── 03_Emergency_Guide/         # Guide for family: where the originals, accounts, and contacts are (no plaintext passwords)
│
├── 06_WORK_AND_EDUCATION/          # CAREER, EDUCATION, CERTIFICATES
│   ├── 01_Education/               # school, diploma, certificates, university
│   ├── 02_Employer_and_Career/     # Employment record, contracts, business trips (incl. 2012), employerTemplates, CV
│   └── 03_Certificates/            # Databricks, AWS SkillBuilder, courses
│
├── 07_TRAVEL_AND_RELOCATION/       # TRAVEL, VISAS, RELOCATION
│   ├── 01_Visas_and_Border/        # Visum, border crossings, TPS
│   └── 02_Trip_Lists_and_Bookings/ # Packing lists (exported from Google Drive), tickets, bookings
│
├── 08_HISTORICAL_LABS_AND_ARCHIVE/ # HISTORICAL DATA (10+ years)
│   ├── 01_Grad_School_and_Student/ # From LABS: PhD studies, student projects, diagrams, schematics
│   ├── 02_Employer_Early_Projects/ # Old work product from LABS (diagram/schematic photos are kept!)
│   └── 03_Hobby_and_Misc/          # chgk, books, Garmin archive
│
└── 99_QUARANTINE_AND_REVIEW/       # Disputed files, "blind" names (42563.pdf, mpdf.pdf) needing review
```

---

## 3. File Naming, Signature Protection, and Date Preservation

1. **Base format for ordinary documents:**
   `YYYY-MM-DD__Category__ShortDescription.ext`
   *(Date priority: date from the text → date from the old file name → `birthtime`/`mtime`.)*
2. **`File Bundling` rule (HARD):**
   * Digital signatures — **`.p7s` + base file** (e.g., `KASU ...ruling.html` and `.html.p7s`), **`.asice`** containers (including already-unpacked macOS folders, `PFU_appeal*.pdf.asice`) — **move only as a whole unit; never split, and NEVER rename**. The meaning is captured in the parent folder's name and in `README.md`.
   * **`.docx` + `.pdf`** pairs and **original + `_compressed`** are kept together as a linked set.
3. **Preserving macOS metadata:**
   * When copying/cloning on macOS, always preserve `birthtime` (creation date) and `mtime` (modification date), so that files from 2012 don't turn into files "created today."
4. **Filtering out regular media:**
   * Ordinary photos/videos (`IMG_*.HEIC`, `IMG_*.JPG`, `*.MOV`, `*.MP4` from `Downloads`/`Documents`) are **not moved** into `MyVault`; instead they are written to `reports/excluded_media_report.csv` for a future photo-archive project.
   * **Exceptions (kept):** document scans, screenshots of applications/correspondence, renovation photos from `property_a/`, technical diagrams and schematics from `LABS/`.

---

## 4. Why Obsidian

`MyVault/` opens in Obsidian as a local **Vault** on top of ordinary folders (PDFs and scans are not converted to anything else). Every `README.md` becomes a clickable note describing where the paper original is kept. **Claude Code** works directly with `.md` files without requiring any plugins.

---

## 5. Harness Strategy, the 4 Agents, and Synchronization

We use the **Script-First, LLM-Second** approach:

* **80% of the work** is done by free, deterministic Python code (the `./bin/vault` CLI): traversal, SHA-256, `File Bundling`, `rules.yaml` rules, APFS cloning, `disk_space_guard`.
* **20% of the intelligent work** is distributed across 4 narrow agents (`agents/*.md`), which **perform no file operations** (`cp`/`mv`/`rm`):
  1. `taxonomy-architect` — proposes `taxonomy_diff.yaml` (from statistics, not from reading thousands of files).
  2. `doc-classifier` — strict JSON only, for the `needs_llm` tail (files like `42563.pdf`, `mpdf.pdf`). Can run through the optional LLM proxy on cheap models (`claude-haiku-5-5`, `gemini-3.5-flash-lite`, `DeepSeek-V4.1-Flash-1017`).
  3. `safety-reviewer` — read-only audit of the migration plan: integrity of `.p7s`/`.asice`, protection of secrets (`never_sync_to_onedrive` / `never_send_to_llm`), clarity for an outsider.
  4. `catalog-curator` — generates human-friendly descriptions in `README.md` and `00_CATALOG_INDEX.html` from the confirmed SQLite data.

**Synchronization (3-2-1):** `rclone` / `rsync` (dry-run by default) for **Google Drive** (primary cloud + Google Docs export), the **external 250 GB APFS drive**, **Employer OneDrive** (no keys or secrets), and the **home NAS** (SFTP; skipped with a log entry when unavailable).
