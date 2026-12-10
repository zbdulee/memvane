# Release Checklist

A release has two layers. The checks before the merge (P1, P2, P5, P6) are
mandatory and block the merge and the release. Everything after the release
runs in the background: CI on the release commit (P3, P4) and the checks on
the installed version. They do not block the merge, the tag, the GitHub
Release or the update, and a failure is fixed by the next patch. There is no
announcement step.

Statuses are `PASS`, `FAIL`, `BLOCKED` and `NOT RUN`. A missing or partial
result is never recorded as `PASS`. Every result is tied to the release commit
SHA and the installed `artifactManifestSha256`, and is judged from event log
rows, process lists and hashes only: never from model output, prompt text or
card bodies. Record a run with the
[gate run template](templates/release-gate-run.md).

## Before the merge

| ID | Check | Evidence |
|---|---|---|
| P1 static | Every host manifest, the marketplace entries and `teacher_model_tiers.RELEASE` carry the version of `package.json` (a test asserts it). The old-bundle compatibility tags are the three previous releases. Document links resolve. When a provider file changed, the known worker/provider SHA pair table holds the previous release. Every external address the product downloads from is pinned and listed (structure tests). The teacher tier table was compared with each host's model documentation (a person records the date). | guard run ids of the manifest and structure tests |
| P2 focused | The changed domains and what they affect, on Python 3.13 and on `/usr/bin/python3` (3.9). | guard run ids |
| P5 real model | The resident embedding smoke below. When the learning cycle path changed, also the real-model learning check. A guard refusal or stop is not a pass. | guard run id |
| P6 independent review | A review of the final patch with no blocking finding. | review document |

The real embedding smoke runs alone on an approved machine:

```bash
npm run dev:guard -- --kind model-test -- node --test --test-concurrency=1 memvane/resident/tests/resident-model-smoke.test.mjs
```

It uses the selected local embed runtime read-only, creates its own disposable
runtime state and sends a synthetic document and query through the resident's
worker startup path. Record `ready`, a guard refusal, or a guard stop
separately.

If the final commit changes after P2 or P5, run them again on the new commit.

## Publishing

Merge, tag the release commit, publish a GitHub Release with compatibility
notes, user-visible changes, upgrade notes and known limitations, then update
the plugin on the working machine and on the smoke account. None of these
steps waits for CI. The update unit is the whole account: the Codex plugin is
not per project, and the per-user resident runs the highest installed version.

## After the release

CI runs on the release commit after the merge:

| ID | Check | Evidence |
|---|---|---|
| P3 CI | Every job green on the release commit, including the macOS arm64 job on the system Python 3.9. | run URL |
| P4 full suite | The CI parts of P3. A remote-host `npm test` in its own unedited worktree only for conditions CI does not cover. | run URL or five guard run ids |

The smoke runs on a separate machine's test account, never on the working
machine. `scripts/release_smoke.py` runs on the operator's machine, reaches
that account over SSH and judges what it reads back. The account holds no
checkout of this repository.

| ID | Where | When | Check |
|---|---|---|---|
| Q1 RS-AGED | smoke account | right before and right after the update | A long-lived install whose stored device number differs from the live one: five prompts that target different cards, plus three edits before and three edits after the update. A sync sample is the pass that first selected one edit's bytes (see below). Stage medians (`pinMs`, `lexicalMs`, `stillCurrentMs`) at most 50 ms, no failed or unindexed `after` edit, and post-update sync median at most `before + max(100 ms, 10% of before)`. Fewer than three bound samples on either side skips the latency comparison and returns `NOT RUN` unless another check fails. When the stored and live device numbers are equal the device item is `NOT RUN`. |
| Q2 RS-core | smoke account | the day of the update | The steps below on a new synthetic project. |
| Q3 first daily check | working machine | the day of the update | Read-only: the SLO summary of the existing installs after the update, no process of an older version, selector maintenance completed, stored and live device numbers per install. |
| Q4 SLO | working machine | 24 hours and 7 days | No `over` line in the SLO summary of the canary and the large project. |
| Q5 affected paths | by change | by change | The scenarios of the changed path (see the table at the end). |
| Q6 full run | smoke account | every minor version | The whole [release agent QA contract](release-agent-qa.md), and a new-machine install: from an account without an embedding runtime, the README steps alone reach the first semantic recall with no manual step. |

A failed item is the first item of the next patch. A defect that stops recall
or can damage data is patched the same day. A release that must be undone is
undone by a higher version, never a lower one. A day when the smoke account
cannot be reached or is not prepared records Q1 and Q2 as `BLOCKED`.

### Q1 RS-AGED

Q1 keeps its own private record directory, the record of the run that
prepared the long-lived fixture (call it `AGED`), apart from the day's Q2
record directory (`Q2`). `AGED/plan.json` holds that fixture's
`remoteFixture`, `cards` and `roles`; `AGED/aged-fixture.json` holds
`installId` (the fixture install's directory name under the account's
`~/.local/state/memvane/v2/installs/`) and `fixture` (the project path on
the account). An interactive Claude Code session runs in the fixture
directory inside the `aged-claude` screen session, prepared as the RS-core
sessions are. Q2 never writes to `AGED`, and Q1 never writes to `Q2` except
for `aged.json`.

