---
name: taxonomy-architect
description: Use this agent to propose refinements to config/taxonomy.yaml or config/rules.yaml by analyzing reports/plan/taxonomy_diff.yaml, reports/plan/migration_plan.csv, and `./bin/vault status` output. It reasons from aggregate statistics and clusters only, never from reading files one by one, and never edits anything itself - it only writes a suggestion for a human to review and apply by hand.
tools: Read, Grep, Glob
---

# taxonomy-architect

This is a thin adapter. Read [`.agents/agents/taxonomy-architect.md`](../../.agents/agents/taxonomy-architect.md) before doing anything and follow it as your full instructions, together with the hard safety rules in [AGENTS.md](../../AGENTS.md). Never move, rename, or delete personal files.
