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
| Q1 RS-AGED | smoke account | right before and right after the update | A long-lived install whose stored device number differs from the live one: five prompts that target different cards, plus three edits before and three edits after the update (three `indexed` `wake.sync` samples each). Stage medians (`pinMs`, `lexicalMs`, `stillCurrentMs`) at most 50 ms, no failed `after` sync, the edits indexed, and post-update `wake.sync` median at most `before + max(100 ms, 10% of before)` (fewer than three `indexed` samples on either side skips latency regression and returns `NOT RUN` unless another check fails). When the stored and live device numbers are equal the device item is `NOT RUN`. |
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

The Q1 collector generates 8 single-line prompts per phase (`<LABEL>-Q1..Q5` targeting five cards and `<LABEL>-E1..E3` each appending a ~300-character paragraph to the edit card) via `release_smoke.py aged-prompts --out DIR --label LABEL --edits 3`. `release_smoke.py aged-run --remote USER@HOST --out DIR --label LABEL` sends each prompt into the remote host screen session and waits after each edit for both `wake.sync` (`outcome: indexed`) and `index.publish` (`outcome: published`) before sending the next edit so pending wakes do not coalesce. `release_smoke.py aged-collect --remote USER@HOST --out DIR --label LABEL` copies `EVENT_FIELDS` (preserving all `wake.sync` outcomes while excluding each edit prompt's own `recall` row from stage medians), reads `reader.project_node` from `journal.sqlite`, and stats the fixture directory. `release_smoke.py aged-judge --out DIR --before B --after A` writes `aged.json` and runs `judge_aged` strictly over `indexed` `wake.sync` rows with finite non-negative `ms`. The tolerance `max(100 ms, 10% of before)` is calibrated from 15 same-bundle fixed-size edits (`sd ~28 ms`, `cv ~5.4%`, 3-sample median spread `~10%`) and catches regressions over `100 ms` below `1000 ms` and over `10%` above `1000 ms`. Collecting 3 edits before and 3 after adds 4 edit turns (+2 before, +2 after) compared to 1+1, adding ~9 s of sync work and ~1.5–2 minutes of sequential interactive screen send, turn, and settlement time per Q1 run.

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
