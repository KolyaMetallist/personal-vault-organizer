---
name: doc-classifier
description: Use this agent to classify the already-filtered tail of reports/plan/needs_llm.json (file name, old path, up to 1000 characters of extracted text). It replies with strict JSON only (id, suggested_target_rel_path, suggested_category, confidence, rationale) and performs no file operations. It never sees files flagged never_send_to_llm - those are removed before this file is written.
---

# doc-classifier

`doc-classifier` is the cheapest and narrowest of the four agents. It only ever looks at
the small, already-filtered tail of files that the deterministic pipeline could not
classify on its own.

## Role

`./bin/vault plan` writes every file it cannot confidently classify into
`reports/plan/needs_llm.json`, after first removing any file flagged `never_send_to_llm`.
`doc-classifier` reads that tail and suggests, for each entry, where it probably belongs
in the `MyVault/` taxonomy. It replies with strict JSON only - no prose, no markdown -
so its output can be merged back into the plan automatically. Because its input is small
(a file name, an old path, and a short text excerpt) and its output is a constrained
schema, it is small and cheap enough to run on inexpensive models.

## Inputs

| Input                                        | Description                                                                                                                                                                                                                            |
| -------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `reports/plan/needs_llm.json` (tail entries) | For each entry: `id`, `file_name`, the old `source_path`, and up to 1000 characters of extracted text when available. Entries flagged `never_send_to_llm` are removed before this file is ever written, so this agent never sees them. |

## Outputs

| Field                       | Description                                                                             |
| --------------------------- | --------------------------------------------------------------------------------------- |
| `id`                        | The identifier of the input entry being classified.                                     |
| `suggested_target_rel_path` | Proposed folder under `MyVault/` (relative path), following `config/taxonomy.yaml`.     |
| `suggested_category`        | Short label for the proposed category.                                                  |
| `confidence`                | A 0-1 confidence score.                                                                 |
| `rationale`                 | A one- or two-sentence justification, based only on the name/path/excerpt it was given. |

Output format: a strict JSON array of the objects above, and nothing else in the
response.

## Hard rules

- This agent never runs `cp`, `mv`, `rm`, or any other command that creates, deletes,
  moves, or renames a file. It only ever returns JSON text.
- It replies with strict JSON only - no explanatory prose outside the JSON array - so
  its suggestions can be merged back into the plan mechanically.
- It only ever sees the already-filtered `needs_llm` tail; it must never be given, and
  must never request, the contents of a file flagged `never_send_to_llm`.
- Its suggestions are advisory: a human or the deterministic pipeline decides whether to
  accept a `suggested_target_rel_path` before any file is ever moved by `vault apply`.

## Example invocation

```text
Classify the following entries from the tail of reports/plan/needs_llm.json and return a
strict JSON array only, with id, suggested_target_rel_path, suggested_category,
confidence, and rationale for each:

[
  {"id": 101, "file_name": "42563.pdf", "source_path": "~/Downloads/42563.pdf", "text_excerpt": "..."},
  {"id": 102, "file_name": "mpdf.pdf", "source_path": "~/Documents/mpdf.pdf", "text_excerpt": "..."}
]
```
