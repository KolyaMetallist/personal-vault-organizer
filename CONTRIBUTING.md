# Contributing to Personal Vault Organizer

`personal-vault-organizer` is a local-first, dry-run-by-default CLI tool that
organizes one person's personal files into a single, versioned vault. It's personal
tooling with a single maintainer, not a community project with a release train - but
bug reports and pull requests are welcome, and review is kept lightweight.

## Ground Rules

> [!WARNING]
> Never bypass `./bin/vault` with direct file operations on vault data, and never
> relax the hard safety rules: zero data loss, dry-run-by-default, File Bundling
> (a signed bundle is never automatically renamed or split), secret handling, and normalized naming for
> ordinary documents. See [`AGENTS.md`](AGENTS.md) for the canonical, full statement
> of these rules - this guide doesn't restate them, and a PR that weakens any of
> them won't be merged.

## Dev Setup

1. Clone the repository:

   ```bash
   git clone <repository-url>
   cd personal-vault-organizer
   ```

2. Create a Python 3.11–3.14 virtual environment and install dependencies (with `uv` recommended):

   ```bash
   uv sync --extra recognition --extra dev
   ```

   Or with `pip`:

   ```bash
   python3.14 -m venv .venv && source .venv/bin/activate
   pip install -e ".[recognition,dev]"
   ```

## Running Tests

Tests are written with Python's `unittest` framework and can be run with either `unittest` or `pytest`:

```bash
uv run pytest
# or
.venv/bin/python -m unittest discover -s tests -v
```

## Linting

Ruff is configured in `pyproject.toml`:

```bash
uv run ruff check scripts tests
```

## Code Style

| Aspect           | Convention                                 |
| ---------------- | ------------------------------------------ |
| Style guide      | PEP 8 (enforced via Ruff)                  |
| Max line length  | 120 characters                             |
| Type annotations | Required on public functions               |
| Docstrings       | Google-style (`Args`, `Returns`, `Raises`) |

Match the style already used in `scripts/` and `tests/` for anything these rules
don't cover.

## Proposing a Taxonomy or Rules Change

The vault's folder structure and classification logic live in two config files. Each
has a git-ignored, personal copy and a committed, generic template:

| Personal copy (git-ignored) | Committed template (what a PR changes) | Purpose                                                                                                       |
| --------------------------- | -------------------------------------- | ------------------------------------------------------------------------------------------------------------- |
| `config/taxonomy.yaml`      | `config/taxonomy.example.yaml`         | The versioned `MyVault/` folder tree (00-99).                                                                 |
| `config/rules.yaml`         | `config/rules.example.yaml`            | Deterministic classification rules, including `never_send_to_llm` and `never_sync_to_onedrive` pattern lists. |

Your own `rules.yaml`/`taxonomy.yaml` will end up with real personal specifics once
customized, so they are never committed; a PR changes the generic `*.example.yaml`
templates instead, using placeholder categories the same way the existing ones do
(`DeceasedFamilyMember`, `BankA`/`BankB`, `PropertyA`/`PropertyB`, ...).

The `taxonomy-architect` agent (`.agents/agents/taxonomy-architect.md`) exists specifically to
draft refinements to these files, by reasoning over aggregate statistics -
`reports/plan/taxonomy_diff.yaml`, `reports/plan/migration_plan.csv`, and `./bin/vault status`
output - rather than by reading individual files. It never edits the YAML itself; a
human applies the parts of its suggestion they accept by hand. If you're proposing a
taxonomy or rules change yourself:

1. Run `./bin/vault plan` to regenerate `reports/plan/taxonomy_diff.yaml`, or otherwise
   identify the statistic or recurring pattern that justifies the change.
2. State that justification in your PR description (for example, "23 files matching
   `*.heic` landed in `99_QUARANTINE_AND_REVIEW`").
3. Edit your real `config/taxonomy.yaml` and/or `config/rules.yaml` locally to
   confirm the change works, then port the same structural change into
   `config/taxonomy.example.yaml` and/or `config/rules.example.yaml` - with
   placeholders instead of your real specifics - for the actual PR.

## Pull Requests

- Keep each PR focused on a single change.
- Add or update tests under `tests/` for any behavior change.
- Update the `[Unreleased]` section of `CHANGELOG.md` for any user-facing change.
