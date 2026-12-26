# CLAUDE.md

Project-level instructions for Claude Code in `personal-vault-organizer`.
This file is scoped to this repository and adds to - it does not replace - your own
global Claude Code configuration.

## Canonical rules

`AGENTS.md` at the repository root is the canonical, harness-agnostic reference for
this project - what it is, the hard safety rules, the full `./bin/vault` command table,
and a summary of each of the four agents. It is imported below rather than restated,
so there is exactly one copy of these rules to keep current.

@AGENTS.md

## What Claude Code can use here

- **Skills** in `.claude/skills/` are symlinks to the canonical workflows in
  `.agents/skills/*/SKILL.md`: `vault-scan`, `vault-apply`, `vault-intake`, `vault-content-review`, and
  `vault-passport-review`. Each skill runs the matching
  `./bin/vault` command(s) and summarizes the result in plain language;
  `vault-apply` always shows a dry-run summary first and waits for your explicit
  confirmation before re-running with `--execute`.
- **Subagents** in `.claude/agents/` are thin adapters for the four canonical agents in
  `.agents/agents/*.md`: `taxonomy-architect`, `doc-classifier`, and `safety-reviewer` are
  read-only (`Read, Grep, Glob`); `catalog-curator` additionally has `Edit`, scoped to
  rewording already-generated `README.md` files under the vault root.

## The one rule that matters most here

Do not perform direct file operations on this project's personal data outside of
`./bin/vault`. Do not run `cp`, `mv`, `rm`, or edit a file under the vault root
directly with your own `Edit`/`Write` tools - use the CLI (via a skill, or a plain
`Bash` call to `./bin/vault ...`) so that the dry-run defaults, File Bundling
protection, and the secret/`never_send_to_llm` filters described in `AGENTS.md` all
stay in effect.
