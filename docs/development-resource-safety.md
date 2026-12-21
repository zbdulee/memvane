# Development resource safety

## Authorization and local holds

The machine-local, ignored `.development-hold.json` can refuse every child job,
including ordinary tests, backups and hashes. Release a hold only within explicit
user authorization. There is no command-line bypass. A held request exits 75
with `work_remains_on_hold` before any child launches. Keep session-specific
approvals and current OS observations in local evidence rather than this document.
Authorization never overrides resource, process ownership or cleanup checks.
Sampler-only mode launches no child; its completion cannot complete a prior job.

Interrupted test logs and partial backups remain incomplete until their own
completion evidence exists.

## Commands covered

`npm test` and `npm run test:focused -- memvane/DOMAIN/tests/run.test.mjs` (or
`tests/PATH.test.mjs`) route through
`scripts/development_guard.py` and preserve the existing QMD fixture/log isolation. Backup and hash work must use
`npm run dev:guard -- --kind backup -- COMMAND ...` or `--kind hash`.
The wrapper launches an argv directly, never constructs a shell command.
Heavy focused verification (P2) runs preferentially on a locally configured
secondary remote test host. The full suite (P4) is CI: it runs in the
background after the merge and the release and gates neither; the remote host
runs P4 only for conditions CI does not cover. Both stay
isolated from any release smoke account or smoke state; hostnames, accounts and
paths belong only in private local configuration, never in public code or
documents.

A shared focused test (`--kind test` without `--exclusive`) or a real model
test (`--kind model-test`) runs one test file and one Python module at a time
(`node --test --test-concurrency=1` and `MEMVANE_MODULE_CONCURRENCY=1`, forced),
so up to three shared focused slots keep aggregate concurrency at most three and
model tests stay serial. An exclusive `--kind test` run computes a baseline
total concurrency budget (1 to 3) from its baseline OS sample without refusing
the run:

- `pressure == critical` or `available_percent < 20` (takes precedence over
  `normal`) -> `1`
- `pressure == normal` (and `available_percent >= 20`) -> `requested` (up to `3`)
- `pressure == warning` and `20 <= available_percent < 35` -> `min(requested, 2)`
  (independent of `load_per_cpu`)
- `pressure == warning`, `available_percent >= 35` and `load_per_cpu <= 0.75` ->
  `requested` (up to `3`)
- any other `warning` (including `available_percent >= 35` with
  `load_per_cpu > 0.75`) or unreadable baseline field -> `1`

Domain Python runners (`tests/support/runner.mjs`) run each module with async
`spawn` and `describe` concurrency controlled by `MEMVANE_MODULE_CONCURRENCY`
(default `1`, max `3`; parts 1 to 7 default to the requested file concurrency so
default runs request `3` while CI `MEMVANE_TEST_CONCURRENCY=1` stays `1`). For
exclusive `--kind test` runs where `applied_file > 1`,
`applied_file * min(requested_module, budget) > budget` and `budget > 1`, the
guard hosts an in-process private `AF_UNIX` shared slot
broker (`MEMVANE_MODULE_SLOT_SOCKET`, `MEMVANE_MODULE_SLOT_BUDGET`): every module
acquires one of the `budget` (at most `3`) global slots before spawning
`python3` and sends an explicit `RELEASE\n` (acknowledged with `ACK\n`) only
after Python exits, stdio pipes close cleanly, confirmed leftovers are verified
stopped, and the fixture `HOME` is removed (pre-grant cancellation sends
`CANCEL\n`). An unacknowledged holder disconnect (`SIGKILL`/EOF), a descendant
keeping stdio open past the exit drain grace, a leftover/HOME cleanup failure
(`FAULT <reason>\n`), or a broker error permanently faults the broker: no new
grants are issued, active and waiting modules are notified to abort, and the
guard wakes immediately to stop and settle the exact `OwnedTree`. Without a
broker (direct invocation or fallback), `runner.mjs` enforces the static
`applied_file * module <= 3` cap. Duplicate `--test-concurrency` flags are
refused (`duplicate_test_concurrency`) so the Node argv and checkpoint always
agree.
The last part, scale runs (`MEMVANE_SCALE_TESTS=1`), shared focused runs, calibration envelopes and model tests never enable
shared slots and stay serial (`1 x 1`). The run state records
`testConcurrencyRequested`, `testConcurrency`, `moduleConcurrencyRequested`,
`moduleConcurrency`, `moduleSlotBudget` and `pressure`.

