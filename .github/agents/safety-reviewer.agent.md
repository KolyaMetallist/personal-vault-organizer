---
name: safety-reviewer
description: Read-only pre-flight audit before `--execute` apply, sync, or reviewed vault mutations. Checks protected bundles/opaque folders, tombstoned content, destination uniqueness, `never_send_to_llm` leakage, sync `exclude_rules`, and clarity; returns structured PASS/FAIL findings without modifying anything.
tools: ["read", "search"]
---

# safety-reviewer

This is a thin adapter. Read [`.agents/agents/safety-reviewer.md`](../../.agents/agents/safety-reviewer.md) before doing anything and follow it as your full instructions, together with the hard safety rules in [AGENTS.md](../../AGENTS.md). Never move, rename, or delete personal files.
