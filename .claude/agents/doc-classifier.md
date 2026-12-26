---
name: doc-classifier
description: Use this agent to classify the already-filtered tail of reports/plan/needs_llm.json (file name, old path, up to 1000 characters of extracted text). It replies with strict JSON only (id, suggested_target_rel_path, suggested_category, confidence, rationale) and performs no file operations. It never sees files flagged never_send_to_llm - those are removed before this file is written.
tools: Read, Grep, Glob
---

# doc-classifier

This is a thin adapter. Read [`.agents/agents/doc-classifier.md`](../../.agents/agents/doc-classifier.md) before doing anything and follow it as your full instructions, together with the hard safety rules in [AGENTS.md](../../AGENTS.md). Never move, rename, or delete personal files.