CI asks for one (`MEMVANE_TEST_CONCURRENCY=1`, default
`MEMVANE_MODULE_CONCURRENCY=1`) and splits the suite by shard.
`npm test` runs eight exclusive guarded parts (`test:part1` to `test:part8`),
each with a 1,800-second budget. `scripts/test_part.mjs <k>/<n>` runs one
part: the tier Python test modules are spread strictly across parts 1 to 7 by
their recorded durations (`tests/support/durations.json`). Parts 1 to 7 run
only the domain runners (default file concurrency `3`, overridable by
`MEMVANE_TEST_CONCURRENCY` and paired with `MEMVANE_MODULE_CONCURRENCY` within
the guard budget); the last part runs only the non-runner standalone node test
files (zero tier Python modules) serially (`MEMVANE_TEST_CONCURRENCY=1` and
`MEMVANE_MODULE_CONCURRENCY=1`, forced).
`node scripts/test_part.mjs --plan` prints the recorded seconds of each part;
a structure test keeps every part at 1,200 seconds or less. Focused checks
keep the wrapper's 900-second default; a domain whose serial run exceeds 900
seconds (such as `memvane/learning`) uses `npm run test:focused:long`, the
same command with `--max-seconds 1800`. Run the sync and registry runners in
separate focused runs. Large-scale tests stay skipped during ordinary `npm test`
runs and execute explicitly via `npm run test:scale` (`MEMVANE_SCALE_TESTS=1`,
`MEMVANE_MODULE_CONCURRENCY=1`, exclusive guarded, `1 x 1`, one guarded run of at most 1,800 seconds per group): the
synthetic fill profile (`tests/e2e/sync-profile-scale.test.mjs`, 3,751 cards x 7
chunks) and the full-size wiki receipt contracts
(`tests/e2e/wiki-receipt-scale.test.mjs`), whose domain modules run the same
tests at a small size in `npm test`. CI runs
`npm run test:partN` as eight jobs per Node version.

Ordinary mock, regression and integration tests (`--kind test`, including CI),
remote review (`--kind review`) and hash or staging work (`--kind hash`) do not
use model-work OS pressure, CPU/RSS, relative headroom, swap or system-load
admission limits. They retain the global lease, the file concurrency above, finite wall
time, a process-count limit, verified ownership and abnormal-child cleanup.
Actual model-loading/training tests must use `--kind model-test`; an explicit
calibration envelope also always retains resource limits. This development-test
distinction does not change any installed runtime learning admission.

Independent review uses `--kind review` with a read-only reviewer command. It
holds the global lease alone and keeps process monitoring, finite timeout, and
cleanup rules, so it never overlaps a test or another review. Backup retains
resource limits.

`--calibration-envelope` is accepted only with `--kind test` or `--kind model-test`
and `--max-seconds` of at most 30 (otherwise `calibration_requires_short_test`).
The envelope is a one-shot synthetic trial that expires 30 seconds after issue
and cannot be reused (`calibration_already_consumed`); its schema, fixed policy
values and window rules are defined in `memvane/runtime/bounded_calibration.py`.

All kinds and all worktrees use `~/Library/Logs/qmd-development-guard/heavy.lock`
on macOS (`~/.local/state/qmd-development-guard/heavy.lock` on Linux). The home
comes from the OS UID database, so an isolated `HOME` variable cannot create a
different global lease. Checkpoints and logs remain on disk across a reboot.
One process holds the lease across preflight, execution, monitoring and cleanup,
and the child inherits the lock descriptors so they stay held while it lives.

Ordinary focused tests (`--kind test`) take `heavy.lock` shared plus one of three
`test-slot-N.lock` files exclusively, so at most three run at once across all
worktrees and agents. The full suite (`npm test` passes `--exclusive`), backup,
hash, model-test, review, sampler-only and any calibration envelope take
`heavy.lock` exclusively: they run alone, and no ordinary test starts beside
them. Older checkouts take `heavy.lock` exclusively as well, so they exclude and
are excluded by shared tests. A request that finds no free lease exits 75 with
`development_job_busy`; there is no queue, so callers wait and retry.

### Exit signals