Each run picks two labels of its own, 2 to 12 characters of `A-Z` and `0-9`
(below `B1116` before and `A1116` after the update). A label of an earlier run
is never reused: its prompt hashes and attempt records belong to that run.

1. Before the update: `release_smoke.py aged-prompts --out AGED --label B1116`
   writes eight single-line prompts (`B1116-Q1..Q5`, each targeting one card,
   and `B1116-E1..E3`, each asking the `Edit` tool to append a ~300-character
   paragraph with its own mark to the edit card's source).
   `release_smoke.py aged-run --remote USER@HOST --out AGED --label B1116`
   sends them in order. Before each edit it reads the source's SHA-256; after
   it, it waits until that edit is bound (below) or a failed pass is charged
   to it, and records the attempt in `AGED/aged-B1116-attempts.json`.
   `release_smoke.py aged-collect --remote USER@HOST --out AGED --label B1116`
   copies the rows into `AGED/aged-B1116.json` before the update touches the
   install.
2. Update the plugins (the Q2 update step), then restart the `aged-claude`
   session so its hooks are the updated plugin's.
3. After the update: the same three commands with `--label A1116`.
4. `release_smoke.py aged-judge --out AGED --before B1116 --after A1116 --aged-out Q2`
   writes `Q2/aged.json` and prints the item judged from that file.
5. Q2's `verdict --out Q2` reads `Q2/aged.json` into the gate table. Without
   that file Q1 is `NOT RUN` in the gate.

`bind_edit_samples` in `scripts/release_smoke.py` is the one definition of an
edit's sync sample; the waiter, `aged-collect` and the verdict all call it.
An edit is a sample (`bound`) only with all of:

- its attempt changed the source bytes and left its paragraph mark; the
  attempt's revision is the SHA-256 of those bytes (`aged-run` records the
  bytes before and after the edit prompt);
- the session's `index` hook row (`ok`, `sync_requested`) follows the edit's
  last prompt row before that session's next prompt;
- the install store holds the revision for the edit card's source in some
  generation (`s_sources` of the generation, read without writing; `aged-run`
  keeps the generations it saw, because store retention later drops closed
  source rows of old generations);
- the first `wake.sync` row with `outcome: indexed` that names one of those
  generations, whose `previousGeneration` (when logged) does not hold the
  revision, has an `index.publish` row with `outcome: published` naming the
  same generation.

A revision is the new bytes of one attempt and a generation holds one
revision of a path, so a pass that published other bytes (another wake, a
full scan of an unchanged tree, another file's edit, a later pass of the same
bytes) is never an edit's sample, and one pass is never the sample of two
edits. A label sent again counts its last attempt only. The other outcomes
and their effect on the item (`AGED_BIND_STATUSES`):

| Outcome | Meaning | Effect |
|---|---|---|
| `failed` | no generation holds the revision and a failed pass began between this edit's hook and the next edit's hook | `after`: FAIL |
| `unindexed` | the attempt was applied and hooked, and neither its revision nor a later edit's is in the store | `after`: FAIL |
| `store_unreadable` | the store could not be read by the waiter or the collector | `BLOCKED` |
| `merged` | its revision was never selected, a later edit's was (one pass took both) | fewer samples |
| `unlogged` | the store holds the revision but the rows lack the pass that first selected it or its publish | fewer samples |
| `no_edit`, `no_hook`, `not_sent`, `unrecorded` | the bytes did not change or lack the mark, no hook row, no prompt row, or the label was sent without `aged-run` | fewer samples |
| `ambiguous` | one pass first selected two edits' revisions (an inconsistent record) | fewer samples |

Fewer than three samples on either side is `NOT RUN` unless another check
fails. Stage medians use the five question prompts only.

The tolerance `max(100 ms, 10% of before)` is calibrated from 15 same-bundle
fixed-size edits (`sd ~28 ms`, `cv ~5.4%`, 3-sample median spread `~10%`) and
catches regressions over `100 ms` below `1000 ms` and over `10%` above
`1000 ms`. Three edits per phase instead of one add 4 edit turns, about 9 s of
sync work and 1.5 to 2 minutes of sequential send, turn and settlement time
per Q1 run.

### RS-core

Only hooks and natural-language requests move the product forward. The
operator never runs a product entry point or a skill script to advance a step;
reading for the verdict (event rows, hashes, process lists) is allowed.
Sessions are interactive host CLIs inside a terminal multiplexer on the smoke
account, started from a login shell. Headless runs are not used: hooks end
silently there and it is not how the product is used.

The operator starts one `screen` session per host in the project directory,
named `smoke-claude` and `smoke-codex`, in UTF-8 mode and detached, with the
host CLI as the command of a login shell. The tool addresses window 0 of that
session by name. It pastes a prompt, waits until the window changes and
stops changing and, for a short prompt, shows that prompt's own token, then
sends Enter on its own. It reports success only when it observed the paste
and, for a prompt a hook can see, the event row of the prompt's hash. Without
that it exits non-zero and the item is `BLOCKED`. Prompts are one line each,
so the text a multiplexer pastes is the text whose hash the event row
records, and every prompt carries a token of its run, so no row of an earlier
run on the same account matches. Before a send the operator checks that the
session shows its input line and no permission or trust screen: Enter goes to
whatever the window shows.

