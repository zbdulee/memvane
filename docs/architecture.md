# MemVane Architecture

기능별 그림과 짧은 해설은 [아키텍처 흐름도 목차](architecture/flows/README.md)를 참고하세요.

This document describes the current runtime architecture of MemVane
(plugin id `memvane`).
It is meant for maintainers who need to change the plugin safely. For user-facing
setup and troubleshooting, start with `README.md`.

## Scope

MemVane is a host plugin that injects project-local wiki context
into agent conversations. Every hook action first classifies the event cwd's
memvane-db route; only a selected route does work. It coordinates:

- host hooks for Claude Code, Codex, and Hermes Agent;
- per-project memvane-db onboarding from minimal `.memvane/settings.json`;
- the Laya wiki index, its off-hook full-scan sync and the local embedding
  runtime;
- recall over the last published wiki index generation;
- optional wiki compile, verify, and dedup workflows.

The main architectural rule is:

> Domain behavior lives in `memvane/`. Host adapters stay thin and translate host
> events into the shared core JSON contract.

## Design Principles

- **Onboarded projects only.** A project is active only when it has a selected
  Laya route, published by the reviewed setup flow. A project without a route
  gets no recall, indexing, compile or learning work; SessionStart shows one
  onboarding notice (a user line and an agent command line) when it has
  `.memvane/settings.json`, unless the user skipped it for that session or
  declined it for that project.
- **Hooks are quiet.** Hook stdout is reserved for host hook payloads or deliberate
  one-time notices. Background work writes to logs.
- **Fail closed on a selected route.** A selected route whose proof fails exits 3;
  there is no fallback to another search path. Empty recall results stay a
  valid no-result state.
- **One core, many hosts.** Claude/Codex command hooks and Hermes Python hooks call
  the same `memvane/` route classifier and `memvane/host/host_response.py`.
- **User-facing control is agent-mediated.** Public docs should guide users to
  ask the host agent in natural language or through exposed skills. Direct
  `memvane/` and `skills/` shell commands are maintainer/debugging interfaces
  unless a user explicitly asks for them.
- **Queue first, work later.** Hooks record durable wakes and queue rows; off-hook
  workers do embedding, sync, compile and verify.
- **Current state only.** This document describes the code paths that are
  true now. Remaining work is listed in `docs/ROADMAP.md`.

## Repository Map

```text
memvane/
  Domain behavior: route classification, selected-route host
  responses, memvane-db install and sync, embedding runtime, runtime wake
  queue and resource admission, wiki compile/verify/dedup, extractor adapters,
  context learning, local web dashboard server and adapters.

hooks/
  Claude/Codex command hook manifests plus the shared dispatcher. The
  dispatcher accepts a `gemini` engine label, but AGY automatic hooks are
  disabled.

hermes_adapter/
  Hermes Agent Python plugin adapter. It maps Hermes callbacks to the same
  route classifier and selected-route responses used by command hooks.

locks/
  Pinned npm lock for the Laya embedding runtime (`locks/laya-embed-runtime`).

skills/
  Manual workflows (setup, query, update, wiki-compile, logs, ui).

ui/
  Local web dashboard frontend (Preact, TypeScript, Vite). Build-time package;
  the plugin serves the committed `ui/dist/` bundle.

tests/
  Repository-wide checks, end-to-end process tests, structure guard and the shared test support.

memvane/<domain>/tests/
  Each domain's unit and integration tests, run by its run.test.mjs.
```

## Runtime Components

```mermaid
flowchart TD
    User[Agent host session]
    Claude[Claude/Codex command hooks]
    Hermes[Hermes Python plugin]
    Route[memvane/journal/route_selection.py]
    Resp[memvane/host/host_response.py]
    Wakes[runtime wake queue memvane/runtime/runtime_work.py]
    Sync[memvane/sync/product_sync_worker.py]
    Resident[memvane/resident/resident_service.py]
    Embed[~/.local/state/memvane/v2/embed-runtime]
    Index[(memvane-db, published generations)]
    Inbox[(.memvane/compile/edit-inbox.jsonl)]
    CompilePass[wake laya-compile: memvane/wiki/compile/selected_execution.py]
    Worker[memvane/wiki/compile/wiki_compile_worker.py]
    CompileQ[(.memvane/compile/wiki-pipeline.sqlite3)]
    Wiki[.memvane/wiki]

    User --> Claude
    User --> Hermes
    Claude --> Route
    Hermes --> Route
    Route -->|selected| Resp
    Resp -->|recall reads| Index
    Resp -->|sync wake| Wakes
    Resp -->|compile hook appends| Inbox
    Resp -->|compile wake| Wakes
    Wakes --> CompilePass
    CompilePass -->|when work may remain| Worker
    Inbox --> Worker
    Worker <-->|source and verify rows| CompileQ
    Wakes --> Sync
    Sync --> Resident
    Resident --> Embed
    Sync --> Index
    Worker -->|cards| Wiki
    Wiki --> Sync
```

## Host Adapter Layer

### Claude and Codex

Claude and Codex use command hook manifests:

- `hooks/hooks.json`
- `hooks/hooks-codex.json`
- `hooks/run-hook`

`hooks/run-hook` accepts:

```text
run-hook <action> <engine>
```

Actions: `recall`, `update`, `update-queued`, `gate`, `posttool`, `index`,
`compile`, `file-change-event`.

The dispatcher resolves the plugin root from its own location, applies
sandbox/headless no-op guards, and classifies the event cwd with
`entry/run.py hook-classify`:

| Route state | Behavior |
|---|---|
| `candidate`, `preview`, `worktree` | `exec entry/run.py hook-serve` (`memvane/host/host_response.py` `main`) |
| `legacy` (no route) | No work, exit 0. On `update-queued` only, one short onboarding notice line for a project with `.memvane/settings.json` (Codex receives it as SessionStart JSON). A second `[memvane] onboarding-answer <JSON>` line gives the agent the exact `setup_entry.py onboarding-skip` (payload session id, kept 30 days) and `onboarding-never` commands as argv and shell strings; a recorded answer (`~/.local/state/memvane/v2/onboarding/<sha256(canonical project root)>.json`, case aliases share one record) hides both lines. |
| `blocked` | exit 3, no fallback |
| `error` (route lookup failure) | recall exits 0 without context; SessionStart reports the lookup failure and does not offer onboarding |

A linked worktree reads its own published view. With no published head it
returns `view_preparing` without context or fallback to another view.
SessionStart and successful edits request the main checkout's sync; recall
does not record a wake. The main owner publishes the main view and then up
to 16 linked worktree views per pass.

### Hermes Agent

Hermes does not read Claude/Codex hook JSON. It uses:

