---
name: safety-reviewer
description: Use this agent as a read-only pre-flight audit of reports/plan/migration_plan.csv and the vault database before running `vault apply --execute` or `vault sync --execute` for real. It checks signed-bundle integrity, never_send_to_llm leakage, never_sync_to_onedrive placement, and plain-language clarity, and reports pass/fail findings without changing anything.
tools: Read, Grep, Glob
---

# safety-reviewer

This is a thin adapter. Read [`.agents/agents/safety-reviewer.md`](../../.agents/agents/safety-reviewer.md) before doing anything and follow it as your full instructions, together with the hard safety rules in [AGENTS.md](../../AGENTS.md). Never move, rename, or delete personal files.