| Step | What happens | Item |
|---|---|---|
| prepare | The tool checks that the account's shell carries no sandbox or test variable, builds the synthetic project (raw documents, each with one verified card, so onboarding indexes them without a wiki compile) and ships it. | a forbidden variable voids the run |
| update | The operator updates the plugins by the README steps and enables the plugin for the new project the way the README describes for a project. The user approves the Codex hook trust in that account; no agent does it. | RS-UPDATE |
| identity | The installed plugin files are compared with the release commit (product files and version must match; doc-only diffs are noted). | RS-ID |
| model address | The pinned model address is fetched on the account; size and sha256 are read back. | RS-MODELURL |
| sessions | One interactive session per host in the project directory (Codex writes `SessionStart` on the first turn). | RS-HOSTENV: each session's SessionStart row exists; otherwise that host's later items are `BLOCKED` |
| onboarding | A request to onboard the project and apply the plan. | RS-ONBOARD |
| new sessions | The operator ends the two sessions and starts them again: a session started before the onboarding has no SessionStart row in the project's log, and every later item of that host would be `BLOCKED`. | RS-HOSTENV |
| recall | After a searchable generation is published, submit a short prompt and a 12,000 character prompt, each targeting a different card. | RS-RECALL per host |
| repeat | The short prompt again in the same session. | RS-DEDUP |
| edit | A request to append a host-unique paragraph to one file with the host's edit tool (`Edit` or `apply_patch`, never a shell command). | RS-EDIT per host |
| sync | The tool writes, removes and commits exactly the three changed documents and their cards (nothing else in the project is touched, and the commit names only those paths), records the time of the account's newest event row, and asks one host session to refresh the index: a change made outside a hook wakes no sync by itself. In the log of the install that recorded the request it waits for an indexed sync pass and a publish later than the request's row (a following `unchanged` pass stays passing), and exits non-zero without them. A run cut in the middle is run again with the same record directory. Three separate prompts (`P4-added`, `P4-changed`, `P4-deleted`) then target one changed document each. Only a sync pass and a publish later than the recorded time count; without the time nothing is changed. | RS-SYNC |
| verdict | The tool copies the listed fields of the project's event rows and writes the gate files. | — |

RS-RECALL requires at least one candidate. A complete or partial semantic
search passes when it serves the targeted card's path and hash. A complete
search can also pass with an explicit zero-card selection. The long prompt
also needs at least two query chunks.
Time thresholds come from the first run of a version line, which records
values instead of a verdict. A host outage, an expired login or an
unreachable account is `BLOCKED`, and so is every Codex item before the user
approved the hook trust. The tool types prompts only: a directory trust or
edit permission screen is answered by the operator in that session.

The project's learning is off unless a run turns it on; with learning off the
`learning.capture` part of RS-EDIT is `NOT RUN`. The paragraph of the edit
request is longer than the shortest edit that starts an edit recall.

### Affected paths (Q5)

| Changed path | Also run |
|---|---|
| `memvane/learning/**` (cycle, teacher, apply) | the mock end-to-end learning check (in the suite) and the real-model learning proof |
| `memvane/learning/**` (enrollment, renewal, enable) | old-bundle tests; selector maintenance `completed` on every install within 24 hours of the update |
| `memvane/sync/**`, `skills/update/**` | RQA-SYNC-01, RQA-GIT-02 |
| `memvane/wiki/**`, `skills/wiki-*/**` | RQA-WIKI-02; RQA-WIKI-01 after wiki call cost approval (built-in budget defaults) |
| `memvane/install/**`, `memvane/provider/embed_runtime.py`, `locks/**`, `skills/setup/**` | RQA-INST-01, RQA-INST-03, RS-MODELURL |
| `hooks/**`, host manifests, `memvane/route/**`, `memvane/settings/config.py` | all of RS-core and RQA-GIT-02 |
| documents only | RS-ID and RS-RECALL |

## Evidence to retain

Keep the run record (the gate table, `gate.json`, the copied event rows, the
identity and model address records, the SLO outputs) in the private evidence
store. The copied rows hold counts, reasons, times and hashes only. Release
notes carry summaries and hashes, and name every OS or host that was not
verified. The smoke machine and its account are named only in the private
record.

For the read-only checks on the working machine, the maintainer queries below
only read existing files. Substitute the inspected absolute paths and keep the
output without prompt or card bodies.

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -B skills/logs/scripts/logs.py --state-root "$MEMVANE_STATE_ROOT" --hours 24 --limit 100 --json
sqlite3 -readonly "$MEMVANE_STORE" 'SELECT coverage, count(*) FROM s_generations GROUP BY coverage;'
ps -axo pid=,command= | rg 'memvane/.*/(entry/run.py|laya_local_embed_worker.mjs)'
```

An absent event or an incomplete window is `NOT RUN`.