- `plugin.yaml`
- `__init__.py`
- `hermes_adapter/plugin.py`
- `hermes_adapter/core_bridge.py`

Hermes mapping (each call goes through `journal.api.select_route`
and, on a selected route, `host_response.serve_selected`):

| Hermes callback | Bridge function | Selected-route action |
|---|---|---|
| `pre_llm_call` | `recall_context` | `recall` |
| `on_session_start` | `session_update` | `update-queued` |
| `pre_tool_call` | `pre_edit_gate` | `gate` |
| `post_tool_call` | `post_edit_sync` | `posttool`, `index` |

Hermes `post_tool_call` is observer-only. It records a sync wake, but it must
not be documented as equivalent to Claude/Codex posttool context injection.

### Gemini / AGY

The shared dispatcher still has a `gemini` engine label and accepts Gemini-style
event aliases such as `AfterTool`. AGY automatic posttool/index/compile stays
disabled until there is a reliable payload adapter for edited file paths and
stdout behavior.

## Configuration Model

The project file is:

```text
.memvane/settings.json
```

A project uses `.memvane/settings.json`
(see [Project folder](#project-folder)).

Onboarding accepts `name` and optional `skipPaths`, `diagnostics`, `contextLearning`, and `sharedLearning`; any other top-level shape
refuses as `minimal_settings_required`. `memvane/settings/config.py` expands it: the project
root is the raw collection `<slug>` (wiki generation input), `.memvane/wiki`
is the wiki collection `<slug>-wiki`, recall is wiki-only, compile runs the
host builtin extractor in `auto-wiki` mode, and context learning is on. A
selected route binds the resolved settings identity: editing `skipPaths` keeps
it selected, while changing `name` blocks the route as `route_settings_changed`.

Path safety for collection roots is checked by `memvane/settings/resolve_paths.py`.
Post-edit collection selection is handled by `memvane/settings/collection_match.py`, using a
longest-prefix rule so nested collection paths behave predictably. Field-level
details live in [settings](settings.md).

## Main Flows

### 1. SessionStart Update

```text
hooks/run-hook update-queued <engine>
  -> entry/run.py hook-classify
  -> entry/run.py hook-serve (memvane/host/host_response.py main)
       -> record a laya-sync wake (runtime_work) and a session_start compile grant
       -> return one "update queued" notice, then any health notices
       -> Claude and Codex, while edits here become learning cases: one last line
          asking for the host's edit tools (not on `resume`)
```

The hook records only a durable wake. The owner worker
(`memvane/sync/product_sync_worker.py`) performs resource admission, document
embedding through the resident service and the full-scan sync,
then discovers changed raw sources for wiki compile
(`memvane/wiki/intake/wiki_discovery.py`).
### State roots

User-owned paths are resolved by `memvane/kernel/memvane_paths.py`. Installation identity,
route proof and the selected store are bound to the installation state.

### Project folder

Project settings, wiki cards and runtime files live under `.memvane/`.

### Installation trust boundary

A selected installation verifies its journal and selected store before opening the store.

### Hook Budget and Detached Jobs

Every command in `hooks/hooks.json` and `hooks/hooks-codex.json` carries an
explicit host `timeout`: 22 seconds for `recall` and `posttool`, 5 seconds for
`update-queued`, `index`, `compile` and `file-change-event`, 3 seconds for
`gate`. Prompt injection
and the gate stay synchronous; maintenance hooks record a durable job and
return.

The `hook-serve` process (`host_response.main`) arms one absolute monotonic
deadline from `memvane/kernel/hook_budget.py` (SSOT) at entry, before it checks
the route again; the `hook-classify` step of `run-hook` has already finished. The default is 18 seconds; `QMD_HOOK_TOTAL_SECONDS` accepts 2–20
seconds and falls back to the default outside that range. A valid
`QMD_HOOK_DEADLINE_MONO` already in the environment is used as the deadline;
the hook does not export the one it computes. Hermes serves in process and does
not arm a deadline; its recall budget is computed when the reader is entered.

`run-hook` replaces its shell with the selected-route Python process, so a host
timeout kills the work itself rather than a waiting shell.

### 2. UserPromptSubmit Recall

```text
hooks/run-hook recall <engine>
  -> entry/run.py hook-classify
  -> entry/run.py hook-serve (memvane/host/host_response.py main, recall)
```

Hermes reaches the same response through `recall_context`.

Recall verifies the installed route proof, pins one completed index
generation without model work in the hook, searches wiki-role rows only
(lexical and vector), verifies each returned row against the published
generation, and admits a card only when `wiki_card.is_auto_trusted_card`
holds (`status: verified`, `createdBy: memvane` or the earlier plugin name
`qmd-auto-context`, non-empty
`sourceRevisions`). After a source change, the last completed generation
answers until the sync owner publishes a new one, but the final cards (at most
three) are checked against the current source files before injection
(`filter_current_sources` in `memvane/recall/verified_rows.py`): a card is
dropped when a cited source under the checkout's allowed raw roots differs in
SHA-256 or size, is missing or cannot be verified, and the empty slot is not
refilled. Details are in [flow 03](architecture/flows/03-wiki-index-search.md).

#### Reader and store identity

Persisted file and directory identities bind by canonical path, inode and
recorded content and metadata. APFS `st_dev` is boot-local and is not compared
across processes. Sync publishes the main view, then linked worktree views.
A project's first index publishes a lexical generation only. A later pass
that can publish does so with vectors when every embedding set it needs is
stored, or when the head already has the install's vector spec and the changed
cards are filled within the pass; otherwise it publishes the lexical generation
and the vector generation follows once the fill completes. While published
cards still wait for their new bytes, the pass keeps the head and stores the
prepared generation for the next pass.

### 3. PreToolUse Gate

```text
hooks/run-hook gate <engine>
  -> entry/run.py hook-serve (memvane/host/host_response.py main, gate)
```

On a selected route the gate verifies the edit payload and the route proof and
answers `allow` (Hermes: `continue`). A project without a route gets no gate
work.

### 4. PostToolUse Posttool and Index

```text
hooks/run-hook posttool <engine>   -> verified edit, route proof, edit recall tail
hooks/run-hook index <engine>      -> laya-sync wake for the project that owns the edited path
hooks/run-hook file-change-event   -> laya-sync wake after a successful Bash
```

`posttool` verifies the edit and the route proof first, then runs the edit
recall as a failure-silent tail (`memvane/host/edit_recall.py`): the text the
edit added (Write content, Edit/MultiEdit new strings, NotebookEdit new source,
apply_patch `+` lines) searches the selected view, and at most two cards not
yet shown in the session (a 600-token body budget, one ranked card when the
selector does not answer) return as PostToolUse `additionalContext` for Claude
and Codex. The tail answers within 10 seconds of hook entry; a selector past
its deadline or a busy inference service falls back to the ranked card, and a
search past the budget, a proof change or any error answers `{}` with exit 0.
It never records a sync or provider wake. Skipped: tool and dot directories,
`node_modules`, wiki cards, `skipPaths`, lock/minified/map/binary files, added
text under 200 characters, a session without an id, and
`MEMVANE_EDIT_RECALL=off`. Per-session state (cards already shown, including
prompt recall's, and edit-recall times: 60 seconds apart, 12 per hour) is
`<install state root>/edit-recall-sessions/<sha256(session)>.json` (0600) under
a non-blocking `flock`; a held lock skips the call, and idle files go after a
day. Each run writes one `recall.edit` event (`request_id`, injected `cards`,
`selected`, `selection`, `pool`, selector measurement, no edited path or
text). After the answer is flushed the hook hands the pool to the
`learning-capture` child (see `docs/continual-learning.md`). Hermes
`post_tool_call` stays observer-only. The index owner handles durable sync. `index` wakes the same full-scan owner as SessionStart for
edited paths inside the project. For a path outside the project,
`memvane/wiki/intake/external_edits.py` `notify` finds the other selected
project with the most specific raw root that contains it, leaves a bounded hint
(path, content hash, host) in that installation's state and requests that
project's `laya-sync`. The receiving sync owner checks its route and
the current file again. It queues the source when the hint's hash matches the
current file and compile is allowed, and requests the lifecycle pass when the
hint and the current state both say deleted. A path with no
matching root, or with two equally specific ones, is not routed.

### 5. PostToolUse Wiki Compile Enqueue

Goal: turn edited raw/session/source text documents into durable generated wiki candidates
without storing raw transcript content in the hook path.

```text
hooks/run-hook compile <engine>
  -> entry/run.py hook-serve (memvane/host/host_response.py main, compile)
       -> memvane/wiki/intake/wiki_compile_enqueue.py enqueue_payload(pending_only=True)
            -> append to .memvane/compile/edit-inbox.jsonl
       -> memvane/runtime/runtime_work.py request (laya-compile wake)
laya-compile wake
  -> memvane/wiki/compile/selected_execution.py run (lifecycle pass, idle checks)
       -> memvane/wiki/compile/wiki_compile_worker.py, unless the pass already ended
            -> recover_pending_refreshes: edit inbox -> source queue
```

The hook appends only an edit event (event id, time, source relative path,
state, engine) to the inbox and never opens the pipeline ledger. It requests the
wake when it recorded an event and also when recording failed. The worker
absorbs the inbox into `.memvane/compile/wiki-pipeline.sqlite3` and queues a
source job for the newest unresolved event of each source that is still a compile
source and has no job for that event yet. A source job holds metadata only:

- project root;
- source relative path;
- collection name;
- engine;
- trigger.

`memvane/wiki/intake/wiki_compile_enqueue.py` only accepts source text files (`.md`,
`.markdown`, `.mdx`, `.txt`, `.rst`, `.adoc`; `SOURCE_TEXT_EXTENSIONS` in
`memvane/settings/types.py`) in `raw`, `session` or `source` role collections. Any path
with a hidden segment such as `.agents`, `.claude`, `.codex`, `.github`, or
`.memvane` is excluded.

`memvane/wiki/compile/wiki_compile_worker.py` later reads the source file, gathers wiki
orientation context, optionally asks the selected memvane-db index for similar wiki pages, runs the
configured host extractor, and passes candidate JSON to `memvane/wiki/compile/wiki_compile.py`.

The project wiki holds only cards. Orientation context is the bundled card-writing
rules (`memvane/wiki/card/rules/default.md`, or `novel.md` when the project root has a
numbered manuscript directory such as `04_Manuscript/`; a novel-preset wiki directory such
as `characters/` or a legacy `-manuscript`/`-plot` collection also selects it) plus recent
card writes (`wiki.logTail`, rendered as `- <ts> <action> <path> - <title>` from `wiki` events
only). The card catalog is the selected memvane-db index. Card creation, update, deletion and
retirement append one `wiki` event (outcome = action, `reason`, `path`, `title`) to the install
event log `<state root>/events.jsonl` (`memvane/wiki/workspace/wiki_activity_log.py` → `memvane/diagnostics/event_log.py`; see
[Event Log](#event-log)); a project without a selected route logs nothing. The plugin does
not create or read wiki-root `SCHEMA.md`, `index.md` or `log.md`; such files left by
earlier releases stay on disk, are never treated as cards or card targets, are never served
by search, and keep their existing index rows.

The minimal settings model uses the built-in host extractors. The worker
selects the originating host's adapter when known and otherwise tries the
supported host adapters within the configured internal budget.

Built-in adapters run in an isolated temporary cwd with `QMD_SANDBOX=1` so a
nested host CLI does not recursively trigger qmd hooks. Claude and Codex
adapters use no-tools/read-only style flags; Hermes uses its safest one-shot
mode, but may still leave host-local persistence if the host CLI has no
equivalent persistence-off flag.

Wiki cards under `.memvane/wiki` are machine-only: people do not edit them. The
existing handling of non-managed pages and hand-written sections below is current
code behavior, not a contract for new designs (see the
[working rules](dev/contexts/working-rules.md)).

`memvane/wiki/compile/wiki_compile.py` is the deterministic writer. It:

- rejects unsafe paths and transcript-like content;
- resolves targets by explicit `targetPath`, then `canonicalKey`, `aliases`,
  `title`, and finally title slug;
- protects superseded and non-managed pages from silent overwrite;
- writes generated wiki files under `.memvane/wiki`;
- writes new or auto-updated cards as `status: generated` by default;
- refuses a card whose body does not fit the local selector budget
  (`memvane/learning/wiki_card_budget.py`, below) and reports `split-required`;
- enqueues successful generated writes to the auto-verify queue;
- logs merge-needed or rejected candidates as `audit_events` rows of `.memvane/compile/wiki-pipeline.sqlite3`.

Compiler create/update, verifier stamp, source retirement and dedup merge
share one project `CARD_WRITE_LOCK`. Each holds it
from the card state read through the decision and atomic replace/unlink, so
their individually atomic writes cannot be composed from stale revisions.

The verify worker is the automatic second filter for generated cards, not a
human approval step. It rechecks the generated card against its source through
the configured host extractor (accepting faithful, source-grounded summaries and
paraphrases while keeping `fail` for contradictions and `inconclusive` for
truncated sources or ungrounded claims):

- `pass` patches the card to `status: verified` with `verifiedBy`,
  `verifiedAt`, `verifiedMode` and `verifiedBodyHash`;
- `fail` and `inconclusive` preserve the card on a selected route; they do not
  promote it to verified;
- missing CLIs, timeouts or stale jobs preserve the queue item or leave the card
  as `generated` according to the worker contract.
- excluded-folder rejections (`target_source_folder_excluded` /
  `source_folder_excluded`) settle their refresh and compile rows rather than
  looping endlessly.

Recall admits a wiki card only when it is `status: verified`, was created by
the plugin (`createdBy: memvane`, or the earlier plugin name `qmd-auto-context`), and has non-empty compiler-owned `sourceRevisions`. Source
freshness is the index owner's job: it compares source hashes, queues refresh
and regeneration, and publishes each document atomically. Recall searches only
the published generation and checks the cited sources of the final cards.

`generated`, `tentative`, `contested`, `discarded`, and `superseded` remain
excluded. A provenance-free legacy `verified` is `unknown` and drops. Foreign
cards are never trusted or injected, even with `recallVerifiedOnly: false`.
There is no human approval status (`reviewed:` etc.) on automatic cards and no
`wiki-review` skill or agent. The local web dashboard Wiki tab surfaces each
card's latest automatic verify outcome and lets users explicitly queue one-card
re-verify or source re-compile through `memvane/wiki/verify/api.py`, which
still runs through the automatic extractor and verifier. The `merge_needed`
audit log is only a bounded non-trusted collision diagnostic: no candidate is
auto-merged, trusted, or queued for human approval.

`.env` files are not registered as a source. Wiki output makes no
repository-config claim from `prod.env` and no runtime-current claim.

Verify and dedup workers are maintenance paths around this generated wiki state.
They are intentionally fail-open so wiki maintenance does not break normal agent
turns. After each wiki lifecycle run, the same child runs the retroactive dedup
scan (`memvane/wiki/dedup/wiki_dedup_scan.py`): it compares the stored memvane-db chunk-vector
centroids of the sealed head's wiki cards and queues pairs at cosine 0.9 or
above in the ledger's `dedup_pairs` queue. Local lexical search
also supplies candidates from cards outside the published index. The
background reviewer compares queued pairs with the configured wiki CLI.
It archives a duplicate only after publishing the preserved content and
metadata to the keeper.

#### Card Body Budget

The live local selector scores a (user request, card) pair with its checkpoint's
legacy input view, `max_len` 1024 tokens. It reads a card through
`context_learning.compact_input`: everything after the frontmatter (banner,
auto-block markers, summary, hand-written sections). The title and other
frontmatter never enter the pair. A longer pair does not fit the model whole.
`memvane/learning/wiki_card_budget.py` measures the complete, untruncated body that `derive`
returns, so a card the compiler writes is scored whole:

| Part | Tokens |
|---|---|
| fixed question frame (`[CLS]`, question head, options, separators, `User request:` / `Wiki card body:` labels) | 38 |
| card body (`BODY_BUDGET`) | 700 |
| user request room (`QUERY_ROOM`) | 286 |

The request room is a reserve, not a guarantee: a selector request may be up to
2000 characters. Counting request and body apart is one token above the joint
tokenization the selector performs.

Measurement is exact. The body is counted with a selector checkpoint's
`tokenizer/tokenizer.json` through that selector runtime's `tokenizers` library
(`method: tokenizer`). Candidates are the project's own live selector first, then
every other live selector under the user's learning state
(`<learning state>/live-selection/*/live-selector.json`, the same checkpoint
family), so counting works wherever the learning runtime and a selector model
exist. A candidate whose runtime fails (import error, corrupt file, timeout)
yields to the next. A body `derive` refuses as oversized (over 16 KiB) is over the
budget without counting (`method: derive_limit`). A per-character estimate is
never used for a decision: byte-fallback characters (rare Hangul syllables, rare
CJK) cost the tokenizer up to one token per UTF-8 byte. The estimate only sizes
the summary room the extractor prompt states.

The budget is best effort. New and updated cards target it, the extractor gets
one split attempt per compile of a source revision, and the attempt never loses
content: when the split cannot be written whole, the original card is written
(except when the writer itself fails on I/O or its lock, which keeps the
existing `partialCompile` retry).
A card still over the budget is written and the selector scores it by its leading
part (truncated at scoring).

`memvane/wiki/compile/wiki_compile.py` measures the complete file it would write, after lint and
mode checks and before the paid duplicate judge for a new card, and the composed
card (with hand-written sections) for an update. An over-budget card is held back
once: nothing is written, and the candidate ledger row and stdout carry
`split-required` with `size`, `budget`, `method` and `reason`. The reason is
`manual_section_over_budget` when the hand-written sections with an empty summary
already exceed the budget, otherwise `over_budget`. The caller's trusted final
pass, the `--budget-final REASON` flag (a candidate field never requests it),
writes the card anyway and logs `wiki.card` `over_budget_written` (`reason` = why
it is final, `overflow`, `size`, `budget`, `method`). A card no selector runtime
can count is written with `wiki.card` `measure_failed`, and on a machine with no
selector tokenizer at all with `unmeasured`. `--check` predicts the outcome a real
compile would reach (`written`, `candidate`, `merge-needed`, `rejected`)
with no side effect at all: no directory, lock or
ledger is created or touched, so a read-only project can be checked. The paid
duplicate judge and the selected-route pending-replacement checks do not run in a
check. Longer cards are not split
retroactively; their updates follow the same best-effort rule, and verify stamps
and retirement apply unchanged. The `wiki-compile` skill makes the split itself
and then runs once more with `--budget-final` (its wrapper's only pass-through
flag). The verify worker and source retirement patch frontmatter only, and
pending replacement publishes a page this gate already measured.

The compile worker states the budget in the extractor prompt (`payload.cardBudget`:
body 700, summary about 597 after the scaffold). A card held back as
`manual_section_over_budget` is written at once on the final pass (no split can
fix it). For `over_budget` cards the worker re-prompts the same extractor once
with a `split` request naming them; the replacements are split by topic or
category, each with its own `canonicalKey` and the sibling keys in `related`
(frontmatter list, outside the body budget). The re-prompt is one paid
extraction counted against the run's extractor budget. The split is all or
nothing: its parts are written on the final pass only when they fit the
`compile.budget.cardsPerSource` slots the first answer left and `--check`
predicts for every part the outcome it predicts for the original (`written`;
`merge-needed`, `rejected` and `conflict` never qualify, and a guarded-mode part
below `high` confidence that would only become a `candidate` does not match). A
part still over the budget is then written too. Otherwise the original cards are
written on the final pass with the reason (`split_exceeds_slots`,
`split_not_writable`, or, when the split cannot run, `extractor_budget_exhausted`,
`cards_per_source_cap`, the extractor failure such as `resource_deferred`,
`missing_candidates`, `split_empty`). A part whose real write ends otherwise than
predicted (the duplicate judge's `merge-needed`, a write failure) also writes the
original. The worker logs `wiki.card` `split` or `split_unavailable`
(`requested`, `parts`, `written`, `reason`), and the budget path itself is never
retried: one compile costs at most two extractor calls and ends with the cards
stored, so its pending refresh resolves and an initial backfill revision settles
on real cards, except when the writer itself fails on I/O or its lock, which
keeps the existing `partialCompile` retry (and re-extracts on the next run, as
for any card write).

`memvane/wiki/dedup/wiki_dedup_resolve.py` refuses a `merge` whose keeper is over the budget:
the loser stays, the pair is recorded as skipped and the CLI returns
`kept_separate`. The resolver agent measures with
`python3 entry/run.py wiki-card-budget --cwd <project> <keeper> <loser>` before folding.

## Laya Runtime and Embedding

`memvane/resident/resident_service.py` is one per-user process that owns the local
embedding worker for each vector profile and serves every adopted
install through its sealed socket under `~/.local/state/memvane/v2/run/`.
Hooks never load a model.

The embedding runtime lives in `~/.local/state/memvane/v2/embed-runtime`
(`memvane/provider/embed_runtime.py`): `active.json`, `previous.json` and immutable
generations holding Node, node-llama-cpp, the native build and the GGUF model.
A generation comes from an explicit provisioning action. Maintainer
commands (`ROOT` is the installed plugin root):

```bash
python3 -B "$ROOT/entry/setup.py" index-runtime-status
python3 -B "$ROOT/entry/setup.py" provision-index-runtime --approve-index-runtime-download [--provider-model-file <gguf>]
python3 -B "$ROOT/entry/setup.py" gc-index-runtime [--approve-index-runtime-gc]
python3 -B "$ROOT/entry/setup.py" state-cleanup [--all-state] [--approve-state-cleanup <previewSha256>]
python3 -B "$ROOT/entry/setup.py" restore-previous-model --project <project> [--plan]
```

`state-cleanup` lists the install state roots no project selects (each with
its `vector-cache/`) and the unused runtime generations, prints the
`previewSha256` of that list and removes it only when the same value comes
back with the approval; `--all-state` is the explicit request to remove every
per-user root (`memvane/install/README.md`). `restore-previous-model` puts
back the selection model the newest application replaced
(`memvane/learning/README.md`). Background processes (the resident service,
the wake timer, worker and monitor) end on their own once no host has MemVane
installed (`memvane/resident/README.md`).

Provisioning takes Node from `PATH` first, then mise, fnm, nvm, volta, asdf,
Homebrew and system installs, accepting only real binaries (not shims) of
major 22, 24 or 26. It runs `npm ci --ignore-scripts` on
`locks/laya-embed-runtime` (node-llama-cpp 3.18.1 and the prebuilt
`@node-llama-cpp/mac-arm64-metal`) and downloads
`https://huggingface.co/ggml-org/embeddinggemma-300M-GGUF/resolve/a0f9bb7a85ab3b2b2ff2e540b91930b784518576/embeddinggemma-300M-Q8_0.gguf`,
accepted only with sha256
`f470220f84b6235197541352d22f10bf00098a8242c18eaacea9c8a4add557bc`.
`--provider-model-file` uses a local copy of that exact file instead.
The address names the upstream revision that hash belongs to; a branch name
would start refusing every new machine the day upstream replaces the file.

Every byte the product fetches by itself is pinned twice, by an address that
cannot move and by a hash of the same revision
(`tests/structure/static.test.mjs` holds the list):

| Fetched | Where | Address | Hash |
|---|---|---|---|
| Embedding GGUF | `memvane/provider/embed_runtime.py` | Hugging Face `resolve/<commit>` | `MODEL_SHA256` |
| node-llama-cpp and its dependencies | `npm ci` of `locks/laya-embed-runtime` | the lock's `resolved` tarballs (exact versions) | the lock's `integrity` |
| Learning runtime Python packages | `uv pip sync` in `memvane/learning/context_learning/runtime_installer.py` | PyPI, `==` versions | `--hash=sha256` on every line, and the lock file's sha256 |
| Learning runtime CPython | `uv python install` in the same file | chosen by uv for the exact version `PYTHON_PIN` | held by the uv binary, which is matched by version and sha256 |

The Laya repository, release and commit in
`memvane/learning/context_learning/raw.py` are recorded as identity and are
not fetched. Learning and inference processes run with `HF_HUB_OFFLINE` and
`TRANSFORMERS_OFFLINE` set, and tokenizers load with `local_files_only`. GC lists
generations and, with approval, removes those that are neither active, previous,
nor named by any `provider-attestation.json` under `~/.local/state/memvane/v2/installs/*/`
(historical `profileDependencyClosure` rows are ignored). `generations` must be a
real private directory of the user inside the runtime, and GC enumerates and
deletes through its directory descriptor without following links. A generation
that fails (a mount point inside it, a permission error) is reported in
`failed` with `status: partial`, and the generations already removed stay in
the report.

## Concurrency and Isolation

The runtime uses multiple short-lived processes, so the architecture depends on
clear isolation and lock ownership.

### Host State Isolation

Host adapters pass only normalized JSON payloads, `cwd`, and an engine label into
`memvane/`. Core scripts must not rely on a host's private in-memory state. Host
differences belong at the adapter boundary:

- command hook dispatch and sandbox guards in `hooks/run-hook`;
- Hermes callback mapping and observer-only caveats in `hermes_adapter/`;
- engine-specific extractor selection in wiki compile worker configuration.

`QMD_ENGINE` is a label for logging, extractor dispatch, and diagnostics. It
must not become a branch point for unrelated domain behavior unless the host
protocol itself requires different handling.

### Lock Ownership

| Surface | Owner | Purpose |
|---|---|---|
| runtime worker lease | `memvane/runtime/runtime_work.py` (`runtime-worker.lock`) | One UID-global wake dispatcher; it holds only its dispatch lease while waiting. |
| card write lock | `CARD_WRITE_LOCK` (`memvane/wiki/workspace/compile_paths.py`) | Serializes compiler writes, verifier stamp/delete, source retirement and dedup merge per project. |

A failed or deferred sync attempt leaves its wake for the dispatcher to retry
rather than dropping it.

### Optional Workflow Isolation

Wiki compile, verify, and dedup are optional maintenance workflows. They
must remain fail-open relative to normal recall and indexing. A failed extractor,
missing host CLI, stale verify job, or dedup queue issue should leave an audit
record and preserve or drop only the relevant queue item according to that
worker's contract.

Cards start as `generated`; automatic source-consistency verification promotes
good cards to `verified`. Ambiguous collisions are recorded passively in
the `merge_needed` audit log and never become a promotion or human-review state.

## Release Surface

Version and host metadata changes span more than one manifest. Keep these files
aligned when changing release identity or marketplace behavior:

- `package.json`;
- `plugin.json`;
- `plugin.yaml`;
- `.claude-plugin/plugin.json`;
- `.codex-plugin/plugin.json`;
- `.claude-plugin/marketplace.json`;
- `.agents/plugins/marketplace.json`.

`tests/plugin-manifest.test.mjs` requires each manifest version to match
`package.json` and the Codex marketplace plugin source `ref` to equal that
version prefixed with `v`. Before release, run `npm test`.

## Manual Skills

| Skill | Path |
|---|---|
| `setup` | `memvane/app/setup_entry.py` (onboarding, embedding runtime, learning profile) |
| `query` | `skills/query/scripts/query.sh` → selected-route recall |
| `update` | `skills/update/scripts/update.sh` → full-scan laya-sync wake |
| `wiki-compile` | `memvane/wiki/compile/wiki_extract.py` and `memvane/wiki/compile/wiki_compile.py` (selected route only) |
| `logs` | `skills/logs/scripts/logs.py` (read-only views of the install event log) |

`query` and `update` act only on a selected route; a project that is not
onboarded exits 1 with an onboarding notice, and a selected route whose proof
fails exits 3. Manual skills may print diagnostics. Hook paths should stay
quiet.

## Failure Behavior

Expected empty-output cases:

- sandbox or headless mode;
- no selected route (`legacy`), apart from the one SessionStart notice;
- no results after filters;
- edit outside the project's collection paths;
- compile disabled or source outside the raw/session/source text document scope.

A selected route whose proof fails, a blocked route, or a failed route lookup
exits 3 instead.

To see why a recall was empty or degraded, read the install event log
(below) through the `logs` skill:

```bash
python3 -B skills/logs/scripts/logs.py --cwd "$PWD" recalls --limit 10
```

### Event Log

`memvane/diagnostics/event_log.py` appends one JSON line per event to `<state root>/events.jsonl`,
where the state root is the directory of the selected route's install journal
(`journalPath`'s parent; a worktree uses its main route). A project without a
selected route writes nothing, and nothing is written under the project or a
per-user directory.

- **Path safety.** The state root is reached one component at a time from `/`
  without following symlinks; every ancestor is owned by the user or root and
  is not group/world-writable unless sticky, and the state root is owned by the
  user with mode `0700`. The file is opened relative to that directory with
  `O_NOFOLLOW`, created `0600`, and must be a regular file owned by the user.
- **Cost.** One `O_APPEND` write per line, lines capped at 4096 bytes (an
  oversized line halves `cards` and `notes`, then drops `prompt.text`, then
  keeps the envelope alone, and is marked `truncated: true`), no fsync. Past
  4 MiB the file rotates to `events.jsonl.1` and `.2`. `events.lock`
  coordinates writers (shared, from open through write) and rotation
  (exclusive), so rotation never moves a file mid-append. Every lock is
  non-blocking: rotation waits for a later write when a writer holds the
  lock, a writer retries a few times within ~2 ms and then drops the line,
  and a busy refusal counter drops its increment. While rotation cannot get
  the lock, the live file grows at most to twice the rotation size; past that,
  lines are dropped and counted until a writer rotates. A process reuses its
  proven state-root fd after one `fstat` and one `lstat` (the path must still
  name that directory). Files open with
  `O_NONBLOCK|O_NOFOLLOW` and are used only as regular, user-owned files.
- **Reading.** Readers take at most the newest 8 MiB (counting every byte
  read) and skip lines with malformed envelopes. The extractor `wiki.logTail` renders only `wiki` events
  with a known outcome (`created`, `updated`, `deleted`, `retired`), a
  relative path without Unicode control, format or separator characters
  (`Cc`, `Cf`, `Cs`, `Zl`, `Zp`), and a title with those characters replaced
  and capped at 200 characters.
- **Failure.** Writes are best-effort and never raise, print or block a hook.
  A write refused after the state root is proven (shared log lock stays busy,
  unsafe `events.jsonl`, or failed write) attempts to increment `events.refused.json`
  beside it. The writer publishes a complete counter snapshot under nonblocking locks.
  First publication uses a no-replace rename, with a hard-link fallback for unsupported
  platforms or filesystems. Later updates rename a temporary file. The process carries its unwritten count as `dropped` on its
  next written line. A state root that fails the path walk is reported by the
  `logs` skill, so an empty log is always explained.
- **Privacy.** Prompt text and document bodies are not written; a prompt is
  `{sha256, chars}`, as is the bounded extractor stderr tail. Keys naming
  secrets (token, password, secret, credential, api key, authorization,
  cookie) are dropped. See [privacy.md](privacy.md#event-log).

Line envelope (`v` 1): `{ts, v, install, host, session, event, outcome, reason,
ms, ...}`, with `host` one of `claude`, `codex`, `hermes`, `worker`.

### Detailed diagnostics

`memvane/diagnostics/diagnostic_trace.py` records optional raw failure detail into the same
`events.jsonl`. It is off unless the proved route's project settings carry
`diagnostics.enabled: true` (JSON boolean only; see
[settings](settings.md#diagnostics--상세-진단-동의-opt-in)). Consent is re-read on
every capture, checked before formatting and again right before the first write;
turning it off stops new captures but deletes nothing already written. A
capture already past its final consent check may still finish. Only
failure paths that call `capture` record detail; not every failure path does.

When on, the raw text can include exception messages, which may contain
secrets. It is written only to the user-private, rotated install event log
described above.

Kinds:

- `exception` — a Python exception chain (`traceback.TracebackException`, at
  most 64 frames, no locals, shortened frame paths), including its message.
- `origin_stack` — for a warning with no exception: the caller's stack at the
  point the failure was noticed, without this module's own frames.
- `child_stderr_tail` — the last 4096 UTF-8 bytes of a child process's stderr.
  It is a bounded tail, not the child's complete stack; the start of the
  child's output may be missing.

Fragment format: text is capped at 16 KiB, written as up to 96
`diagnostic.part` rows (base64, 180 raw bytes each) and then one
`diagnostic.header` row (`diagnostic_id`, `kind`, `parts`, `bytes`, `sha256`,
`truncated`). The header is written last. A diagnostic whose parts are missing,
rotated away, or fail the length/hash check reassembles as
`incomplete`; a part without a header is never shown.

Reading (`skills/logs/scripts/logs.py`):

- Default text and `--json` never print `diagnostic.part` rows or stored legacy
  `prompt.text`; a `diagnostic.header` shows only its ID and fixed metadata.
- `--details` is the explicit opt-in that reassembles each shown header into
  its raw text (or reports `incomplete` / `unavailable`). Every printed string
  is terminal-escaped (control and format characters become `\xNN`-style
  text); stored bytes are not changed.
- `--register PROJECT` (repeatable) is the tool's only write: it adds the
  project's canonical root and current install ID to the owner-private
  registry `$XDG_CONFIG_HOME/memvane/log-targets.json` (`~/.config` when unset;
  user-owned `memvane` directory without group/other bits, `0600` single-link
  file, `flock` on the file itself; at most 64 targets). It stores no event
  content. Each request reports its own outcome.
- `--all` reads every registered target, re-verifying each against its current
  route, and merges lines in UTC
  order under one 16 MiB read budget split equally between readable targets.
  A target that cannot be read is listed with its fixed reason (`missing`,
  `not_onboarded`, `stale_route`, registry refusals), never shown as empty.
  When the registry row names an earlier install, the current route's log is
  read and the target carries `registration: outdated` and
  `registered_install_id`; only `--register` refreshes the row. `stale_route` is
  a route without a usable state root, or one whose install another registry
  row names or another target already stands for.

| Boundary | Available detail |
|---|---|
| Selected recall hook | Exception chain, or origin stack for the instrumented selector and vector fallback warnings |
| Sync/compile dispatcher | Dispatcher exception; a failed child has at most its stderr tail and a `trace_unavailable` marker |
| Compile verify pass | Exception chain when the selected route still matches the bound install |
| Hermes selected recall adapter | Exception chain if the core has not already logged it and a selected route is available |
| Resident service internals | Existing fixed event codes only when an exception has already been swallowed; no reconstructed cause stack |
| Other hook and adapter boundaries | Existing event codes where available; detailed exception capture is not guaranteed |

| Event | Written by | Outcome / fields |
|---|---|---|
| `recall`, `gate`, `posttool`, `update`, `update-queued`, `index`, `compile`, `file-change-event` | selected-route hook actions (`memvane/host/host_response.py`) | `ok` / `refused` (`recall`: `served` / `empty` / `refused`); `reason` is a fixed refusal code or a final code such as `sync_requested` |
| `recall.edit` | posttool edit recall tail (`memvane/host/edit_recall.py`) | `served` / `empty` / `budget_exceeded` / `refused`; `request_id`, injected `cards` and `selected` (`{path, sha}` card ids), `selection` (`selector` / `default_rank` / `none`), `pool`, `repeated`, `selfCited`, selector measurement (`selectorPairs`, `selectorBatches`, `selectorBatchMs`, `selectorDevice`, ...), lexical shadow signals (`lexicalQueries`, `lexicalHits`, `lexicalTopScore`), `editTarget` (`main` / `linked`); never the edited path or text |
| `learning.capture` | context learning capture | capture status (`stored` / `duplicate` / ...); `viewDiverged: true` when a linked worktree session's pool differed from the main head, with the case's `request_id` and `selection` when the main-view search was stored, else the `reason` |
| `learning.capture.shared` | shared queue enqueue seam (`memvane/learning/context_learning/seam.py`) | emitted when shared `enqueue` returns other than `queued` or `duplicate` (e.g. `queue_full`); `outcome`, `reason`, `stage` |
| `learning.cycle` | learning worker and staged training (`memvane/learning/context_learning/project_worker.py`, `automatic_staging.py`) | `trained` (`cycle`, `trainCases`); `deferred_resource` (inner `reason`, `deferredBy`, `availableMib`, `requiredMib`, `loadPerCpu`, `loadLimit`, `latchPaused`); `failed` (`cycle`, `reason` such as `trainer_failed:<code>`); `blocked` (`cycle`, `reason`, `failures`) from each pass that meets a job no retry will reopen. A `deferred_resource` row whose `deferredBy` is `worker_admission` is a pass the worker's own resource check or scope inventory put off before the teacher and the cycle. A trainer child's failure adds `errorSite`: the `file.py:line function` frames where it rose (at most eight, no message, value or directory). A refused control request is `learning_control_invalid:root`, `:keys` or `:stop_fd` |
| `learning.teacher` | default teacher worker (`memvane/learning/context_learning/default_teacher.py`) | `gold` (`single_pass` or `parked_answer`), `parked` (`resource_deferred` with usage), `pending_review`, `pre_send_rejected`, `provider_refused`, `pass` (waits and queued counts) |
| `learning.score` | prequential scorer (`memvane/learning/context_learning/prequential.py`) | `previous` / `current` / `counts`; operating score metrics plus `caseRows`, `caseLimit`, `gold`, `candidateTrain`, `candidateEval`, `candidateEvalNonEmpty`, `candidateEvalEmpty`; past 30 gold cases the rank baseline `rankCases`, `rankExactRate`, `rankMicroF1` |
| `learning.promotion` | candidate promotion and carry (`memvane/learning/context_learning/prequential.py`, `candidate_close.py`) | `waiting`, `evaluated`, `applied`, `rejected`, `carried` (`cycle`, `carriedFrom`), `superseded` (`closed`), `activation_pending` (a written pointer's activation failed five times in a row; `reason`), `rolled_back` (the owner restored the previous model; `cycle`, `previousCycle`), `rollback_pending` (a worker pass could not finish an interrupted restore; `reason`) |
| `learning.migration` | first default-namespace worker pass (`prompt_retirement.py`, `edit_git_migration.py`) | `prompt_cases_deleted` / migration outcome; `count`, `privateSamples` |
| `learning.rotation` | default-teacher worker pass (`memvane/learning/context_learning/case_rotation.py`) | `deleted` / `nothing_closed` (over the limit, every row still protected; written once per change of the counts the plan depends on) / `deferred` (`reason`); `count` (closed cases deleted), `caseRows` (rows left), `protected`, `limit` |
| `learning.selector.request`, `learning.selector.maintenance` | selector maintenance request and run (`memvane/learning/selector_maintenance.py`) | request `spawned` / `skipped` / `deferred` / `failed` / `completed` (`failures`, `retryAfterNs`); run `started` / `completed` / `deferred` / `failed` with a fixed `reason` and `stage`. A held prepare lease is `deferred` with `reason: learning_prepare_busy` and `busyRetries`; a run that stopped at an unsettled step is `deferred` with `reason: maintenance_incomplete` and `incomplete` (that step's fixed reason). A run that found the interpreter or model directory of the accepted selector gone is `deferred` with `selector_python_missing` or `selector_model_missing`. A wait logs its first `skipped` request only; the next row of another state carries the number of the others in `suppressed` |
| `wiki` | compile, verify, dedup, pending publish, lifecycle, source retirement | `created` / `updated` / `deleted` / `retired`; `reason` (`compile`, `pending_publish`, `verify_retire`, `dedup`, `lifecycle:<code>`, `source_deleted`), `path`, `title` |
| `wake.sync`, `wake.compile` | off-hook dispatcher (`memvane/app/runtime_dispatch.py`) | dispatcher outcome, `generation`, `previousGeneration`; a failed wake whose child process group was not proven gone carries `cleanup: owned_group_unconfirmed`; `wake.sync` of a pass that ran carries `waitMs` and `waitReason` (`dispatcher_idle`, `owner_busy`, `resource_admission`, `retry_backoff`) |
| `index.publish` | off-hook dispatcher | `generation`, `previousGeneration`, `epoch` |
| `vector.cache` | sync owner's arena upkeep (`memvane/sync/vector_cache.py`) | `rebuild` / `compact` / `repair` / `catchup` / `append` / `skipped` / `failed`; `rows`, `sets`, `remaining`, `deadRows`, `bytes`, `ms` (the arena's own work) |
| `resident.adopt`, `resident.drain`, `resident.forced_exit` | `memvane/resident/resident_service.py` | `adopted`; drain `started` (`reason`: `bundle_changed`, `bundle_uninstalled`, `service_root_changed`) / `stopped`; `exited` (`cold_load_hung`) |
| `wiki.card` | `memvane/wiki/compile/wiki_compile.py`, `memvane/wiki/compile/wiki_compile_worker.py`, `memvane/wiki/dedup/wiki_dedup_resolve.py` | `over_budget` (held back for the split; `reason`, `path`, `title`, `size`, `budget`, `method`); `over_budget_written` (written after the split attempt; `reason`, `overflow`, same fields); `unmeasured` (no selector tokenizer, written); `measure_failed` (every selector runtime failed, written; `runtimes`); `split` / `split_unavailable` (source `path`, `reason`, `requested`, `parts`, `written`); `merge_kept_separate` (keeper `path`, `kept`, `size`, `budget`, `method`) |
| `compile.extractor`, `compile.verify_pass` | `memvane/wiki/engines/execution.py` (`run_extractor`), `memvane/wiki/compile/wiki_compile_worker.py` (verify pass) | Extractor stderr as `{sha256, chars}`, written only for a non-zero exit code or a Hermes fallback `reason`. For built-in Hermes generation, `reason` can be `hermes_profile_config_missing`, `hermes_profile_config_unreadable`, `hermes_profile_config_invalid`, `hermes_profile_model_missing`, or `hermes_profile_route_unsupported`. Other extractor stderr events carry `reason: null`. Verify-pass events record the exception class and frame. |

A `recall` event's `reason` is the final outcome (`selected`,
`no_results_after_filter`, `no_candidates`, or a refusal code) and `notes` lists
the diagnostic codes on the way (`laya_vector_*`, `laya_selector_*`,
`laya_recall_proof_retry`, `laya_selector_selected_zero`, ...). It also
carries `cards` (`[{path, sha}]`, exactly the injected cards), `count`,
`candidates`, `selection`, `selection_fallback`, `vector_fallback`, `degraded`
(`worktree`, `reader_endpoint` or `preview`), `store_format` and
`reader_endpoint` (a recall the schema3 reader served), `retry`, `generation`,
prompt-recall search-need probe signals
(`needAtoms`, `needAtomsHit`, `needAtomsRare`, `needRareTopScore`, `needProbeMs`,
`needProbeTruncated`; skipped when `MEMVANE_NEED_SIGNALS=off`; `needRareTopScore`
and `lexicalTopScore` are the best, that is the lowest, bm25), exact vector
search phase timings (`vectorObserveMs`, `vectorOpenMs`, `vectorCardsMs`,
`vectorSnapshotMs`, `vectorBodyMs`, `vectorTotalMs`) and `prompt`
(`{sha256, chars}`).

The only code path that reads the log back is the compile worker's
`wiki.logTail`, which renders `wiki` events alone.

### Log Files

| Log | Location |
|---|---|
| install event log | `<state root>/events.jsonl` (+ `.1`, `.2`) |
| wiki lifecycle | `~/.local/state/memvane/v2/auto-context/logs/wiki-lifecycle.log` (`QMD_WIKI_LIFECYCLE_LOG`) |
| wiki dedup scan | `~/.local/state/memvane/v2/auto-context/logs/wiki-dedup.log` (`QMD_WIKI_DEDUP_LOG`) |
| compile ledger | `.memvane/compile/wiki-pipeline.sqlite3` (`audit_events`: `candidate`, `verify_log`, `merge_needed`, `dedup_deleted`, `discard`, `migration`; read with `entry/run.py wiki-ledger`), hook inbox `edit-inbox.jsonl` |
| context learning jobs | per-user learning state `job-telemetry.jsonl`, `worker.log` |

## Test Strategy

The default test command is:

```bash
npm test
```

Tests are deterministic and run through `scripts/development_guard.py`: the
full run with file concurrency 3 (or 1 when asked), a focused run with 1. They use fixtures, temporary projects and route records,
and sandbox env guards. Useful focused tests:

```bash
npm run test:focused -- memvane/host/tests/run.test.mjs
npm run test:focused -- memvane/recall/tests/run.test.mjs
npm run test:focused -- memvane/provider/tests/run.test.mjs
npm run test:focused -- tests/e2e/recall-e2e.test.mjs
npm run test:focused -- tests/structure/static.test.mjs
npm run lint
npm run quality
```

## Change Checklist

When changing architecture-sensitive code, check these boundaries:

- Does the change keep host adapters thin and `memvane/` as the source of truth?
- Does it preserve quiet hook stdout?
- Does sandbox/headless mode exit before side effects?
- Does a project without a selected route still get no work apart from the one
  SessionStart notice, and does a failed selected proof still exit 3?
- Do Claude, Codex, and Hermes still map to equivalent core behavior where the
  host protocol allows it?
- Does the hook still record only durable wakes and leave model work to the
  off-hook owner?
- If wiki compile changes, are `raw`/`session`/`source` scope, hidden-path rejection,
  cooldown, queue preservation, and protected-page behavior covered?
- Are manual skills still wrappers over core paths rather than alternate
  implementations?
