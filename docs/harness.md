# Harness agents and skills

The same rules, skills and agents drive Claude Code, GitHub Copilot and Google
Antigravity. Each harness reads one canonical source directly or through a thin
adapter.

## Where each harness looks

| Item          | Canonical source                 | Claude Code                      | GitHub Copilot                       | Antigravity |
| ------------- | -------------------------------- | -------------------------------- | ------------------------------------ | ----------- |
| Rules and CLI | [`AGENTS.md`](../AGENTS.md)      | `CLAUDE.md` imports it           | `.github/copilot-instructions.md`    | direct      |
| Skills        | `.agents/skills/<name>/SKILL.md` | `.claude/skills/<name>` symlinks | direct                               | direct      |
| Agents        | `.agents/agents/<name>.md`       | `.claude/agents/*.md` adapters   | `.github/agents/*.agent.md` adapters | direct      |

Edit only the canonical files; adapters restate permissions and point back to them.

## Skills

Skills wrap the common workflows in plain language: ask for "scan my files" or
"apply the plan", and the assistant runs the matching `./bin/vault` commands and
summarizes the result.

| Skill                   | What it runs                                                                |
| ----------------------- | --------------------------------------------------------------------------- |
| `vault-scan`            | `./bin/vault scan` + `./bin/vault plan`                                     |
| `vault-apply`           | dry-run summary, then `./bin/vault apply --execute` after your confirmation |
| `vault-intake`          | `./bin/vault intake`                                                        |
| `vault-sync`            | target-specific dry-run, confirmed backup and follow-up dry-run             |
| `vault-passport-review` | local OCR proposal, human check, dry-run, confirmed apply, docs refresh     |
| `vault-content-review`  | private manifest, routes plan and selective renames or moves                |

## Agents

Four narrow, mostly read-only helpers, described fully in [`AGENTS.md`](../AGENTS.md):

| Agent                | Role                                                                    |
| -------------------- | ----------------------------------------------------------------------- |
| `taxonomy-architect` | proposes changes to the folder tree and rules                           |
| `doc-classifier`     | classifies files the rules could not place                              |
| `safety-reviewer`    | reviews plans for data-loss, bundle and secret risks                    |
| `catalog-curator`    | rewords already generated vault `README.md` files, one folder at a time |

No agent moves, renames or deletes files; all file operations go through `./bin/vault`.