The guard prints exactly one result record per request (`--help` aside), after
it has released its lease: one JSON line marked `"guardResult":1`, preceded by
a newline so it starts its own line after any partial child output. Children
inherit the guard's stdout, so a descendant can still write after the record,
above all one that outlives the run (`settled:false`). Callers therefore take
the last line that carries `guardResult`, not simply the last line.

`guardResult` is reserved for the guard. The last-marker rule holds only for
trusted commands that never print that marker themselves; a descendant that
prints it can forge the line the rule picks. A caller that needs a stronger
guarantee reads the run's record file (`record`, also named by the active
record in the state root) instead of stdout.

| Outcome | Exit | Result record |
|---|---|---|
| Refused before a run record exists (busy lease, hold or unreadable hold file, invalid arguments or request, unsettled previous job) | 75 | `{"status":"refused","completed":false,"reason":...}` |
| Stopped by `--max-seconds` (`wall_time_budget`), including a probe the deadline cut short | 124 | `{"status":"stopped","completed":false,"reason":"wall_time_budget",...}` |
| Stopped for any other reason (stop signal, resource or process limit, monitor or slot-broker fault, lost root identity, guard error) | 75 | `{"status":"stopped","completed":false,"reason":...}` |
| Child finished but its records were not saved | 75 | `{"status":"stopped","reason":"record_write_failed","childExitCode":...,"recordSaved":false,...}` |
| Child finished and its records were saved | child's code | `{"status":"passed","exitCode":0,...}` or `{"status":"failed","exitCode":...}` |
| Sampler (`--sample-only`) reached its deadline | 0 | `{"kind":"sampler","status":"passed","samples":N,...}` |
| Sampler reached its deadline before one sample | 124 | `{"kind":"sampler","status":"stopped","reason":"wall_time_budget","samples":0,...}` |
| Sampler failed after its first checkpoint (lost monitor, final checkpoint not saved) | 75 | `{"kind":"sampler","status":"stopped","reason":...,"samples":N,"recordSaved":...}` |

A probe timeout is the time limit when the deadline bounded the probe's own
3-second timeout (a tie counts as the deadline) or had passed when the timeout
came back; otherwise, and always outside a run's deadline, it is a lost monitor.

Every record after a run has begun carries `record` (the run's own
`checkpoint.json`) and `recordSaved`. A job run's record also carries `settled`,
`elapsedSeconds`, `maxSeconds` and `launched` (whether a child started); a
sampler's carries `samples`. A run that has begun never ends as `refused`.

The run's checkpoint is written before the active record, and the active
record is settled only after the checkpoint is saved. A failed write is reported
once in the one result (`recordSaved:false`, `recordError`) and leaves the
active record at its last unsettled state, so the next request is refused with
`previous_job_unsettled_review_checkpoint` until the run is reviewed. A failed
write after the child finished makes the run a guard failure,
`record_write_failed` with the child's `childExitCode`; a write failure while
the child runs stops it with the same reason. A stop decided before the write
(time limit, stop signal and so on) keeps its reason and exit code. A stop
also keeps its reason when cleanup fails: `settled` is false, and
`cleanupError` names the error only when cleanup raised one. A cleanup that
could not confirm the tree is gone (an unreadable listing) leaves `settled:false`
alone. A failed lease release adds `releaseError` to the same result. Exit 75 means a later attempt can behave
differently, and only `refused` with `development_job_busy` is a plain wait and
retry; exit 124 means the same command under the same limit stops the same way,
so split the work or raise the limit instead of retrying. A child may itself
exit 75 or 124, so callers judge by the record's `status` and `reason`, not the
exit code alone.

Each run keeps its own `runs/ID` directory, checkpoint, samples, temporary
runtime root and process tree. Exclusive runs record `active.json`; a shared test
records `active-test-slot-N.json` for its slot. A shared test refuses an
unsettled `active.json` or its own slot record; an exclusive job refuses any
unsettled record. Older checkouts read only `active.json`.
Direct shell commands and older checkouts are not automatically intercepted:
agents must use the wrapper. `npm run test:guard-unit` is the narrow bootstrap exception for the
small Python-only safety tests, which perform no real host probes or model work.

## Resource-limited work policy, not measured safe thresholds

