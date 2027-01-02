---
name: doc-classifier
description: Fallback read-only classifier for unresolved `reports/plan/needs_llm.json` or `needs_agent_review` entries. Replies with strict JSON only matching `ClassificationSuggestion` and never sees `never_send_to_llm` files.
tools: ["read", "search"]
---

# doc-classifier

This is a thin adapter. Read [`.agents/agents/doc-classifier.md`](../../.agents/agents/doc-classifier.md) before doing anything and follow it as your full instructions, together with the hard safety rules in [AGENTS.md](../../AGENTS.md). Never move, rename, or delete personal files.
