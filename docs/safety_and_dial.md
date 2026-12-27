# Safety and DIAL

> [!IMPORTANT]
> `apply`, `sync` and every review-apply command write to disk or the network only
> when you pass `--execute` yourself. Every `.command` shortcut either runs in
> dry-run mode or asks for an explicit `y/N` confirmation first.

## Guarantees

- **Dry-run by default.** Commands print what they would do and change nothing
  until re-run with `--execute`.
- **Zero data loss.** Source originals are never deleted, renamed or moved.
  `apply` only clones (`cp -c -p` on APFS) or copies into `MyVault/`; review
  commands move only vault copies.
- **Bundle integrity.** Signed bundles (`.asice` containers, `.p7s` signatures with
  their base file) always travel as a whole and are never renamed automatically.
  A reviewed `signed-apply` may rename them while keeping the signature extension
  chain and the shared base name.
- **Private reports.** Review reports and journals are written with `0600`
  permissions under the git-ignored `reports/`.

## Secret handling

- Files matched by `never_send_to_llm` in `config/rules.yaml` (or flagged in the
  index) never reach `reports/plan/needs_llm.json` or DIAL.
- Files matched by `never_sync_to_onedrive` are excluded from the OneDrive target,
  using the planned destination paths from the index plus the rule-based filters.
  Rebuild and review the plan after changing rules or vault contents; existing
  excluded files on OneDrive are not removed automatically.
- Google Drive uses a separate root and does not apply the OneDrive exclusions.
- The DIAL API key is read only from the macOS Keychain and is never logged,
  printed or hardcoded.

## DIAL recognition

EPAM DIAL is the default vision provider for `plan` and `content-review --recognize`;
other providers can be added behind `scripts/core/ai_provider.py`. To save tokens:

- local extraction (text layer, barcodes, MRZ, OCR) runs first and is sent as context;
- visually identical images share one DIAL call;
- run DIAL commands one at a time — parallel runs hit HTTP 429;
- `content-review --retry-dial` re-sends only failed items.

## DIAL usage and limits

```bash
./bin/vault dial-usage
```

- Queries user limits, usage and the configured model's limits, using the DIAL
  settings and Keychain service from `config/config.local.yaml`; no database needed.
- Saves a new private `reports/dial/dial_usage_<timestamp>.json`; use
  `--report /path/to/new-report.json` for another path. Existing files are never
  overwritten.
- Exits unsuccessfully if the model's limits cannot be retrieved; individual
  endpoint errors are recorded in the report. Availability depends on the DIAL
  server version and permissions.