The 35% available-memory proposal is conservative and uncalibrated. On a 24 GiB
machine that is approximately 8.4 GiB, but macOS `memory_pressure -Q` measures a
different notion of headroom than free pages alone. Admission and continuation
also reject critical OS memory pressure, require swap growth no greater than 10% of
physical RAM since admission (model loading alone grows swap by about
0.5–1 GiB on a 24 GiB Mac), and load per CPU no greater than 0.75.

The aggregate observed child tree is limited to 15% of physical RAM
RSS, 25% of total CPU capacity and 32 processes. CPU is the OS `ps %cpu`
lifetime-average estimate, not an instantaneous hard CPU quota. Thread pool
environment defaults are set to one thread. Shared pages can be counted more
than once in summed RSS, so rejection can be conservative. A single process
limit is not used as a substitute for the sum of parent and descendants.

Sampling defaults to once every five seconds (allowed range 2–10 seconds), with
a finite 900-second job budget (maximum 1800). Sleep and each OS probe are bounded
by the remaining wall-time budget; cleanup has its own 30-second budget for its
probes and waits.
Invalid or unreadable OS/process observations refuse
admission or stop the owned task. Sandbox EPERM is not treated as a dead process
or permission to weaken the guard. Linux uses MemAvailable and memory PSI;
unsupported monitors refuse execution.

## Ownership, stop and checkpoints

The child starts in its own session. The monitor follows its verified process
group and all observed descendants, including descendants that create another
group or later reparent. Once the last verified original-group anchor disappears,
that numeric PGID is permanently closed to adoption. Each PID is bound to its
observed start time; different-start reused PIDs are excluded.
Before every signal, identity is read again. Only those verified owned PIDs
receive TERM, followed by KILL if still alive. No user application, process name,
unverified process group or existing session is terminated.

A run stops with `monitor_unavailable` only after three observations in a row
fail (`MONITOR_FAILURE_LIMIT`) or five of the last ten do; one slow `ps` or
`memory_pressure` under load skips that sample, and the state records the total
as `monitorFailures`. A failed observation is one line of `samples.jsonl`
(`monitor_failed: true` with its reason). When the process list was read and
only the system sample failed, the process-count limit is still judged. The
wall-time budget and a stop request still count on a failed sample. Whatever
stops a run, cleanup signals the owned tree, reads a failed process listing
again, and after KILL keeps reading until the tree is gone or 30 seconds pass;
the run is settled once the tree is seen empty. When the listing stays
unreadable, only the root the guard launched and has not reaped is signalled
and the run stays unsettled.

`--max-seconds` counts `time.monotonic()`, which does not advance while the
machine sleeps: time asleep is not test time. The state and each sample record
`sleptSeconds` / `slept_seconds` (sleep-inclusive clock minus awake clock), so a
run whose wall-clock duration exceeds its budget shows how much of it was sleep.

Private `runs/ID/samples.jsonl` under the persistent development log directory records system pressure/headroom/swap/load and
each observed child's CPU/RSS/start identity, without command arguments or
environment secrets. `checkpoint.json` and `active.json` (or the slot record) distinguish passed,
failed, stopped and unsettled cleanup. A resource stop is never completion.
Unknown root identity/failed cleanup or a killed supervisor leaves an unsettled
checkpoint and blocks the next guarded job pending manual inspection. Child
data, test logs and partial backups are retained; cleanup does not delete them
or roll back operating databases or models.

## Limits and resumption

This is a cooperative, sampled guard, not a macOS aggregate hard memory/CPU
containment facility. A child that forks, detaches and loses its parent entirely
between samples may evade ancestry discovery; short peaks can also occur between
samples. `ps lstart` has second precision and a check-to-signal race remains, so
this is not a proof against every possible PID-reuse race. Detaching jobs are
therefore not approved merely because this wrapper
exists. They need explicit lifecycle/ownership containment before heavy work is
resumed. Missing process identity makes cleanup unsettled rather than justifying
signals against user processes. Sudden OS failure can interrupt checkpoint
writes; an existing interrupted run must be inspected, never relabeled passed.

A resource stop requires fresh acceptable OS observations before another
resource-limited job. An authorization hold additionally requires explicit permission to resume.
Use a finite sampler when necessary; do not create background polling by default.
Keep existing user sessions and automation running unless their interruption is
separately authorized. Record the current checks and blockers in local evidence.
