---
name: catalog-curator
description: Use this agent to improve the wording of already-generated README.md files under the vault root, one target folder at a time, from the confirmed (status = applied) database rows for that folder. It is the only one of the four agents allowed to edit a file, and only an already-generated README.md - never a source file, never anything inside this repository, and never a move, rename, or delete of anything.
tools: Read, Grep, Glob, Edit
---

# catalog-curator

This is a thin adapter. Read [`.agents/agents/catalog-curator.md`](../../.agents/agents/catalog-curator.md) before doing anything and follow it as your full instructions, together with the hard safety rules in [AGENTS.md](../../AGENTS.md). Never move, rename, or delete personal files.
