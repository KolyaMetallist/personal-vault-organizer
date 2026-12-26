# GitHub Copilot instructions for personal-vault-organizer

This repository is a CLI tool, `./bin/vault`, that organizes one person's scattered
personal files into a folder called `MyVault/`. About 80% of the work is deterministic
Python (scan, dedup, classify, copy); the remaining 20% is split across four narrow,
read-mostly agents defined in `.agents/agents/*.md`.

@AGENTS.md

## Copilot-specific notes

- The only sanctioned way to touch files in this project is `./bin/vault`. Do not write
  ad hoc scripts, shell commands, or editor edits that create, delete, move, or rename a
  file outside of it.
- Per-agent Copilot custom-agent adapters live in `.github/agents/*.agent.md`.
- Agent skills are discovered directly from `.agents/skills/*/SKILL.md` (the
  `.claude/skills/` entries are symlinks to the same folders).

> [!IMPORTANT]
> The `@AGENTS.md` reference above is documented to expand for Copilot CLI; other
> Copilot surfaces (Chat, code review, the coding agent) may instead see it as literal
> text. If so, read `AGENTS.md` at the repository root directly before making any
> change - it has the full hard safety rules, the CLI command table, and each agent's
> role.
