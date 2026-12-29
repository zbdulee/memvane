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
| P1 static | Every host manifest, the marketplace entries and `teacher_model_tiers.RELEASE` carry the version of `package.json`, and the plugin source `ref` of `.agents/plugins/marketplace.json` is `v` followed by that version (a test asserts both). The old-bundle compatibility tags are the three previous releases. Document links resolve. When the sealed worker or provider adapter changed, the known-pair table holds the worker/provider SHA pair and embedding identity of the previous release. Every external address the product downloads from is pinned and listed (structure tests). The teacher tier table was compared with each host's model documentation (a person records the date). | guard run ids of the manifest and structure tests |
| P2 focused | The changed domains and what they affect, on Python 3.13 and on `/usr/bin/python3` (3.9). | guard run ids |
| P5 real model | The resident embedding smoke below. When the learning cycle path changed, also the real-model learning check. A guard refusal or stop is not a pass. | guard run id |
| P6 independent review | A review of the final patch with no blocking finding. | review document |

The real embedding smoke runs alone on an approved machine:

```bash
QMD_REAL_MODEL_TESTS=1 npm run dev:guard -- --kind model-test -- node --test --test-concurrency=1 memvane/resident/tests/resident-model-smoke.test.mjs
```

It uses the selected local embed runtime read-only, creates its own disposable
runtime state and sends a synthetic document and query through the resident's
worker startup path. Record `ready`, a guard refusal, or a guard stop
separately. Without `QMD_REAL_MODEL_TESTS=1` the test is skipped and the guard
still reports `passed`, so a pass also needs the test report to show `pass 1`
and `skipped 0`.

If the final commit changes after P2 or P5, run them again on the new commit.

## Publishing

