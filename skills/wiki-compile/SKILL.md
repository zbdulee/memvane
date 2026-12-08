---
name: wiki-compile
description: Use when the user asks to save, compile, promote, or write a durable project/session conclusion into the MemVane wiki. Accepts only compact durable summaries or candidate JSON; never paste a raw transcript.
---

# Wiki Compile

Create or queue generated wiki markdown from a compact durable conclusion.

## Workflow

1. Confirm the target cwd and a compact durable summary. The input should be a short fact/decision/rule/card, not raw transcript.
2. Resolve the plugin root:

   ```bash
   ROOT="${CLAUDE_PLUGIN_ROOT:-${PLUGIN_ROOT:-$(git rev-parse --show-toplevel)}}"
   ```

3. Run the bundled wrapper with JSON on stdin:

   ```bash
   printf '%s\n' '{
     "trigger": "manual",
     "sourceRef": "session:local",
     "durable": {
       "title": "Config layout decision",
       "summary": "Canonical config lives under .memvane/settings.json.",
       "type": "decision",
       "confidence": "high"
     }
   }' | bash "$ROOT/skills/wiki-compile/scripts/wiki-compile.sh" "$PWD"
   ```

4. Report the action from stdout (`created`, `candidate`, `rejected`, `merge-needed`, `split-required`, etc.) and the generated path when present. `deferred` with `reason: pipeline_migration_pending` means the project still holds 1.x wiki state: nothing was written, the background compile worker was woken to convert it, and the same candidate can be submitted again after it runs.
5. `split-required` means the card body is over the local selector budget (`size` > `budget` 700 tokens) and nothing was written yet. Make the one split attempt: split the conclusion by topic or category into several candidates (`{"candidates":[...]}`), each with its own `canonicalKey` and the sibling keys in `related`, never dropping facts or identifiers. Then run step 3 once more with the final-pass flag, `... | bash "$ROOT/skills/wiki-compile/scripts/wiki-compile.sh" "$PWD" --budget-final`: every candidate is written, and one still over the budget is logged as `over_budget_written` (the selector scores it by its leading part). For `reason: manual_section_over_budget` (the existing card's content outside the managed block alone exceeds the budget) skip the split and run the same candidate again with `--budget-final`.

## Input contract

The deterministic implementation path is `memvane/wiki/compile/wiki_extract.py`, which converts compact input into `memvane/wiki/compile/wiki_compile.py` candidate JSON.

Supported compact shape:

```json
{
  "trigger": "manual",
  "sourceRef": "session:local",
  "sourceKind": "session",
  "durable": {
    "title": "Short durable title",
    "summary": "Bounded reusable conclusion, not a transcript.",
    "type": "decision",
    "confidence": "high"
  }
}
```

Also supported: `{"candidates":[...]}` with the same compact fields, plus an optional `related` list naming sibling cards' `canonicalKey`s.

## Safety

- Do not paste raw transcript, role-labeled chat logs, credentials, or temporary progress.
- Query-time recall remains read-only; this skill is an explicit writer path.
- The wrapper honors the project settings (`.memvane/settings.json`) opt-in and `compile.mode` (activation is `mode != "off"`) through core config.
- Card-writing rules live in the bundle: `$ROOT/memvane/wiki/card/rules/default.md` (and `novel.md` for a novel project, e.g. one with `04_Manuscript/` at its root). Read them before composing a summary; the project wiki has no rules file of its own.
- The writer emits `status: generated`; recall serves a card only after auto-verify promotes it to `verified`. A card is never canon either way.
- If the compact input is transcript-shaped, the extractor/writer rejects it and redacts transcript text in the candidate queue.