Merge, tag the release commit, publish a GitHub Release with compatibility
notes, user-visible changes, upgrade notes and known limitations, then update
the plugin on the working machine and on the smoke account. On the smoke
account the Q1 before-update label is collected first, while the account
still runs the previous release ([Q1 RS-AGED](#q1-rs-aged) step 1), and the
update follows. None of these steps waits for CI. The update unit is the
whole account: the Codex plugin is not per project, and the per-user resident
runs the highest installed version.

### Codex release tag

The plugin source of `.agents/plugins/marketplace.json` names the release tag
in `ref`, so Codex installs the tagged tree and not the default branch head.
The release commit bumps `ref` together with the version. The order is: merge
the release commit, then push the tag on it, with nothing in between.

- Between the merge and the tag push the default branch names a tag that does
  not exist. `codex plugin marketplace upgrade` and `codex plugin add` fail
  there with `git checkout v<version> failed`. An installed bundle stays as it
  is, and a new install is not possible until the tag exists.
- After the tag is pushed, update each Codex install with the upgrade followed
  by `codex plugin add memvane@memvane-marketplace`. The upgrade alone answers
  `already up to date` when the install already read the release commit
  inside the window; `plugin add` clones the `ref` again.
- A same-version re-release moves the tag. Codex clones the `ref` again only
  on `plugin add`, or when an upgrade (Codex also upgrades at startup) finds a
  new head on the default branch. Moving the tag alone changes no install, so
  run `plugin add` on every install to check. The new bytes carry the same
  version number: the code identity changes, and what is bound to the old
  identity (Selector receipts, learning authority) no longer matches.

A default branch commit without a tag change makes Codex clone the tagged tree
again. An install that already holds the tagged tree keeps the same bytes. One
installed from the default branch since that tag goes back to the tagged code.

The Claude marketplace entry is `./`, the marketplace clone itself, and has no
such pin. A new install or a reinstall between releases takes the default
branch head under the last release's version number. `claude plugin update`
keeps an installed bundle of the same version.

### 1.1.19 release note

User-visible changes:

- When the first index of a newly onboarded project is due, it goes ahead of
  the other due work. After three counted failures it returns to the normal
  order, and gets its place back when its backlog reaches a new low. One
  pass is no longer limited to 64 cards, and running work is not
  interrupted. The build status shows the kind and count of the work ahead.
  A project that agreed to diagnostics can read why a first index failed
  through `memvane:logs`.
- When semantic search did not run or was deferred, recall can retry a
  keyword search that found nothing word by word within the search deadline.
  It does not retry when only cards already shown in the session were found.
- The duplicate check over a large wiki continues where it stopped, skips
  cards whose content did not change and stops when it is done. Before
  each paid duplicate verdict the time of the next try is recorded, 600
  seconds ahead by default and doubled on each further try up to 3 hours, so
  a verdict that could not be saved is not asked again at once.
- The background processes share one result of the host's plugin list, so a
  list command that does not answer is not waited for by each of them.
- While the project's Git or `skipPaths` policy cannot be read, a waiting
  review stays as it is with no paid call, and continues once the policy is
  readable. A retroactive review plan leaves out cards of excluded sources.
- A review resumed by an engine environment change has an upper limit of paid
  calls. A review that ends without an answer gets one correction review or
  closes with a reason per cause, depending on the evidence.
- Codex runs for the wiki are read-only with the shell, web search and other
  tools turned off by configuration. The tools that remain are listed in the
  [wiki engines README](../memvane/wiki/engines/README.md).
- The weekly, session and spend limit messages of Claude pause that engine's
  queue until the reset time, or until a backed-off recheck when the message
  has no readable reset time.
- A wiki lint counts broken or ambiguous `related` links, duplicate
  identities and unreadable cards with no paid call, and the dashboard
  Overview shows the counts. See the
  [wiki lifecycle README](../memvane/wiki/lifecycle/README.md#위키-lint).
- On macOS the index of a project folder moved within the volume of the
  install state, the Trash included, is kept. When the index was already
  cleaned up, the project can be onboarded again at its new path. The
  conditions are in the [install README](../memvane/install/README.md).
- The dashboard has one light theme and a one-column Overview. On a wide
  window the Wiki page shows the card list on the left and the card on the
  right.
- While only the same unsettled renewals remain, an account-wide Selector
  check that trains nothing is held for 24 hours.
- Checking the sealed embedding runtime takes less CPU time.

Upgrade notes:

- No index rebuild or new extraction is needed. The embedding provider, the
  worker and the embedding identity are unchanged.
- The Codex marketplace entry names the release tag. Update a Codex install
  with the marketplace upgrade followed by
  `codex plugin add memvane@memvane-marketplace`
  ([Codex release tag](#codex-release-tag)). `plugin add` also enables an
  install that was disabled.
- Installations with older hooks or workers still running after the update
  are unsupported. 1.1.18 refuses a cleanup record that carries the new
  reason `project_relocated`.

Known limitations:

- The recall, indexing and learning of a moved project stay stopped until the
  folder is moved back or the project is onboarded again. Linux keeps the
  index only for a rename inside the same parent folder, and a move to
  another volume is not detected on any system.
- A paid duplicate verdict is lost when the index work holds the owner lock
  right after the call. The pair is judged again after its interval.
- When the Git policy cannot be read while a changed source of a project
  with `skipPaths` is compiled, that compile can end without writing the
  card, and an extraction already paid for can be discarded. Once the policy
  is readable, editing the source or a manual recompile tries again.
- A review whose policy read fails right after an index request can wait
  until the next session.
- A waiting review stays deferred for the rest of a bundle version when a
  dependency outside the environment hash, such as a wrapper interpreter,
  recovers after the first recheck.
- A review that ends with no call leaves its card out of default recall, and
  the card page offers no single re-review. A source change or a manual
  recompile reviews it again.
- A process stopped after a paid review response and before the verdict is
  saved can make one more call. A rerun after the CLI rejects the effort
  option can discard one paid response.
- One card revision can take up to 4 paid review calls per engine when the
  verifier CLI environment keeps changing and calls keep failing, and up to
  16 when transport failures are mixed in. These limits hold for a review
  history that starts under 1.1.19; a review 1.1.18 already resumed can be
  resumed once more after the update. The count starts again after a
  manual review, after a missing card returns, and after retention removes
  the closed review jobs (`TERMINAL_RETENTION_NS`).
- `review_no_unreturned_entry` means no unreturned entry was found in the
  remaining records, not that none happened.
- A batch the account-wide Selector trained for other projects waits while an
  apply journal of an unsettled namespace is open. See the [learning README](../memvane/learning/README.md).
- When no model is configured for Hermes wiki generation and the profile
  `config.yaml` is a symbolic link, generation uses the Hermes default model.
- Retained card-life transition and lineage rows accumulate with no pruning.

## After the release

CI runs on the release commit after the merge:

| ID | Check | Evidence |
|---|---|---|
| P3 CI | Every job green on the release commit, including the macOS arm64 job on the system Python 3.9. | run URL |
| P4 full suite | The CI parts of P3. A remote-host `npm test` in its own unedited worktree only for conditions CI does not cover. | run URL, or the guard run id of every part the run requested |

The smoke runs on a separate machine's test account, never on the working
machine. `scripts/release_smoke.py` runs on the operator's machine, reaches
that account over SSH and judges what it reads back. The account holds no
checkout of this repository.

| ID | Where | When | Check |
|---|---|---|---|
| Q1 RS-AGED | smoke account | right before and right after the update | A long-lived install whose stored device number differs from the live one: five prompts that target different cards, plus three edits before and three edits after the update. The operator judges Q1 (`PASS`, `FAIL` or `BLOCKED`) from the evidence: each edit's arrival record, the recall stage values and the hook log. After the update the stage medians (`pinMs`, `lexicalMs`, `stillCurrentMs`) are at most 50 ms, no `wake.sync` pass failed, and every edit's own new bytes reached the pinned fixture view's head (see below). The tools collect that evidence and compute a reference value; `gate.json` keeps it under `informational`, and it is never part of the judged items, the `verdict` exit code or the release conditions. When the stored and live device numbers are equal the device item is `NOT RUN`. |
| Q2 RS-core | smoke account | the day of the update | The steps below on a new synthetic project. |
| Q3 first daily check | working machine | the day of the update | Read-only: the SLO summary of the existing installs after the update, no process of an older version, selector maintenance completed, stored and live device numbers per install. |
| Q4 SLO | working machine | 24 hours and 7 days | No `over` line in the SLO summary of the canary and the large project. |
| Q5 affected paths | by change | by change | The scenarios of the changed path (see the table at the end). |
| Q6 full run | smoke account | every minor version | The whole [release agent QA contract](release-agent-qa.md), and a new-machine install: from an account without an embedding runtime, the README steps alone reach the first semantic recall with no manual step. |

A failed item is the first item of the next patch. A defect that stops recall
or can damage data is patched the same day. A release that must be undone is
undone by a higher version, never a lower one. A day when the smoke account
cannot be reached or is not prepared records Q1 and Q2 as `BLOCKED`.

### Preparing AGED

Q1 needs one long-lived fixture on the smoke account. It is prepared once
and kept across releases. Its install is onboarded by the bundle of the
release before the first release it checks: the README install takes the
marketplace's current version, so the fixture is prepared before the release
under test is published. A release day without a fixture onboarded that way
records Q1 as `BLOCKED`. The fixture project lives on a disk image volume, so
its device number can differ from the one the install stored without a
reboot: a volume's device number comes from the disk node it gets when it is
attached, and attaching a small spacer image first gives it another node
while its inodes stay the same.

The commands run on the operator's machine from a checkout of this
repository, as `python3 -B scripts/release_smoke.py <command> ...`. The
account's host and paths come from the operator's private setup and are
passed as arguments: `USER@HOST`, `IMAGES` (the absolute directory on the
account that holds the disk images and their mount points) and `NAME` (the
fixture image name). `AGED` is the private record directory on the
operator's machine and `NEW` the commit of the release under test. `PREV` is
the commit of the bundle the fixture's install got at preparation: the
Claude marketplace entry serves the default branch, so between releases that
is the branch head at install time, and its `plugin.json` version is the last
release's.

`aged-volume` reads each volume as `attached` (hdiutil lists that image at
its mount point and the mount point's device is the image's disk node),
`detached` (hdiutil does not list the image and the mount point is a
directory on its parent's device) or `unknown` with the reason. It changes
nothing from an unknown state and never detaches while the `aged-claude`
session runs. Right before a detach it reads the volume again and detaches
the image's own disk node from that read; a volume that changed in between
stops the run as `unknown`. A session listing (`screen -ls`) it cannot read
stops the detach as `blocked`. It prints `"ok": true` (exit 0) only when
every step passed; otherwise `stopped` names the step and the reason
(`unknown`, `blocked`, `session`, `busy`, `failed`, `leftover` or
`overlap`). A `leftover` or `overlap` stop changes nothing and also prints
the `paths` it found and a `guide`. One run at a time
holds `AGED`. `aged-volume --action state` prints both volumes, also while
`create` has not finished.

The tools rely on three operator rules. Nothing outside `aged-volume`
attaches or detaches the AGED images while the preparation or a Q1 run is
in progress. The `aged-claude` session keeps the window numbers it started
with: no window is renumbered, and no other window becomes window 0. The
AGED volumes and their image paths are used only by the one operator who
runs these commands, and while a command runs no other process creates or
changes the volume's `fixture`, a `.fixture-moved-*` directory or an image
path. When that rule is broken, `create` can overwrite or reuse another
person's directory or image.

`aged-bundle` checks the bundle the `aged-claude` session runs and writes
`AGED/bundle-CHECK.json` (`CHECK` names the check). Without `--commit` it
compares with the install commit recorded in `AGED/aged-install.json`; a
check that prints `"status": "PASS"` records its commit there. It reads
`--commit` (a SHA, tag or branch) once, as the full commit SHA it names in
the operator's checkout at the start, and takes that SHA for the version,
the file comparison and the record. It refuses a
commit whose `plugin.json` version is not the newest release tag the commit
contains, and while no install commit is recorded (the preparation) a
commit whose version is not the version of the release `prepare` recorded
in `AGED/plan.json` (`BLOCKED` before anything is read). It takes the one
enabled project-scope MemVane entry of `claude plugin list --json` in the
fixture whose `projectPath` is the fixture and the one `screen` session
named `aged-claude`. The session's window 0, where prompts are pasted, must
run one `claude` process whose working directory is the fixture and which
marks that entry's `installPath` and no other MemVane bundle root in the
plugin cache as in use. Every file of that root must be the commit's file,
documents included, and its `package.json` version the commit's. With
`--label` it also reads the install log's
`recall` rows of the label's five question prompts and of the three edit
prompts of the label's attempt record (`promptSha256`): each prompt has a
row and every row carries the commit's `pluginVersion`. It prints
`"status": "PASS"` (exit 0) only when all of that holds; an entry, process,
root, file or row it cannot read is `BLOCKED`, and other bundle files are
`FAIL`.

1. Ship the fixture into a new record directory:
   `prepare --remote USER@HOST --commit TAG --out AGED`, `TAG` the commit of
   the last release's tag. It records that commit in `AGED/plan.json`; the
   onboarding bundle check in step 3 takes only a bundle of that release's
   version. It writes
   `AGED/plan.json` (`cards`, `roles`, `remoteFixture` and the RS-core
   prompts). A non-empty `forbiddenEnv` leaves the fixture unshipped (exit 1).
2. Move it onto a volume:
   `aged-volume --remote USER@HOST --out AGED --action create --images IMAGES --name NAME`.
   It creates the fixture and spacer images, attaches the fixture image,
   moves the shipped fixture onto it, sets `remoteFixture` in
   `AGED/plan.json` to the fixture's path on the volume and prints it as
   `fixturePath`. An `.aged-owner` file beside each image name holds the
   token of `AGED/aged-volume.json` before the image is made, and an
   `.aged-made` file with the token and the image's inode is written once
   `hdiutil create` succeeds. It refuses an image name whose `.aged-owner`
   file is missing or names another token, and reuses only an image whose
   `.aged-made` file names the token and the image's inode. An image
   without that `.aged-made` file, or with one that names another token or
   inode, stops the run as `leftover`. `AGED/aged-volume.json` keeps the
   shipped fixture's path (`source`) from the first run. The fixture is
   copied into a temporary directory of the run on the volume, compared
   with the shipped fixture and renamed into place; the shipped fixture is
   then renamed to `.fixture-moved-<token>` in its directory and kept. A
   resumed move finishes only when the volume fixture and that kept copy
   are both there and the same. Any other set of the shipped fixture, the
   kept copy, a `.fixture-dropped-<token>` directory and the volume fixture
   stops it as `leftover`, and a path that is the volume fixture itself
   (the same path, a link to it or the same inode) as `overlap`. `create`
   removes no image, shipped fixture or kept copy; a copy that stops
   removes only the run's own temporary directory. A stopped run resumes
   with the same command and no `--images` or `--name`.

   After a `leftover` or `overlap` stop the operator reads
   `aged-volume --action state` and the listed `paths`, cleans them up in
   this order and runs the same command again. An image is this record's
   only when its `.aged-made` file names the token of
   `AGED/aged-volume.json` and the image's inode; `create` reuses such an
   image and does not stop on it. A copy of the fixture is checked against
   `AGED/fixture-tree`, the bytes `prepare` shipped: it holds the same
   files with the same SHA-256 and no other file outside `.git`. A copy
   that fails the check can be the incomplete copy a stopped run left, so
   it is never renamed back; the operator starts a new fixture from step 1
   with a new record directory and a new `NAME` instead.
   1. An image the stop names: its owner is not confirmed, so the operator
      does not delete it. When the shipped fixture or its kept copy exists
      and passes the check, the operator moves the image and its
      `.aged-made` file out of `IMAGES` (or renames them to names `create`
      does not use) and keeps them, and keeps the `.aged-owner` file.
      Otherwise the image may hold the only copy of the fixture: it stays
      where it is and a new fixture starts from step 1.
   2. A volume fixture that is empty or differs from the shipped fixture
      or the kept copy: delete the volume fixture. A kept copy is renamed
      back to the shipped path only when it passes the check.
   3. A shipped fixture beside a volume fixture with the same content:
      rename the shipped fixture to `.fixture-moved-<token>`.
   4. A `.fixture-dropped-<token>` directory with no volume fixture left:
      rename it back to the shipped path only when it passes the check.
   5. An `overlap` path: remove the link at the shipped path, or set
      `source` in `AGED/aged-volume.json` to the shipped fixture's path.

   Once step 6 has passed, the operator deletes the kept
   `.fixture-moved-<token>` directory and, when it is empty, its parent.
   `aged-send` stages prompt files and window
   hardcopies in the parent of `remoteFixture`, the volume root, outside the
   project.
3. In the fixture directory on the account, install the Claude plugin at
   project scope by the README steps and start the `aged-claude` session the
   way the RS-core sessions start (`screen` in UTF-8 mode, detached, with
   `claude` as the command of a login shell). Answer the folder trust screen
   in the session. Then
   `aged-bundle --remote USER@HOST --out AGED --commit PREV --check onboard`
   passes and records `PREV` as the install commit; otherwise the
   preparation stops. `PREV` is the head of the account's marketplace clone
   right after the install, and its `plugin.json` version is the version of
   `TAG`.
4. Onboard, in this order:
   1. Check that the session shows its input line and no permission or
      trust screen.
   2. `aged-send --remote USER@HOST --out AGED --prompt P0` exits 0 and
      prints `"pasted": true` and `"submitted": true`. No hook row can
      confirm P0, so `row` stays `null`.
   3. The operator answers the setup's approval screens in the session
      until the setup reports the activation as `selected`.
   4. The fixture's `.memvane/route.json` has `"status": "active"` and an
      `installId`. That install's log
      (`~/.local/state/memvane/v2/installs/<installId>/events.jsonl`) gets an
      `index.publish` row with `outcome: published`, the RS-ONBOARD
      evidence: the RS-ONBOARD item looks only for such a row and does not
      compare its time with P0. This preparation waits at most 30 minutes
      after the P0 send, a limit of its own. Without the row by then the
      preparation stops there and the operator reads the cause from that
      log.
   5. Write `AGED/aged-fixture.json` as
      `{"installId": "<installId>", "fixture": "<fixturePath>"}`.

   A stopped onboarding resumes in the same fixture and `AGED` once the
   cause is fixed: from substep 1, sending P0 again. A new fixture starts at
   step 1 with a new record directory and a new `NAME`: `prepare` refuses a
   record directory that already holds a shipped fixture.
5. Age the device number. Quit the `aged-claude` session, then
   `aged-volume --remote USER@HOST --out AGED --action age`. It detaches the
   fixture image, attaches the spacer when it is detached (detaches it when
   it is attached) and attaches the fixture image again. It keeps the spacer
   target in `AGED/aged-volume.json` until the last step passes, so when it
   stops with `busy` the operator waits for the background index work to
   end and runs the same command, which resumes at the step that stopped.
   A spacer whose state is `unknown` before the run chooses its target
   stops the run before any change, with `stopped` naming the step
   `["read", "spacer"]` and the reason `unknown` (exit 1).
   An `unknown` or `failed` stop is read from `stopped` and the volume state
   before anything else runs. Then start the session again as in step 3.
6. Check the fixture with a label used only for this check, never a release
   label (below `LABEL`): `aged-prompts`, `aged-run` and `aged-collect` of
   the Q1 steps with `--label LABEL`. The fixture is ready when all of these
   hold:
   - `aged-run` exits 0 and prints `"ok": true`;
   - `AGED/aged-LABEL-attempts.json` has a `pin` object and a `view`, no
     `viewError`, and `edits` holds `LABEL-E1`, `LABEL-E2` and `LABEL-E3`,
     each with the state `arrived` and an `attempt` equal to the file's
     top-level `attempt`;
   - `aged-collect` prints `"edits": {"arrived": 3}`, `"blocked": null` and
     `"syncFailed": 0`;
   - `storedDev` and `liveDev` of `aged-collect` are both integers and
     differ.

   `storedDev` comes from the reader record's `project_node` in the
   install's `journal.sqlite` only when it is a `[device, inode]` pair of
   integers; otherwise it is `null` and `storedError` names why (no
   journal, no reader record, a record that is not JSON, or another
   `project_node`): compare the `installId` of `AGED/aged-fixture.json` with
   the fixture's `.memvane/route.json` and check that the activation reached
   `selected`. `liveDev` is the fixture's own device number; when the
   fixture path cannot be read, `aged-collect` exits with an error instead:
   check `fixture` in `AGED/aged-fixture.json` and the `aged-volume` state.
   Two equal integers mean the volume got its old disk node: repeat step 5,
   which flips the spacer, then check with a new label. The check leaves
   three paragraphs in the edit card's source; later labels append after
   them.

A machine restart detaches both images. Before the next label,
`aged-volume --remote USER@HOST --out AGED --action attach` attaches the
spacer, then the fixture image, and the `aged-claude` session starts again.
When old smoke runs are cleaned from the account, the AGED images, their
`.aged-owner` and `.aged-made` files and their mount points under `IMAGES`, the fixture on the volume and its install
directory `~/.local/state/memvane/v2/installs/<installId>/` are kept, and
so is the kept `.fixture-moved-<token>` copy until step 6 has passed.

### Q1 RS-AGED

Q1 uses a private record directory for the long-lived fixture (`AGED`, see
[Preparing AGED](#preparing-aged)), apart from the day's Q2
record directory (`Q2`). `AGED/plan.json` holds that fixture's
`remoteFixture`, `cards` and `roles`; `AGED/aged-fixture.json` holds
`installId` (the fixture install's directory name under the account's
`~/.local/state/memvane/v2/installs/`) and `fixture` (the project path on
the account). An interactive Claude Code session runs in the fixture
directory inside the `aged-claude` screen session, prepared as the RS-core
sessions are. Q2 never writes to `AGED`, and Q1 never writes to `Q2` except
for `aged.json`. `release_smoke.py` below runs on the operator's machine as
`python3 -B scripts/release_smoke.py` from a checkout of this repository.

Each run picks two labels of its own, 2 to 12 characters of `A-Z` and `0-9`
(below `B1116` before and `A1116` after the update). A label of an earlier run
is never reused: its prompt hashes and attempt records belong to that run.

1. Before the update, while the account still runs the previous release
   (its MemVane processes, listed as for the RS-UPDATE evidence, run only
   that version),
   `release_smoke.py aged-bundle --remote USER@HOST --out AGED --check B1116-root`
   passes against the recorded install commit ([Preparing AGED](#preparing-aged)). Then
   `release_smoke.py aged-prompts --out AGED --label B1116`
   writes eight single-line prompts (`B1116-Q1..Q5`, each targeting one card,
   and `B1116-E1..E3`, each asking the `Edit` tool to append a ~300-character
   paragraph to the edit card's source).
   `release_smoke.py aged-run --remote USER@HOST --out AGED --label B1116`
   sends them in order. It first rewrites the edit prompts with a fresh
   attempt id: each paragraph carries a mark made of the label, the edit
   number and that id, and names the source path and the edit number, so the
   bytes an edit leaves were never published before. It then pins the
   fixture: the install journal's selection (this install, its scope, store
   incarnation and store file, serving the fixture project), the checkout
   (root and branch key) and the store's one `views` row of that checkout's
   worktree (`worktrees.canonical_root`) and branch key. The pin also keeps
   the product's log refusal count (`events.refused.json`). For each edit it
   reads the pin, the source and the pinned view's head right before the
   prompt, sends the prompt, and waits until that view's head holds the new
   bytes the edit left at a later ordinal than before the edit; the next edit
   is sent only after that arrival. Every observation must show the same pin.
   It records the attempt in `AGED/aged-B1116-attempts.json`: the attempt id,
   the pin, the view, the refusal count and per edit the attempt id, prompt
   SHA and mark it was made for, the observation before it, the bytes it left
   and its arrival (view, generation, ordinal, time). No log row settles the
   wait and no other view's head counts.
   `release_smoke.py aged-collect --remote USER@HOST --out AGED --label B1116`
   copies the rows into `AGED/aged-B1116.json` before the update touches the
   install. It matches each edit record to the plan's edit prompt of the
   same name: a record of another attempt, prompt SHA or mark becomes
   `attempt_mismatch`. It reads the install log with its rotated generations
   (`events.jsonl.2`, `.1`, then the live file) after the observation window
   of the last edit prompt has ended (it waits for the rest of the window
   once) and checks the span. Then
   `release_smoke.py aged-bundle --remote USER@HOST --out AGED --check B1116-rows --label B1116`
   passes: the session still runs the previous bundle and every question
   and edit prompt of the label has `recall` rows of its version.
2. Update the plugins (the Q2 update step, and the project-scope Claude
   plugin in the AGED fixture by the README update steps), then restart the
   `aged-claude` session so its hooks are the updated plugin's.
3. After the update, once the account's MemVane processes run only the new
   release: the same commands with `--label A1116`. The two `aged-bundle`
   checks take `--commit NEW`:
   `aged-bundle --remote USER@HOST --out AGED --commit NEW --check A1116-root`
   before `aged-prompts`, and
   `aged-bundle --remote USER@HOST --out AGED --commit NEW --check A1116-rows --label A1116`
   after `aged-collect`; `aged-prompts`, `aged-run` and `aged-collect` take no
   `--commit`. The passing `A1116-root` records `NEW` as the install commit,
   the `PREV` of the next release's Q1.

   An `aged-bundle` check that does not print `"status": "PASS"` records Q1
   as `BLOCKED`.
4. `release_smoke.py aged-judge --out AGED --before B1116 --after A1116 --aged-out Q2`
   writes `Q2/aged.json` and prints the reference value computed from that
   file.
5. Q2's `verdict --out Q2` reads `Q2/aged.json` and records the reference
   value under `informational` in `gate.json` and in a separate reference
   table of `gate-after-release.md`, after the judged items. Without that
   file the reference value is `NOT RUN`; with the file and no rows after
   the update it is `BLOCKED`. A file that cannot be read, parsed or
   computed records the reference as `BLOCKED` with `unavailable` and the
   reason; the judged items and both gate files are written as usual.
6. The operator takes the independent log evidence below and judges Q1.

#### Q1 evidence for the operator

The operator judges from three kinds of evidence. The collected files in
`AGED` are working copies; the hook log comes from the install itself.

| Evidence | Where | What the operator reads |
|---|---|---|
| Edit arrival records | `AGED/aged-A1116-attempts.json` and `sync.edits` of `AGED/aged-A1116.json` | per edit of the current attempt: attempt id, prompt SHA and mark matching the plan's prompt, state `arrived`, the arrival's view, generation, ordinal and time, each arrival after the previous one; `sync.pin` the same in every observation |
| Recall stage values | `after` of `Q2/aged.json` (the question prompts' `recall` rows) | `pinMs`, `lexicalMs`, `stillCurrentMs` per prompt and their medians |
| Hook log (independent) | on the smoke account, the install state root `~/.local/state/memvane/v2/installs/<installId>/` with `<installId>` from `AGED/aged-fixture.json`: the inode and size of `events.jsonl`, `events.jsonl.1` and `events.jsonl.2` before the first edit and after the window, then a copy of `events.jsonl` and, when it exists, `events.refused.json` | whether a rotation happened during the window; without one, every row of the live file whose `ts` falls in the observation window, in any line position |
| Refusal count at the pin | `refusedAtPin` at the top level of `AGED/aged-<LABEL>-attempts.json` (written by `aged-run` when it pins the install) | the count of log writes the product had refused before the first edit: `0` when the counter file did not exist, empty (`null`) when it could not be read |

The product's log writer (`memvane/diagnostics/event_log.py`) appends every
row to the live file `events.jsonl` (`_write`). When the live file passes
4 MiB, a rotation (`_rotate`) moves `events.jsonl.1` to `events.jsonl.2`,
replacing it, and then the live file to `events.jsonl.1`; the next row
creates a new live file. A row's `ts` is taken before the writer gets the
log lock, so once a rotation happens the rows of one stretch of time can be
spread over several files, and an older one may already be gone. Q1
therefore judges only a window in which no rotation happened: the whole
window is then in the live file. `events.refused.json` is created by the
first refusal the product counts, so a run without a counted refusal has
none, and that absence means a count of `0`.

The window of a label starts at its first edit prompt row and ends 300 s
after its last edit prompt row. Each is found by content: the `recall` row
whose `prompt.sha256` is that edit's `promptSha256` in
`AGED/aged-<LABEL>-attempts.json`.

1. Before the first edit of the label (before `aged-run`), record on the
   smoke account, for `events.jsonl`, `events.jsonl.1` and `events.jsonl.2`,
   whether each exists and its inode and size.
2. After the window end, record the same list again. If any of the three
   has another inode than before, or `.1` or `.2` exists now and did not
   before, a rotation happened during the window: Q1 of this label is
   `BLOCKED`, and the label is measured again with a new attempt.
3. Without a rotation, record the size, inode and SHA-256 of
   `events.jsonl` (and of `events.refused.json` when it exists), copy them
   unchanged into `AGED/q1-log-<LABEL>/` in the private evidence store, and
   record the same values again. A different size or hash means a write
   during the copy: take the copy again. A different inode is a rotation
   (step 2).
4. From the copied live file, find the first and the last edit prompt's
   `recall` rows by their `prompt.sha256`, and list every row whose `ts`
   lies from the first one to 300 s after the last one, whatever its line
   position. Record the `wake.sync` rows with `outcome: failed`, the rows
   that carry `dropped`, and the hook rows of the `aged-claude` session
   after the last edit prompt and the `install` each names.
5. Read the refusal count after the window: the integer `refused` of the
   copied `events.refused.json`, or `0` when the file is absent. Compare it
   with `refusedAtPin` of `AGED/aged-<LABEL>-attempts.json`.
6. Write both inode and size lists, the counts, the file hashes and the
   result into the Q1 evidence rows of the gate run record.

Q1 is `PASS` when, after the update, the stage medians are at most 50 ms,
every edit of the current attempt arrived in the pinned view's head in
order, no rotation happened during the window, the copied live file has no
`wake.sync` row with `outcome: failed` timed in the window and no row with
`dropped`, the refusal count equals `refusedAtPin`, and the session's hook
rows after the last edit name the pinned `installId` (only the selected
route writes them). An edit whose bytes the head never held, or a failed
pass in the window, is `FAIL`. Q1 is `BLOCKED` when the evidence is missing
or contradicts itself: either inode and size list is missing, a rotation
happened during the window, the copy cannot be taken stable,
`events.jsonl` is absent or cannot be read, the first or the last edit
prompt's `recall` row is not in the copied live file, `refusedAtPin` is
empty, `events.refused.json` exists without an integer `refused`, the count
after the window differs from `refusedAtPin`, a row carries `dropped`, the
session has no hook row after the last edit or one names another install,
or an edit record does not match the plan.

A log-based `PASS` means that no failure was observed in the window. It
does not exclude a failed pass whose row is absent from the copy, in two
cases the file checks cannot see:

- `_write` drops a row when it cannot get the shared lock on `events.lock`
  within its short retries (`events_lock_busy`) and tries to increment the
  refusal counter. A busy counter or counter write failure can lose the
  increment. A released bundle that omits this reason also leaves the
  counter unchanged. If the process writes another row, it reports its
  unwritten count as `dropped` there.
- A row whose `ts` falls in the window but whose append happens after the
  live file was copied is not in the copy.

The gate run record states this with the result: `PASS (no failure observed
in the window; uncounted drops and appends after the copy remain possible)`.

The reference value (`judge_aged`) computes, after the update:

1. The median `pinMs`, `lexicalMs` and `stillCurrentMs` of the five question
   prompts' `recall` rows is at most 50 ms each.
2. Every edit reached the pinned view's head and no pass failed
   (`aged_edit_check` in `scripts/release_smoke.py`), edit by edit and
   without pairing an edit with a sync pass. An edit's record counts only
   when it was made in the attempt of the current plan prompts, for that
   prompt's SHA and mark. Its arrival counts only when it names the pinned
   view, its bytes differ from both the source and the view head observed
   right before the edit, its head has a later ordinal and another
   generation than that starting head, its time is not before the starting
   observation, and the edit started at or after the previous edit's
   arrival.

| Edit state (`aged-run`) | Meaning | Reference value after the update |
|---|---|---|
| `arrived` | the pinned view's head held the edit's new bytes | needed by every edit for PASS |
| `timeout` | the edit left new marked bytes; the head never held them before the wait ended | FAIL (`the edit was not indexed (n)`) |
| `already_in_store` | the bytes were in the view head or had a source interval in the view before the edit | BLOCKED |
| `mark_present` | the attempt's mark was in the source before the edit | BLOCKED |
| `no_edit` | no new bytes with the mark (the agent did not apply the edit) | BLOCKED |
| `pin_changed` | an observation showed another install selection, store, checkout, branch or view than the pin | BLOCKED |
| `out_of_order` | the view head went back to an ordinal before the edit's starting head | BLOCKED |
| `unobservable` | the pin, the source or the view head could not be read before the edit or at the end of the wait | BLOCKED |
| `not_sent`, `not_reached` | the prompt was not delivered, or the run stopped before the edit | BLOCKED |
| `attempt_mismatch` (`aged-collect`) | the record was made for another attempt, prompt SHA or mark than the plan's edit prompt (a label prepared again, or a run stopped between the plan and the attempts file) | BLOCKED |

| After the update | Reference value |
|---|---|
| a `wake.sync` row with `outcome: failed` in the span | FAIL (`after sync failed (n)`) |
| an edit in `timeout` | FAIL |
| a stage median over 50 ms or without samples | FAIL |
| no pinned view (`viewError`), an edit record that is not a plan edit, an edit in another state than `arrived` or `timeout` (or a `timeout` of another attempt), an `arrived` record that does not prove new bytes in the pinned view in order, or an incomplete log span | BLOCKED |
| none of the above | PASS |

The log span runs from the first edit prompt row to a window (300 s) after
the last one. It is incomplete, and failures cannot be counted as zero, when
the window had not ended when the log was read, the last prompt row has no
time, a sent edit has no prompt row, a rotated generation between the span
start and the live file is missing, a log file could not be read or a
rotation moved one while it was read, a line after the span start cannot be
parsed or lacks its newline (a short write), a row in the span carries the
product's `dropped` count, or the product's refusal count differs from the
one at the pin or cannot be read (a refused write leaves no row, and its
`dropped` count reaches the log only with that process's next written
line). Failed passes, timed-out edits and missing evidence before the update
are noted in the reference value, not counted.

The sync-time comparison is informational. It never changes the reference
value; `gate.json` keeps it under the reference item's `sync` with
`informational: true` (`beforeMs`, `afterMs`, `limitMs`, `overLimit`,
sample counts and reference outcomes per side), and the note ends with
`(informational)`. When the reference data cannot be read or computed, `sync`
holds `unavailable` with the reason and the rest of the reference value is
computed as usual; a damaged attempts file of an earlier label leaves `reused` unknown
and a malformed source interval of the current label leaves that edit out,
and both record the error. Medians are compared only with at least three samples
a side, against `before + max(100 ms, 10% of before)`. A sample comes from
`bind_edit_samples`, which keeps only an edit whose pass is certain:

- its recorded attempt changed the bytes, left its mark, and wrote bytes no
  other attempt of the record directory wrote and that were not the
  fixture's starting bytes (a revert or a resend of the same text is
  dropped, and so is an edit whose reuse is unknown);
- the pinned view has exactly one source interval of those bytes for the
  path, and the generation that opened it still exists (`aged-run` keeps the
  intervals it saw, because store retention later drops closed source rows);
- exactly one `wake.sync` row with `outcome: indexed` names that generation,
  after the edit's last prompt row, and an `index.publish` row with
  `outcome: published` names the same generation.

A pass that did not log its result for the opening generation leaves the
edit out even when a later pass of another change keeps the bytes, and one
pass is never the sample of two edits.

The tolerance `max(100 ms, 10% of before)` is calibrated from 15 same-bundle
fixed-size edits (`sd ~28 ms`, `cv ~5.4%`, 3-sample median spread `~10%`).
Three edits per phase instead of one add 4 edit turns, about 9 s of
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
identity and model address records, the SLO outputs, the Q1 log copies
`AGED/q1-log-<LABEL>/` with their hashes) in the private evidence store. The copied rows hold counts, reasons, times and hashes only. Release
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
